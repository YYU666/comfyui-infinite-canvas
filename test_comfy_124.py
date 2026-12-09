import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from extension_api import ExtensionAPI
from queue_api import QueueAPI
from test_comfy_123 import INFO, graph, node
from test_workbench_queue import wait_for
from video_workbench_launcher import WorkbenchHandler, WorkbenchServer
from workbench_doctor import WorkbenchDoctor
from workbench_queue import ComfyQueueAdapter, QueueManager
from workflow_extensions import ExtensionError, ExtensionStore, validate_comfy


def combo(*options):
    return ["COMBO", {"options": list(options)}]


REFERENCE_NAMES = [f"image_{index}" for index in range(1, 15)]
RASTER = "GeminiNanoBanana3"
VECTOR = "GeminiNanoBanana3SVG"
OLD_NODES = ("GeminiNanoBanana2", "GeminiNanoBanana2V2")
FLASH = "Nano Banana 2 (Gemini 3.1 Flash Image)"
CATEGORY = "partner/image/Gemini"
RATIOS = ("auto", "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9", "1:4", "4:1", "1:8", "8:1")
REFERENCES = ["COMFY_AUTOGROW_V3", {"template": {"input": {"required": {"image": ["IMAGE"]}}, "min": 0, "names": REFERENCE_NAMES}}]
DIMENSION = ["INT", {"min": 512, "max": 5632, "step": 32}]
RESOLUTION = ["COMFY_DYNAMICCOMBO_V3", {"options": [
    *[{"key": size, "inputs": {"required": {"aspect_ratio": combo(*RATIOS)}}} for size in ("1K", "2K", "4K", "8K")],
    {"key": "custom", "inputs": {"required": {"width": DIMENSION, "height": DIMENSION}}},
]}]
SEED = ["INT", {"control_after_generate": True}]
THINKING = combo("MINIMAL", "MEDIUM", "HIGH")

DEFINITIONS = {
    **INFO,
    RASTER: {"category": CATEGORY, "api_node": True, "output": ["IMAGE", "STRING"], "input": {
        "required": {"images": REFERENCES, "prompt": ["STRING"], "resolution": RESOLUTION,
                     "background": combo("auto", "opaque", "transparent"), "thinking_level": THINKING,
                     "seed": SEED, "response_modalities": combo("IMAGE", "IMAGE+TEXT")},
        "optional": {"system_prompt": ["STRING"]},
    }},
    VECTOR: {"category": CATEGORY, "api_node": True, "output": ["SVG", "IMAGE"], "input": {
        "required": {"images": REFERENCES, "prompt": ["STRING"], "resolution": combo("1K", "2K"),
                     "thinking_level": THINKING, "seed": SEED},
        "optional": {"system_prompt": ["STRING"]},
    }},
    "PreviewImage": {"input": {"required": {"images": ["IMAGE"]}}, "output": []},
    "SaveImage": {**INFO["SaveImage"], "output": ["IMAGE"]},
    "SaveText": {"input": {"required": {"text": ["STRING", {"forceInput": True}], "filename_prefix": ["STRING"], "format": combo("txt", "csv", "md", "json")}}, "output": ["STRING"]},
    "SaveSVGNode": {"input": {"required": {"svg": ["SVG"], "filename_prefix": ["STRING"]}}, "output": ["SVG"]},
}
LEGACY_IMAGE_OPTIONS = {"aspect_ratio": combo(*RATIOS[:-4]), "resolution": combo("1K", "2K", "4K"),
                        "thinking_level": combo("MINIMAL", "HIGH")}
LEGACY_MODEL = ["COMFY_DYNAMICCOMBO_V3", {"options": [{"key": FLASH, "inputs": {"required": LEGACY_IMAGE_OPTIONS}}]}]
for legacy, fields in zip(OLD_NODES, ({"model": combo(FLASH), **LEGACY_IMAGE_OPTIONS}, {"model": LEGACY_MODEL})):
    DEFINITIONS[legacy] = {"category": CATEGORY, "api_node": True, "output": ["IMAGE", "STRING"],
                           "input": {"required": {"prompt": ["STRING"], **fields, "seed": SEED,
                                                  "response_modalities": combo("IMAGE", "IMAGE+TEXT")}}}


