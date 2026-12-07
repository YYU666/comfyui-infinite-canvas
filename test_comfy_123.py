import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from comfy_workflow_import import is_model_widget, model_widget_value, validate_ui_workflow
from model_sources import model_license
from workbench_queue import ComfyQueueAdapter, QueueManager
from workflow_extensions import ExtensionError, ExtensionStore, convert_api_json, inspect_package, validate_comfy


INFO = {
    "CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["studio/model.safetensors"]]}}, "output": ["MODEL", "CLIP", "VAE"]},
    "PreviewAny": {"input": {"required": {"source": ["*"]}}, "output": ["STRING"]},
    "LoadImage": {"input": {"required": {"image": [["subject.png"]]}}, "output": ["IMAGE", "MASK"]},
    "SaveImage": {"input": {"required": {"images": ["IMAGE"], "filename_prefix": ["STRING"]}}, "output": []},
}
STATE = {"lastNodeId": 10, "lastLinkId": 10, "lastGroupId": 0, "lastRerouteId": 0}
SUBGRAPH = "5f8d2b3c-4e6a-4b7c-9d0e-1f2a3b4c5d6e"


def node(node_id, kind, inputs=(), outputs=(), widgets=None):
    value = {"id": node_id, "type": kind, "inputs": list(inputs), "outputs": list(outputs),
             "properties": {}, "pos": [0, 0], "size": [240, 120], "flags": {}, "order": node_id, "mode": 0}
    if widgets is not None:
        value["widgets_values"] = widgets
    return value


def graph(version, nodes, links):
    if version == 1:
        keys = ("id", "origin_id", "origin_slot", "target_id", "target_slot", "type")
        return {"version": 1, "state": STATE, "nodes": nodes, "links": [dict(zip(keys, item)) for item in links]}
    return {"version": version, "last_node_id": 10, "last_link_id": 10, "nodes": nodes, "links": links}


class WorkflowImportTests(unittest.TestCase):
    def test_birefnet_licenses_cover_only_the_official_v2_variants(self):
        for variant in ("dis5k", "lite_dis5k", "cod", "hrsod"):
            notice = model_license(f"background_removal/birefnet_v2_{variant}_bf16.safetensors")
            self.assertIn("Meta DINOv3 License", notice["license"])
            self.assertIn("Built with DINOv3", notice["restrictions"])
        self.assertEqual(model_license("background_removal/BiRefNet.safetensors")["license"], "许可待核实")

    def test_versioned_graph_and_reroute_and_frontend_notes(self):
        for version in (1, 0.4, 0.5):
            nodes = [node(1, "LoadImage", outputs=[{"name": "IMAGE"}], widgets=["subject.png"]),
                     node(2, "Reroute", inputs=[{"name": "input"}], outputs=[{"name": "IMAGE"}]),
                     node(3, "SaveImage", inputs=[{"name": "images"}], widgets=["comfy"]),
                     node(4, "Note"), node(5, "MarkdownNote")]
            document = graph(version, nodes, [[1, 1, 0, 2, 0, "IMAGE"], [2, 2, 0, 3, 0, "IMAGE"]])
            body = json.dumps(document).encode()
            with TemporaryDirectory() as tmp:
                store = ExtensionStore(Path(tmp) / "extensions")
                saved = store.import_bytes(body, object_info=lambda: INFO)
                prepared = store.prepare(saved["digest"], {"nodeDefinitionId": "workflow", "inputs": {"image_1": "workbench/canvas.png"}}, INFO)
            self.assertEqual(set(prepared["workflow"]), {"1", "3"})
            self.assertEqual(prepared["workflow"]["3"]["inputs"]["images"], ["1", 0])

    def test_primitive_provides_value(self):
        nodes = [node(1, "PrimitiveNode", outputs=[{"name": "STRING"}], widgets=["fixture"]),
                 node(2, "PreviewAny", inputs=[{"name": "source"}])]
        document = graph(1, nodes, [[1, 1, 0, 2, 0, "STRING"]])
        bundle = inspect_package(convert_api_json(json.dumps(document).encode(), object_info=INFO))
        self.assertEqual(bundle["nodes"][0]["workflow"], {"2": {"_meta": {"title": "PreviewAny"}, "class_type": "PreviewAny", "inputs": {"source": "fixture"}}})

    def test_promoted_extensionless_model_uses_inner_loader_and_checks_ambiguity(self):
        inside = graph(1, [node(1, "CheckpointLoaderSimple", inputs=[{"name": "ckpt_name", "widget": {"name": "ckpt_name", "type": "combo"}}],
                               outputs=[{"name": "MODEL"}], widgets=["inner_default"])],
                       [[1, -10, 0, 1, 0, "COMBO"], [2, 1, 0, -20, 0, "MODEL"]])
        inside.update(id=SUBGRAPH, revision=0, name="Promoted checkpoint", inputNode={"id": -10}, outputNode={"id": -20},
                      inputs=[{"name": "ckpt_name", "type": "COMBO"}], outputs=[{"name": "model", "type": "MODEL"}])
        outer = graph(1, [node(3, SUBGRAPH, outputs=[{"name": "model"}], widgets=["studio/model"]),
                          node(4, "PreviewAny", inputs=[{"name": "source"}])], [[3, 3, 0, 4, 0, "MODEL"]])
        outer["definitions"] = {"subgraphs": [inside]}
        result = inspect_package(convert_api_json(json.dumps(outer).encode(), object_info=INFO))["nodes"][0]["workflow"]
        self.assertEqual(result["3__1"]["inputs"]["ckpt_name"], "studio/model.safetensors")
        self.assertEqual(result["4"]["inputs"]["source"], ["3__1", 0])
        self.assertEqual(model_widget_value("CheckpointLoaderSimple", "ckpt_name", "model", [["a/model.safetensors", "b/model.gguf"]]), "model")
        self.assertFalse(is_model_widget("Choice", "schedule", [["sample.safetensors"]]))
        self.assertTrue(is_model_widget("CustomNode", "widget", [["extensionless"]], {"type": "model_file"}))

    def test_invalid_shapes_and_missing_definition(self):
        valid = graph(1, [node(1, "PreviewAny")], [])
        for bad in ({**valid, "state": {}}, {**valid, "version": "1"}, {**valid, "version": 0.4},
                    {**valid, "nodes": valid["nodes"] * 2}, {**valid, "links": [[1, 1, 0, 1, 0, "*"]]}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ExtensionError, "ComfyUI"):
                validate_ui_workflow(bad)
        with self.assertRaisesRegex(ExtensionError, "节点定义"):
            convert_api_json(json.dumps(valid).encode())

    def test_nested_happywan_enum_and_media_link(self):
        definitions = {"Source": {"output": ["AUDIO"]}, "HappyWanReferenceToVideoApi": {"input": {"required": {"model": ["COMFY_DYNAMICCOMBO_V3", {"options": [
            {"key": "happywan", "inputs": {"required": {"resolution": ["COMBO", {"options": ["720P"]}], "reference_audios": ["COMFY_AUTOGROW_V3", {"template": {"input": {"required": {"reference_audio": ["AUDIO"]}}, "min": 0, "names": ["audio1"]}}]}}}
        ]}]}}, "output": ["VIDEO", "IMAGE"]}}
        workflow = {"source": {"class_type": "Source", "inputs": {}}, "wan": {"class_type": "HappyWanReferenceToVideoApi", "inputs": {
            "model": "happywan", "model.resolution": "720P", "model.reference_audios.audio1": ["source", 0]}}}
        validate_comfy(workflow, definitions)
        workflow["wan"]["inputs"]["model.resolution"] = "invalid"
        with self.assertRaisesRegex(ExtensionError, "model.resolution"):
            validate_comfy(workflow, definitions)


