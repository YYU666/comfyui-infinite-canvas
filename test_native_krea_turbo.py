"""Official Turbo contract through the real canvas and queue, using a CPU worker substitute."""

import hashlib
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import native_krea_turbo as krea
from gpu_lease import GpuLeases
from native_image_receipt import file_hash
from project_api import ProjectAPI
from project_store import ProjectStore, StoreError
from test_unified_h3_video import ROOT, VideoFixture
from test_unified_native_runtime import DEVICE, host
from thumbnail_cache import ThumbnailCache
from workbench_queue import QueueManager


class KreaTurboFixture(VideoFixture):
    def configure(self):
        if not hasattr(self, "krea_env"):
            self.models = self.root / "official-models"
            specs, files = {}, {}
            for role, (name, _, _) in krea.FILES.items():
                sample = ("CPU-only Krea fixture " + role).encode()
                path = self.models / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(sample)
                specs[role] = (name, len(sample), hashlib.sha256(sample).hexdigest())
                files[role] = dict(file=path.name, sha256=specs[role][2], stamp=krea.stamp(path))
            self.dit = self.models / specs["dit"][0]
            self.vae = self.models / specs["vae"][0]
            self.proof_file = self.root / "official-model-proof.json"
            self.proof = dict(version=1, engine=krea.REVISION, files=files)
            self.proof_file.write_text(json.dumps(self.proof), encoding="utf-8")
            self.enterContext(patch.dict(krea.FILES, specs, clear=True))
            self.enterContext(patch.object(krea, "verify_engine"))
            self.enterContext(patch.object(krea, "verify_worker_dependencies"))
            self.krea_env = {
                "REFMUSE_QWEN_IMAGE": "0", "REFMUSE_KREA2_TURBO": "1",
                "REFMUSE_H3_IMAGE_PYTHON": sys.executable, "REFMUSE_H3_IMAGE_ENGINE": str(self.root / "engine"),
                "REFMUSE_KREA2_TURBO_MODELS": str(self.models), "REFMUSE_KREA2_TURBO_PROOF": str(self.proof_file),
            }
            self.enterContext(patch.dict(os.environ, self.krea_env))
        self.device_probe = Mock(return_value=DEVICE)
        host.configure_generation(self.server, False, leases=GpuLeases(self.root / "leases", probe_legacy_comfy=False),
                                  device=self.device_probe, path=self.root / "queue.json")
        self.q = self.server.queue_manager
        self.addCleanup(self.q.stop)
        self.server.thumbnail_cache = ThumbnailCache(self.root / "thumbs", self.store, "disabled", comfy_enabled=False)
        self.driver = self.q.drivers["native-h3-video"]
        self.img = self.q.drivers["native-h3-image"]
        if self.img:
            self.img.worker = ROOT / "tests/qwen_cpu_worker.py"

    def setUp(self):
        super().setUp()
        doc = self.store.get(self.id)
        node = doc["canvas"]["nodes"][0]
        node["id"] = "generator"
        node["data"] = dict(mode="image", imageModel="krea2", ratio="1:1", imageLora="none",
                            seed=0, randomSeed=False, title="CPU 合成箱体", prompt="Synthetic blue field case")
        self.store.save(self.id, doc, doc["revision"])

    def saved_request(self, *, model=krea.MODEL):
        doc = self.store.get(self.id)
        data = doc["canvas"]["nodes"][0]["data"]
        request = "8" * 32
        data.update(imageModel=model, nativeQwenRun=dict(id=request, model=model, seed=0, prompt=data["prompt"]))
        self.store.save(self.id, doc, doc["revision"])
        return dict(executor="native-h3-image", requestId=request, nodeId="generator", projectId=self.id,
                    workflow={krea.KEY: dict(recipe=krea.RECIPE, seed=0, prompt=data["prompt"])})

    def assert_rejected(self, message, payload):
        self.device_probe.reset_mock()
        status, error = self.route("POST", "/api/queue", payload)
        self.assertEqual(status, 400, error)
        self.assertIn(message, error.get("message", str(error)))
        self.assertEqual(len(self.q.jobs), 0)
        self.device_probe.assert_not_called()
        self.legacy.assert_not_called()

    def test_opt_in_raw_and_missing_weight_rejected_before_gate(self):
        disabled = dict(self.krea_env, REFMUSE_KREA2_TURBO="0")
        from native_h3_image import configured_native_image
        self.assertIsNone(configured_native_image(self.store, self.root, comfy_enabled=False,
                                                 native3d_only=False, env=disabled))
        self.assertIsNone(configured_native_image(self.store, self.root, comfy_enabled=True,
                                                 native3d_only=False, env=self.krea_env))
        payload = self.saved_request()
        self.assertTrue(self.q.capabilities()["native-h3-image"]["kreaTurbo"]["ready"])
        legacy_queue = QueueManager(adapter=Mock(), path=self.root / "unused-comfy-queue.json")
        with self.assertRaisesRegex(ValueError, "独立执行器"):
            legacy_queue.enqueue(payload)
        self.assertFalse(legacy_queue.jobs)
        legacy_queue.adapter.submit.assert_not_called()
        raw_recipe = {krea.KEY: dict(payload["workflow"][krea.KEY], recipe="krea2-raw")}
        self.assert_rejected("官方 FP8", dict(payload, workflow=raw_recipe))
        wrong = json.loads(json.dumps(self.proof))
        # A Raw file even renamed to the Turbo name and given a same-size proof
        # still cannot claim the pinned Turbo content digest.
        wrong["files"]["dit"]["sha256"] = "f99bb0ff8e362b77342bc4994e0c50906fe7ef7074864b181b7d48d2fa6d03d7"
        self.proof_file.write_text(json.dumps(wrong), encoding="utf-8")
        self.assert_rejected("SHA-256", payload)
        self.proof_file.write_text(json.dumps(self.proof), encoding="utf-8")
        self.vae.unlink()
        self.assert_rejected(self.vae.name, payload)
        self.vae.write_bytes(b"CPU-only Krea fixture vae")
        # Replacing the same pathname, even with the correct bytes, requires a new trusted stamp.
        self.assert_rejected("文件身份", payload)
        self.proof["files"]["vae"]["stamp"] = krea.stamp(self.vae)
        self.proof_file.write_text(json.dumps(self.proof), encoding="utf-8")
        self.assertTrue(self.q.capabilities()["native-h3-image"]["kreaTurbo"]["ready"])
        self.assert_rejected("模型", self.saved_request(model="krea2"))
        self.img.krea = None
        self.assert_rejected("未启用", payload)

    def test_unreadable_weights_project_and_missing_worker_dependencies(self):
        payload = self.saved_request()
        self.img.krea.engine_error = "官方 Krea Worker 缺少依赖：torch"
        self.assert_rejected("缺少依赖：torch", payload)
        self.img.krea.engine_error = None
        original_open = Path.open

        def open_without_vae(path, *args, **kwargs):
            if path == self.vae:
                raise PermissionError("fixture")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", open_without_vae):
            self.assert_rejected("无权读取", payload)
        with patch.object(self.store, "native_output_folder", side_effect=StoreError("READ_ONLY", "项目只读", 403)):
            self.assert_rejected("项目只读", payload)

    @unittest.skipUnless(os.environ.get("H3_TEST_DIST_DIR"), "requires matching built UI")
    def test_manual_agent_and_cold_reopen_use_one_native_workflow(self):
        self.q.start()
        manual = self.entry("browser-krea")
        job = self.q.jobs[0]
        self.assertEqual((job["backend"], job["attempts"], job["comfyPromptId"]), ("native-h3-image", 1, None))
        self.assertEqual(len(self.q.jobs), 1)
        self.assertEqual(self.posts[0]["workflow"][krea.KEY]["seed"], 0)
        self.assertEqual(manual["playback"], {"width": 768, "height": 768})
        receipt_url = f"/api/projects/{self.id}/nodes/{manual['card']}/image-receipt"
        receipt = self.route("GET", receipt_url)[1]
        self.assertEqual(receipt["status"], "matched", receipt)
        recipe = receipt["recipe"]
        self.assertEqual((recipe["family"], recipe["sigmasSha256"], recipe["steps"], recipe["cfg"], recipe["inputs"]),
                         (krea.MODEL, krea.SIGMAS_SHA256, 8, 1, []))
        self.assertEqual(recipe["weightsSha256"], [sha for _, _, sha in krea.FILES.values()])
        sample = json.loads((self.img.scratch / job["executionId"] / "sample-call.json").read_bytes())
        self.assertEqual((sample["mock"], sample["seed"], len(sample["sigmas"]), sample["refPixels"]),
                         (True, 0, 9, []))
        final_path = self.store.native_output_folder(self.id) / ("H3_Image_" + job["executionId"] + ".png")
        digest = file_hash(final_path)
        self.assertEqual(digest, recipe["outputSha256"])

        self.q.stop()
        self.store.close()
        self.store = ProjectStore(self.root / "projects")
        self.addCleanup(self.store.close)
        self.store.open(self.id)
        self.server.project_store, self.server.project_api = self.store, ProjectAPI(self.store)
        self.configure()
        self.health = self.route("GET", "/api/health")[1]
        self.q.start()
        cold = self.entry("browser-krea-reopen", job=job)
        self.assertEqual((cold["card"], cold["submitted"]), (manual["card"], 0))
        self.assertEqual(len(self.q.jobs), 1)
        self.assertEqual(self.route("GET", receipt_url)[1], receipt)
        self.assertEqual(file_hash(final_path), digest)

        agent = self.entry("browser-krea-agent")
        self.assertNotEqual(agent["card"], manual["card"])
        self.assertEqual(self.posts[1]["workflow"], self.posts[0]["workflow"])
        self.assertEqual(len(self.q.jobs), 2)
        self.assertEqual(file_hash(final_path), digest)
        self.http.assert_not_called()
        self.legacy.assert_not_called()
        (self.root / "krea-cpu-acceptance.json").write_text(json.dumps(
            dict(manual=manual, agent=agent, cold=cold, receipt=receipt, sample=sample,
                 fixture=True, realInference=False), indent=2), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
