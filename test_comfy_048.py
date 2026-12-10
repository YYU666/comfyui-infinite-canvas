import tempfile
import unittest
from unittest.mock import patch

from comfy_workflow_starters import STARTERS, direct3d, ideogram, import_starter
from extension_dependencies import dependency_report
from workbench_doctor import WorkbenchDoctor
from workbench_queue import ComfyQueueAdapter
from workflow_extensions import ExtensionError, ExtensionStore


def definition(inputs, outputs, **metadata):
    return {"input": {"required": inputs}, "output": outputs, **metadata}


def combo(*options):
    return ["COMBO", {"options": list(options)}]


SEED_DEFINITIONS = {
    "ByteDanceSeedTTS3": definition({
        "text": ["STRING"], "voice": combo("Ryan (Male, English, American)", "Fixture voice"),
        "language": combo("auto", "English"), "speed": ["FLOAT", {"min": 0.5, "max": 2}],
        "volume": ["FLOAT", {"min": 0.5, "max": 2}], "pitch": ["INT", {"min": -12, "max": 12}],
        "markdown_filter": ["BOOLEAN"], "seed": ["INT"],
    }, ["AUDIO", "STRING"], api_node=True),
    "SaveAudioAdvanced": definition({
        "audio": ["AUDIO"], "filename_prefix": ["STRING"],
        "format": ["COMFY_DYNAMICCOMBO_V3", {"options": [{"key": "flac", "inputs": {"required": {}}}]}],
    }, ["AUDIO"]),
    "PreviewAny": definition({"source": ["*"]}, ["STRING"]),
}