class PartnerQueueTests(unittest.TestCase):
    @staticmethod
    def http_error(code, body):
        return HTTPError("http://127.0.0.1:0/prompt", code, "fixture", {}, io.BytesIO(json.dumps(body).encode()))

    def test_http_budget_is_exact_and_regular_credits_keep_the_upstream_text(self):
        detail = '<b>Budget reached</b>'
        budget = QueueManager._submission_error(self.http_error(402, {"error_type": "budget_exceeded", "detail": detail, "message": "other"}))
        self.assertEqual((budget["code"], budget["message"]), ("COMFY_BUDGET_EXCEEDED", detail))
        for kind in ("Budget_Exceeded", "insufficient_credits", None):
            error = QueueManager._submission_error(self.http_error(402, {"error_type": kind, "message": "other"}))
            self.assertEqual(error["code"], "COMFY_PAYMENT_REQUIRED")
            self.assertIn("Please add credits", error["message"])
        self.assertEqual(QueueManager._submission_error(self.http_error(429, {}))["code"], "COMFY_RATE_LIMITED")
        self.assertEqual(QueueManager._submission_error(ValueError("CUDA out of memory"))["code"], "OOM")

    def test_history_follows_real_comfy_execution_error_payload(self):
        adapter = ComfyQueueAdapter()
        first = "Rate Limit Exceeded: The server at https://api.example.invalid rate-limited this request, then the connection to it failed."
        for message, expected in ((first, "COMFY_RATE_LIMITED"), ("The API server is currently unreachable.", "COMFY_EXECUTION_FAILED")):
            event = {"exception_message": message + "\n", "exception_type": "comfy_api_nodes.util.exceptions.ApiServerError"}
            mocked = {"p": {"status": {"status_str": "error", "messages": [["execution_start", {"prompt_id": "p"}], ["execution_error", event]]}}}
            with patch.object(adapter, "_request", return_value=mocked):
                self.assertEqual((adapter.poll("p")["error"]["code"], adapter.poll("p")["error"]["message"]), (expected, message))

    def test_happywan_api_key_is_scoped_to_supported_graph_and_loopback(self):
        fixture = "test-fixture-placeholder"
        graph = {"a": {"class_type": "HappyWanImageToVideoApi"}, "b": {"class_type": "SaveVideo"}}
        for host, addon, expected in (("127.0.0.1", {}, {"api_key_comfy_org": fixture}), ("example.invalid", {}, None),
                                      ("127.0.0.1", {"c": {"class_type": "Custom"}}, None)):
            adapter = ComfyQueueAdapter(f"http://{host}:0")
            with patch.dict("os.environ", {"H3_COMFY_ORG_API_KEY": fixture}), patch.object(adapter, "_request", return_value={"prompt_id": "mock"}) as request:
                adapter.submit({**graph, **addon}, "fixture")
                self.assertEqual(request.call_args.args[1].get("extra_data"), expected)
