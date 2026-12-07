import json
import unittest
from unittest.mock import patch

from agent_mcp import TOOLS
from agent_protocol import estimate_tokens
from hardware_metrics import HardwareMetrics
from workbench_queue import ComfyQueueAdapter
from workflow_extensions import ExtensionError, convert_api_json, inspect_package, validate_comfy


class ComfyPublicContractTests(unittest.TestCase):
    def test_matches_image_or_mask_and_carries_the_same_output_type(self):
        schema = ["COMFY_MATCHTYPE_V3", {"template": {"template_id": "input_type", "allowed_types": "IMAGE,MASK"}}]
        definitions = {
            "SolidMask": {"output": ["MASK"]},
            "ImageBlur": {"input": {"required": {"image": schema}}, "output": [schema[0]], "output_matchtypes": ["input_type"]},
            "ImageSharpen": {"input": {"required": {"image": schema}}, "output": [schema[0]], "output_matchtypes": ["input_type"]},
            "MaskToImage": {"input": {"required": {"mask": ["MASK"]}}},
        }
        graph = {
            "source": {"class_type": "SolidMask", "inputs": {}},
            "blur": {"class_type": "ImageBlur", "inputs": {"image": ["source", 0]}},
            "sharp": {"class_type": "ImageSharpen", "inputs": {"image": ["blur", 0]}},
            "convert": {"class_type": "MaskToImage", "inputs": {"mask": ["sharp", 0]}},
        }
        validate_comfy(graph, definitions)
        definitions["SolidMask"]["output"] = ["IMAGE"]
        with self.assertRaisesRegex(ExtensionError, "连接类型不匹配"):
            validate_comfy(graph, definitions)
        definitions["ImageBlur"] = {"input": {"required": {"image": ["IMAGE"]}}, "output": ["IMAGE"]}
        definitions["SolidMask"]["output"] = ["MASK"]
        with self.assertRaisesRegex(ExtensionError, "连接类型不匹配"):
            validate_comfy(graph, definitions)

    def test_wavelet_option_and_bake_output_index(self):
        graph = {
            "source": {"class_type": "BakeTextureFromViews", "inputs": {}},
            "color": {"class_type": "ColorTransfer", "inputs": {"image_target": ["source", 0], "image_ref": ["source", 0], "method": "wavelet", "source_stats": "per_frame"}},
        }
        options = ["reinhard_lab", "mkl_lab", "histogram", "wavelet"]
        definitions = {
            "BakeTextureFromViews": {"output": ["IMAGE", "MASK"], "output_name": ["image", "confidence"]},
            "ColorTransfer": {"input": {"required": {
                "image_target": ["IMAGE"], "image_ref": ["IMAGE"], "method": ["COMBO", {"options": options}],
                "source_stats": ["COMFY_DYNAMICCOMBO_V3", {"options": [{"key": "per_frame", "inputs": {}}]}],
            }}},
        }
        validate_comfy(graph, definitions)
        definitions["BakeTextureFromViews"]["output_name"][0] = "base_color"
        validate_comfy(graph, definitions)
        options.remove("wavelet")
        with self.assertRaises(ExtensionError) as error:
            validate_comfy(graph, definitions)
        self.assertEqual(error.exception.code, "COMFY_VALUE_MISSING")

    def test_splat_union_accepts_spz_and_rejects_glb(self):
        definitions = {
            "FixtureSPZSource": {"output": ["FILE_3D_SPZ"]},
            "File3DToSplat": {"input": {"required": {"model_3d": ["FILE_3D_SPLAT_ANY,FILE_3D_PLY,FILE_3D_SPLAT,FILE_3D_KSPLAT,FILE_3D_SPZ"]}}, "output": ["SPLAT"]},
        }
        graph = {"source": {"class_type": "FixtureSPZSource", "inputs": {}}, "splat": {"class_type": "File3DToSplat", "inputs": {"model_3d": ["source", 0]}}}
        validate_comfy(graph, definitions)
        definitions["FixtureSPZSource"]["output"][0] = "FILE_3D_GLB"
        with self.assertRaisesRegex(ExtensionError, "连接类型不匹配"):
            validate_comfy(graph, definitions)

    def test_text_output_is_declared_by_preview_any(self):
        workflow = {"source": {"class_type": "TextGenerateV2", "inputs": {}}, "preview": {"class_type": "PreviewAny", "inputs": {"source": ["source", 0]}}}
        package = convert_api_json(json.dumps(workflow).encode(), "text.json")
        definition = inspect_package(package)["nodes"][0]["definition"]
        self.assertEqual(definition["outputs"], [{"id": "text_preview", "type": "text", "nodeId": "preview"}])

    def test_queue_preflight_reads_the_current_v3_model_choices(self):
        adapter = ComfyQueueAdapter()
        graph = {"loader": {"class_type": "UNETLoader", "inputs": {"unet_name": "old.safetensors"}}}
        def registry(filename):
            return {"UNETLoader": {"input": {"required": {"unet_name": ["COMBO", {"options": [filename]}]}}}}
        with patch.object(adapter, "_request", side_effect=[registry("old.safetensors"), registry("new.safetensors")]) as request:
            self.assertEqual(adapter.preflight(graph)["models"], ["old.safetensors"])
            with self.assertRaisesRegex(ValueError, "old.safetensors"):
                adapter.preflight(graph)
            self.assertEqual([call.args[0] for call in request.call_args_list], ["/object_info", "/object_info"])

    def test_cpu_metrics_and_mcp_schema_budget(self):
        with patch("hardware_metrics.shutil.which") as probe:
            self.assertIsNone(HardwareMetrics(probe_gpu=False).read()["gpuName"])
            probe.assert_not_called()
        self.assertEqual(estimate_tokens({"tools": TOOLS}), 589)
