"""CPU contract checks for the unregistered SeedVR2 3B embedded route."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

import native_seedvr2_embedded as embedded
from gpu_lease import GpuLeases
from native_seedvr2_image import BACKEND, RECIPE, read_workflow
from unified_native_queue import UnifiedNativeQueue

os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
os.environ["HF_HUB_OFFLINE"] = "1"
import torch
from safetensors.torch import load_file, save_file


def digest(tensor):
    return hashlib.sha256(tensor.view(torch.uint8).numpy().tobytes()).hexdigest()


def fixture_tensors():
    positive = torch.zeros((58, 5120), dtype=torch.bfloat16, device="cpu")
    negative = torch.ones((64, 5120), dtype=torch.bfloat16, device="cpu")
    return {"positive_conditioning": positive, "negative_conditioning": negative}


def recipe(model="seedvr2_3b", source="f" * 64):
    return {"recipe": RECIPE, "sourceNodeId": "source", "sourceAsset": f"assets/{source}.png",
            "model": model, "scale": 1.5, "seed": 0}


# For the scoped-loader test only. A stand-in with the exact upstream seam
# runs a small strict PyTorch module and observes the state it actually gets.
def load_torch_file_stripped(path, *, device):
    return load_file(str(path), device=device), {}


class TinyPinnedLoader:
    def _load_dit(self, path, *, compute_dtype=None):
        state, _ = load_torch_file_stripped(path, device="cpu")
        return self.layer.load_state_dict(state, strict=True), compute_dtype


class Seedvr2Embedded(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tensors = fixture_tensors()
        self.pins = {
            name: (tuple(value.shape), value.numel() * value.element_size(), digest(value))
            for name, value in self.tensors.items()
        }
        mocked = patch.object(embedded, "CONDITIONING", self.pins)
        mocked.start()
        self.addCleanup(mocked.stop)

    def write_dit(self, entries):
        path = self.root / "tiny.safetensors"
        save_file(entries, str(path))
        return path

    def verified(self, path):
        return embedded._verify_file(path, path.stat().st_size, embedded.file_sha256(path))

    def test_positive_alone_is_returned_and_negative_validated(self):
        path = self.write_dit({**self.tensors, "weight": torch.ones(2, 2)})
        self.assertTrue(torch.equal(embedded._read_conditions(path), self.tensors["positive_conditioning"]))
        bad_negative = self.tensors["negative_conditioning"].clone()
        bad_negative[0, 0] = -1
        with self.assertRaisesRegex(ValueError, "SHA-256.*negative"):
            embedded._read_conditions(self.write_dit({**self.tensors, "negative_conditioning": bad_negative}))

    def test_absence_alias_wrong_shape_dtype_and_sha_fail(self):
        for key in self.pins:
            with self.subTest(missing=key), self.assertRaisesRegex(ValueError, "缺少"):
                embedded._read_conditions(self.write_dit({name: value for name, value in self.tensors.items() if name != key}))
        cases = {
            "duplicate": ({**self.tensors, "model.diffusion_model.positive_conditioning": self.tensors["positive_conditioning"].clone()}, "重复"),
            "wrong shape": ({**self.tensors, "positive_conditioning": torch.zeros((57, 5120), dtype=torch.bfloat16)}, "形状"),
            "wrong dtype": ({**self.tensors, "positive_conditioning": torch.zeros((58, 5120), dtype=torch.float16)}, "类型"),
            "same size wrong content": ({**self.tensors, "positive_conditioning": torch.ones((58, 5120), dtype=torch.bfloat16)}, "SHA-256"),
        }
        for case, (entries, message) in cases.items():
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, message):
                embedded._read_conditions(self.write_dit(entries))

    def test_external_archive_never_deserialized_and_conflict_refused(self):
        folder = self.root / "text_encoders"
        folder.mkdir()
        archive = folder / "seedvr2_pos_emb.pt"
        data = b"trusted fixture bytes, never deserialized"
        matching = (len(data), hashlib.sha256(data).hexdigest())
        with patch.object(torch, "load", side_effect=AssertionError("no pickle reader")), \
                patch.object(embedded, "STANDALONE_POSITIVE", matching):
            archive.write_bytes(data)
            embedded._check_external_conflicts(self.root)
            (folder / "pos_emb.pt").write_bytes(b"x" * len(data))
            with self.assertRaisesRegex(ValueError, "来源冲突"):
                embedded._check_external_conflicts(self.root)

    def test_scoped_ingest_preserves_strict_unknown_key_error(self):
        loader = TinyPinnedLoader()
        loader.layer = torch.nn.Linear(2, 2, bias=False)
        engine = SimpleNamespace(NativeEngineLoader=TinyPinnedLoader, load_torch_file_stripped=load_torch_file_stripped)
        entries = {**self.tensors, "weight": torch.ones(2, 2)}
        proof = self.verified(self.write_dit(entries))
        keys, dtype = embedded._load_filtered_dit(engine, loader, proof)
        self.assertEqual((keys.missing_keys, keys.unexpected_keys, dtype), ([], [], "bfloat16"))
        self.assertIs(TinyPinnedLoader._load_dit.__globals__["load_torch_file_stripped"], load_torch_file_stripped)
        with self.assertRaisesRegex(RuntimeError, "positive_conditioning"):
            loader._load_dit(proof.path)
        dirty = self.verified(self.write_dit(dict(entries, unknown_weight=torch.ones(1))))
        with self.assertRaisesRegex(RuntimeError, "unknown_weight"):
            embedded._load_filtered_dit(engine, loader, dirty)

    def test_model_pin_and_replacement_rejected(self):
        path = self.write_dit(self.tensors)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            embedded._verify_file(path, path.stat().st_size, "0" * 64)
        proof = self.verified(path)
        path.write_bytes(b"new bytes")
        with self.assertRaisesRegex(ValueError, "已改变"):
            proof.require_unchanged()

    def test_grounded_recipe_rejects_7b_alt_condition_or_variable_seed(self):
        self.assertEqual(read_workflow(recipe())["seed"], 0)
        with self.assertRaisesRegex(ValueError, "仅支持"):
            read_workflow(recipe(model="seedvr2_7b"))
        with self.assertRaises(ValueError):
            read_workflow(dict(recipe(), conditioningFile="/some/file.pt"))
        with self.assertRaises(ValueError):
            read_workflow(dict(recipe(), seed=-1))

    def test_disabled_queue_before_device_or_legacy_fallback(self):
        queue = UnifiedNativeQueue(self.root / "queue.json", leases=GpuLeases(self.root / "leases", probe_legacy_comfy=False),
                                   device=lambda: self.fail("unexpected GPU inquiry"))
        self.assertFalse(queue.capabilities()[BACKEND]["registered"])
        payload = dict(executor=BACKEND, projectId="prj_fixture", nodeId="hd", requestId="0" * 32, workflow=recipe())
        with self.assertRaisesRegex(ValueError, "尚未接入"):
            queue.enqueue(payload)
        self.assertEqual(queue.snapshot()["jobs"], [])

    def test_runtime_blocks_comfy_and_network_without_installing_hook_in_test(self):
        expected = str(self.root / "src")
        spec = SimpleNamespace(origin=None, submodule_search_locations=[expected, "unrelated-src"])
        module = SimpleNamespace(__spec__=spec)
        with patch.object(embedded.sys, "path", []), \
                patch("importlib.util.find_spec", side_effect=lambda name: spec if name == "src" else None), \
                patch("importlib.import_module", return_value=module), \
                patch.object(embedded.sys, "addaudithook") as install:
            embedded._pin_worker_environment(self.root)
        self.assertEqual(module.__path__, [expected])
        self.assertEqual(module.__spec__.submodule_search_locations, [expected])
        [hook] = install.call_args.args
        with self.assertRaisesRegex(RuntimeError, "本地模型"):
            hook("socket.connect", ())
        with self.assertRaisesRegex(ImportError, "ComfyUI"):
            hook("import", ("comfy.model_management",))
        with patch.object(embedded.sys, "path", []), patch("importlib.util.find_spec", return_value=object()), \
                patch.object(embedded.sys, "addaudithook") as install:
            with self.assertRaisesRegex(RuntimeError, "ComfyUI"):
                embedded._pin_worker_environment(self.root)
            install.assert_not_called()

    def test_alpha_coverage_and_colors_survive_a_model_edge_perturbation(self):
        source = Image.new("RGBA", (32, 32), (255, 0, 255, 0))
        ImageDraw.Draw(source).rectangle((6, 6, 25, 25), fill=(23, 80, 220, 255))
        source.putpixel((5, 16), (23, 80, 220, 80))
        carrier = embedded.inference_pixels(source)
        self.assertEqual(carrier.getpixel((0, 0)), (128, 128, 128))
        model = Image.new("RGB", (64, 64), (250, 220, 20))
        result = embedded.restore_alpha(source, model)
        reference = source.resize(model.size, Image.Resampling.BILINEAR)
        x, y = 9, 32
        self.assertEqual(result.getpixel((x, y)), reference.getpixel((x, y)))
        self.assertEqual(result.getpixel((0, 0)), (0, 0, 0, 0))
        self.assertEqual(result.getpixel((32, 32)), (250, 220, 20, 255))
        self.assertEqual(result.getchannel("A").tobytes(),
                         source.getchannel("A").resize(model.size, Image.Resampling.BILINEAR).tobytes())

    def test_leased_worker_dispatch_validates_size_source_and_seed(self):
        source = self.root / "source.png"
        Image.new("RGB", (256, 384)).save(source)
        job = recipe(source=embedded.file_sha256(source))
        with patch("gpu_lease.adopt_worker_lease", return_value=False) as lease, \
                patch.object(embedded, "_render_image", side_effect=AssertionError("rendered without lease")):
            with self.assertRaisesRegex(RuntimeError, "GPU 租约"):
                embedded.run_image_in_leased_worker(job, source, self.root, self.root, lambda: False)
            lease.assert_called_once()
        with patch("gpu_lease.adopt_worker_lease", return_value=True), \
                patch.object(embedded, "verify_engine_sources", return_value=self.root), \
                patch.object(embedded, "admit_models", return_value="verified fixture") as admit, \
                patch.object(embedded, "_pin_worker_environment") as pin_runtime, \
                patch.object(embedded, "_render_image", return_value=[Image.new("RGB", (384, 576))]) as render:
            result = embedded.run_image_in_leased_worker(job, source, self.root, self.root, lambda: False)
            self.assertEqual(result.size, (384, 576))
            self.assertEqual(render.call_args.args[3], job)
            render.reset_mock()
            with self.assertRaisesRegex(ValueError, "摘要"):
                embedded.run_image_in_leased_worker(recipe(), source, self.root, self.root, lambda: False)
            self.assertIsNone(embedded.run_image_in_leased_worker(job, source, self.root, self.root, lambda: True))
            render.assert_not_called()
            self.assertEqual(admit.call_count, 1)
            pin_runtime.assert_called_once_with(self.root)


if __name__ == "__main__":
    unittest.main()