class Comfy048Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = ExtensionStore(self.directory.name)

    def test_seed_tts_starter_uses_upstream_parameters_and_output_types(self):
        bundle = import_starter(self.store, "seed-tts-3", lambda: SEED_DEFINITIONS)
        node = bundle["nodes"][0]["definition"]
        properties = node["parameters"]["properties"]
        self.assertEqual(properties["node_speech__voice"]["enum"], ["Ryan (Male, English, American)", "Fixture voice"])
        self.assertEqual(properties["node_speech__pitch"]["maximum"], 12)
        prepared = self.store.prepare(bundle["digest"], {"nodeDefinitionId": "workflow", "parameters": {
            "node_speech__text": "Synthetic speech", "node_speech__voice": "Fixture voice",
            "node_speech__speed": 1.1, "node_speech__pitch": -2,
        }}, SEED_DEFINITIONS)
        graph = prepared["workflow"]
        self.assertEqual(graph["speech"]["inputs"]["text"], "Synthetic speech")
        self.assertEqual(graph["speech"]["inputs"]["pitch"], -2)
        self.assertEqual(graph["speech"]["inputs"]["speed"], 1.1)
        self.assertEqual(graph["audio"]["inputs"]["audio"], ["speech", 0])
        self.assertEqual(graph["subtitles"]["inputs"]["source"], ["speech", 1])
        self.assertEqual([row["type"] for row in prepared["outputs"]], ["audio", "text"])
        self.assertTrue(graph["audio"]["inputs"]["filename_prefix"].startswith("H3/extensions/"))
        with self.assertRaisesRegex(ExtensionError, "超出范围"):
            self.store.prepare(bundle["digest"], {"nodeDefinitionId": "workflow", "parameters": {
                "node_speech__speed": 2.1,
            }}, SEED_DEFINITIONS)

    def test_seed_tts_requires_api_node_and_limits_credential_forwarding(self):
        graph = STARTERS["seed-tts-3"][1]()
        with self.assertRaisesRegex(ExtensionError, "缺少节点"):
            import_starter(self.store, "seed-tts-3", lambda: {})
        without_api = {**SEED_DEFINITIONS, "ByteDanceSeedTTS3": {}}
        with self.assertRaisesRegex(ExtensionError, "未注册"):
            import_starter(self.store, "seed-tts-3", lambda: without_api)
        with patch.dict("os.environ", {"H3_COMFY_ORG_API_KEY": "fixture-placeholder"}, clear=True):
            for origin, prompt, forwards in [
                ("http://127.0.0.1:8080", graph, True),
                ("https://example.invalid", graph, False),
                ("http://127.0.0.1:8080", {**graph, "extra": {"class_type": "UnrelatedNode"}}, False),
            ]:
                adapter = ComfyQueueAdapter(origin)
                with patch.object(adapter, "_request", return_value={"prompt_id": "fixture"}) as request:
                    self.assertEqual(adapter.submit(prompt, "fixture"), "fixture")
                payload = request.call_args.args[1]
                self.assertEqual("extra_data" in payload, forwards)
                if forwards:
                    self.assertEqual(payload["extra_data"], {"api_key_comfy_org": "fixture-placeholder"})

    def test_direct3d_cascade_passes_latent_and_original_conditioning(self):
        graph = direct3d()
        self.assertEqual(graph["condition"]["inputs"]["mesh"], ["mesh", 0])
        for current, previous, conditioning in ((1024, 512, "condition"), (1536, 1024, "condition_1024")):
            self.assertEqual(graph[f"condition_{current}"]["inputs"], {
                "positive": [conditioning, 0], "samples": [f"sample_{previous}", 0], "resolution": str(current),
            })
            self.assertEqual(graph[f"sample_{current}"]["inputs"]["latent_image"], [f"condition_{current}", 2])
        self.assertEqual(graph["decode"]["inputs"]["samples"], ["sample_1536", 0])
        self.assertEqual(graph["save"]["inputs"]["mesh"], ["decode", 0])

    def test_ideogram_edit_passes_the_reference_to_three_distinct_stages(self):
        graph = ideogram(edit=True)
        self.assertEqual(graph["rewrite"]["inputs"]["images.image1"], ["reference", 0])
        self.assertEqual(graph["latent"]["inputs"]["images.image0"], ["resize", 0])
        self.assertEqual(graph["snapback"]["inputs"]["reference"], ["reference", 0])
        self.assertEqual(graph["encode"]["inputs"]["clip"], ["clip", 0])
        self.assertEqual(graph["sample"]["inputs"]["latent_image"], ["latent", 2])
        self.assertEqual(graph["schedule"]["inputs"], {
            "steps": 12, "width": ["size", 0], "height": ["size", 1], "mu": 1.25, "std": 2.25, "alpha": 0.25,
        })
        self.assertEqual(ideogram()["latent"]["inputs"]["width"], ["width", 0])

    def test_ideogram_has_no_model_download_offer_even_for_shared_components(self):
        graph = ideogram()
        info = {item["class_type"]: {} for item in graph.values()}
        bundle = import_starter(self.store, "ideogram46-text", lambda: info)
        info["VAELoader"] = definition({"vae_name": combo()}, ["VAE"])
        self.assertIn("仅限非商业研究", bundle["nodes"][0]["definition"]["description"])
        report = dependency_report(bundle, {"nodeDefinitionId": "workflow"}, info,
                                   {"vae/flux2-vae.safetensors": {"id": "fixture"}})
        vae = next(item for item in report["models"] if item["category"] == "vae")
        self.assertEqual(vae["status"], "missing")
        self.assertIsNone(vae["download"])

    def test_doctor_distinguishes_registry_and_h3_fields_on_old_and_new_backends(self):
        doctor = WorkbenchDoctor(workbench_root=self.directory.name, comfy_root=self.directory.name,
                                 projects_root=self.directory.name)
        with patch.object(doctor, "_json_url", return_value={}):
            old = doctor._nodes_check()
        self.assertEqual(old["direct3dV3Registered"], [])
        self.assertFalse(old["sparkAttention"])
        self.assertFalse(old["seedTts3Registered"])
        info = {**SEED_DEFINITIONS, "Direct3DV3Decode": {}, "Ideogram46MagicPrompt": {},
                "BlockSparseAttention": definition({
                    "selection": ["COMFY_DYNAMICCOMBO_V3", {"options": [{"key": "spark-attn"}]}],
                    "sink_conditioning": combo("exact_kv_and_rows", "text_and_audio"),
                }, ["MODEL"])}
        with patch.object(doctor, "_json_url", return_value=info):
            current = doctor._nodes_check()
        self.assertEqual(current["direct3dV3Registered"], ["Direct3DV3Decode"])
        self.assertEqual(current["ideogram46Registered"], ["Ideogram46MagicPrompt"])
        self.assertTrue(current["h3TextAndAudio"])
        self.assertTrue(current["seedTts3Registered"])