def raster_template(size=("custom", 1536, 512), references=14):
    nodes = [node(index, "LoadImage", outputs=[{"name": "IMAGE"}], widgets=["subject.png", "image"])
             for index in range(1, references + 1)]
    nodes += [node(15, RASTER, inputs=[{"name": "images"}, *[{"name": f"images.{name}"} for name in REFERENCE_NAMES]],
                   outputs=[{"name": "images"}, {"name": "text"}], widgets=["subject", *size, "transparent", "HIGH", 42, "randomize", "IMAGE+TEXT", "system"]),
              node(16, "SaveImage", inputs=[{"name": "images"}], outputs=[{"name": "images"}], widgets=["fixture"]),
              node(17, "SaveText", inputs=[{"name": "text"}], widgets=["fixture", "txt"]),
              node(18, "ImageCompare", inputs=[{"name": "image_a"}, {"name": "image_b"}])]
    links = [[index, index, 0, 15, index, "IMAGE"] for index in range(1, references + 1)]
    links += [[20, 15, 0, 16, 0, "IMAGE"], [21, 15, 1, 17, 0, "STRING"], [22, 16, 0, 18, 1, "IMAGE"]]
    return graph(0.4, nodes, links)


class Comfy124Tests(unittest.TestCase):
    def start_server(self, server):
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.definitions = dict(DEFINITIONS)
        self.submitted = []
        self.terminal_event = "execution_success"

        class UpstreamFixture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, data):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(handler):
                if handler.path == "/object_info":
                    handler.reply(self.definitions)
                elif handler.path == "/history/fixture-prompt":
                    ok = self.terminal_event == "execution_success"
                    event = [self.terminal_event, {"prompt_id": "fixture-prompt", "workflow_id": "fixture-workflow",
                                                   "exception_message": "fixture failure"}]
                    handler.reply({"fixture-prompt": {"status": {"status_str": "success" if ok else "error",
                                                                  "completed": ok, "messages": [event]}, "outputs": {}}})
                else:
                    handler.send_error(404)

            def do_POST(handler):
                if handler.path != "/prompt":
                    handler.send_error(404)
                    return
                self.submitted.append(json.loads(handler.rfile.read(int(handler.headers["Content-Length"]))))
                handler.reply({"prompt_id": "fixture-prompt"})

        upstream = self.start_server(ThreadingHTTPServer(("127.0.0.1", 0), UpstreamFixture))
        self.manager = QueueManager(root / "queue.json", ComfyQueueAdapter(upstream), poll_interval=0.01)
        self.manager.start()
        self.addCleanup(self.manager.stop)
        server = WorkbenchServer(("127.0.0.1", 0), WorkbenchHandler)
        server.token = "fixture-token"
        server.queue_api = QueueAPI(self.manager)
        server.extension_api = ExtensionAPI(ExtensionStore(root / "extensions"), upstream)
        self.origin = self.start_server(server)
        self.doctor = WorkbenchDoctor(root, root, root, comfy_url=upstream)

    def post(self, path, value, filename="fixture.json"):
        with urlopen(Request(self.origin + path, data=json.dumps(value).encode(), headers={
            "Content-Type": "application/json", "X-H3-Token": "fixture-token", "X-Filename": filename,
        }), timeout=3) as response:
            return json.load(response)

    def prepare(self, document, inputs=None):
        digest = self.post("/api/extensions/import", document)["digest"]
        endpoint = f"/api/extensions/{digest}"
        report = self.post(endpoint + "/dependencies", {"nodeDefinitionId": "workflow"})
        self.assertTrue(report["ready"], report)
        self.assertEqual(report["models"], [])
        return self.post(endpoint + "/prepare", {"nodeDefinitionId": "workflow", "inputs": inputs or {}})

    def enqueue(self, workflow, expected):
        result = self.post("/api/queue", {"workflow": workflow, "nodeId": "test-node"})
        wait_for(lambda: self.manager.get(result["id"])["status"] == expected)
        return self.manager.get(result["id"])

    def test_raster_import_and_prepare_all_reference_sockets_and_dynamic_widgets(self):
        sources = {f"image_{index}": "workbench/subject.png" for index in range(1, 15)}
        prepared = self.prepare(raster_template(), sources)
        workflow = prepared["workflow"]
        params = workflow["15"]["inputs"]
        self.assertEqual({key: value for key, value in params.items() if not key.startswith("images.")}, {
            "prompt": "subject", "resolution": "custom", "resolution.width": 1536, "resolution.height": 512,
            "background": "transparent", "thinking_level": "HIGH", "seed": 42,
            "response_modalities": "IMAGE+TEXT", "system_prompt": "system",
        })
        self.assertEqual([params[f"images.{name}"] for name in REFERENCE_NAMES], [[str(i), 0] for i in range(1, 15)])
        self.assertEqual([port["type"] for port in prepared["outputs"]], ["image", "text"])
        self.assertNotIn("18", workflow)
        self.assertTrue(workflow["17"]["inputs"]["filename_prefix"].startswith("H3/extensions/"))
        with patch.dict(os.environ, {"H3_COMFY_ORG_API_KEY": "fixture"}):
            self.enqueue(workflow, "done")
        self.assertEqual(self.submitted[0]["prompt"], workflow)
        self.assertEqual(self.submitted[0]["extra_data"], {"api_key_comfy_org": "fixture"})
        params["images.image_15"] = ["1", 0]
        with self.assertRaisesRegex(ExtensionError, "images.image_15"):
            validate_comfy(workflow, self.definitions)

        for size in ("1K", "2K", "4K", "8K"):
            inputs = self.prepare(raster_template((size, "8:1"), 0))["workflow"]["15"]["inputs"]
            self.assertEqual((inputs["resolution.aspect_ratio"], inputs["background"], inputs["seed"]), ("8:1", "transparent", 42))

    def test_svg_discovery_preparation_and_upstream_cancelled_history(self):
        workflow = {
            "art": {"class_type": VECTOR, "inputs": {"prompt": "outline", "resolution": "2K", "thinking_level": "MEDIUM", "seed": 42}},
            "vector": {"class_type": "SaveSVGNode", "inputs": {"svg": ["art", 0], "filename_prefix": "fixture"}},
            "preview": {"class_type": "PreviewImage", "inputs": {"images": ["art", 1]}},
        }
        self.definitions["SteppeLoadUpscaler"] = {}
        report = self.doctor._nodes_check()
        self.assertEqual(report["nanoBanana3Registered"], [RASTER, VECTOR])
        self.assertEqual(report["steppeRegistered"], ["SteppeLoadUpscaler"])
        prepared = self.prepare(workflow)
        self.assertEqual(prepared["outputs"], [{"id": "image_preview", "type": "image", "nodeId": "preview"}])
        self.assertEqual(prepared["workflow"]["vector"]["inputs"]["svg"], ["art", 0])
        self.terminal_event = "execution_interrupted"
        cancelled = self.enqueue(prepared["workflow"], "cancelled")
        self.assertEqual((cancelled["stage"], cancelled["error"], cancelled["progress"]), ("已取消", None, 0))
        self.assertEqual(self.manager.wait_completions(timeout=0)["events"][-1]["type"], "job.cancelled")
        self.terminal_event = "execution_error"
        failed = self.enqueue(prepared["workflow"], "error")
        self.assertEqual(failed["error"]["message"], "fixture failure")

        del self.definitions[VECTOR]
        self.assertEqual(self.doctor._nodes_check()["nanoBanana3Registered"], [RASTER])
        with self.assertRaises(HTTPError) as missing:
            self.post("/api/extensions/import", graph(0.4, [node(1, VECTOR)], []))
        self.assertEqual(missing.exception.code, 400)
        missing.exception.close()

    def test_legacy_partner_graphs_keep_their_classes_and_auth_behavior(self):
        with patch.dict(os.environ, {"H3_COMFY_ORG_API_KEY": "fixture"}):
            for legacy, prefix in zip(OLD_NODES, ("", "model.")):
                params = {"prompt": "outline", "model": FLASH, "seed": 42, "response_modalities": "IMAGE",
                          f"{prefix}aspect_ratio": "auto", f"{prefix}resolution": "2K", f"{prefix}thinking_level": "HIGH"}
                workflow = {
                    "art": {"class_type": legacy, "inputs": params},
                    "preview": {"class_type": "PreviewImage", "inputs": {"images": ["art", 0]}},
                }
                self.enqueue(self.prepare(workflow)["workflow"], "done")
                self.assertEqual(self.submitted[-1]["prompt"], workflow)
                self.assertNotIn("extra_data", self.submitted[-1])

    def test_partner_auth_is_not_forwarded_to_remote_or_mixed_nodes(self):
        workflow = {"raster": {"class_type": RASTER, "inputs": {}}}
        with patch.dict(os.environ, {"H3_COMFY_ORG_API_KEY": "fixture"}):
            for origin, graph_value in (("http://comfy.invalid", workflow),
                                        ("http://127.0.0.1:0", {**workflow, "other": {"class_type": "CustomNode", "inputs": {}}})):
                adapter = ComfyQueueAdapter(origin)
                with patch.object(adapter, "_request", return_value={"prompt_id": "fixture-prompt"}) as request:
                    adapter.submit(graph_value, "fixture-client")
                self.assertNotIn("extra_data", request.call_args.args[1])
