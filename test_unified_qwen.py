"""Qwen/H3 originals share the real unified dispatcher; generation primitives are CPU fixtures."""
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image
import psutil

from agent_protocol import AgentProtocol
from project_store import StoreError
from gpu_lease import GpuLeases
from native_qwen_recipe import WEIGHT_BYTES
from project_store import ProjectStore
from project_api import ProjectAPI
from test_unified_h3_video import ROOT, VideoFixture, until
from test_unified_native_runtime import DEVICE, host
from thumbnail_cache import ThumbnailCache


def create_shapes(store):
    """A small equivalent when the separately archived old project is unavailable."""
    doc = store.create("Portable Shapes")
    doc = store.open(doc["id"])
    nodes, edges = [], []
    for name, color in (("red", "red"), ("green", "green"), ("blue", "blue")):
        raw = io.BytesIO()
        Image.new("RGB", (96, 96), color).save(raw, format="PNG")
        body = raw.getvalue()
        asset = "assets/" + hashlib.sha256(body).hexdigest() + ".png"
        (store.root / doc["name"] / asset).write_bytes(body)
        nodes.append(dict(id=name, type="media", position=dict(x=0, y=len(nodes)*200),
                          data=dict(kind="image", title=name, assetPath=asset)))
        edges.append(dict(id=name+"-ref", source=name, sourceHandle="ref", target="generator", targetHandle="references"))
    nodes.append(dict(id="generator", type="generator", position=dict(x=420, y=100), data=dict(mode="qwenEdit", qwenModel="standard")))
    doc["canvas"].update(nodes=nodes, edges=edges)
    return store.save(doc["id"], doc, doc["revision"])


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(os.environ.get("H3_TEST_DIST_DIR"), "requires matching built UI and local Chromium")
class QwenBoundary(VideoFixture):
    def configure(self):
        if not hasattr(self, "qwen_env"):
            modelroot = self.root / "qwen-models"
            engine = self.root / "qwen-engine"
            for location in ("src/platform/runtime/native/engine.py", "src/pipelines/pipes/model_loader/qwen_image21/qwen_image21_clip.py"):
                marker = engine / location
                marker.parent.mkdir(parents=True)
                marker.touch()
            for group, weight in zip(("diffusion_models", "text_encoders", "vae", "loras"), WEIGHT_BYTES, strict=True):
                path = modelroot / group / weight
                path.parent.mkdir(parents=True)
                path.write_bytes(b"X")
            self.enterContext(patch.dict(WEIGHT_BYTES, {k: 1 for k in WEIGHT_BYTES}))
            self.qwen_env = {"REFMUSE_QWEN_IMAGE": "1", "REFMUSE_H3_IMAGE_PYTHON": sys.executable,
                "REFMUSE_H3_IMAGE_MODELS": str(modelroot), "REFMUSE_H3_IMAGE_ENGINE": str(engine)}
            self.enterContext(patch.dict(os.environ, self.qwen_env))
        host.configure_generation(self.server, False, leases=GpuLeases(self.root / "leases", probe_legacy_comfy=False),
                                  device=lambda: DEVICE, path=self.root / "queue.json")
        self.q = self.server.queue_manager
        self.addCleanup(self.q.stop)
        self.driver = self.q.drivers["native-h3-video"]
        self.driver.worker = ROOT / "tests/h3_video_cpu_worker.py"
        self.img = self.q.drivers["native-h3-image"]
        if self.img:
            self.img.worker = ROOT / "tests/qwen_cpu_worker.py"
        self.server.thumbnail_cache = ThumbnailCache(self.root / "thumbs", self.store, "disabled", comfy_enabled=False)

    def setUp(self):
        super().setUp()
        old = os.environ.get("REFMUSE_TEST_SHAPES_PROJECT")
        if old:
            # Only the public, neutral three-color receipt fixture. No original is opened or saved.
            path = Path(old)
            before = {p.relative_to(path).as_posix(): file_hash(p) for p in path.rglob("*") if p.is_file()}
            original = json.loads((path / "project.json").read_bytes())
            self.assertEqual(original["id"], "prj_portable_shapes")
            self.assertEqual({n["id"] for n in original["canvas"]["nodes"]},
                             {"red", "green", "blue", "generator", "result", "legacy"})
            self.addCleanup(lambda: self.assertEqual(before, {p.relative_to(path).as_posix(): file_hash(p)
                                                              for p in path.rglob("*") if p.is_file()}))
            shutil.copytree(path, self.store.root / "Portable Shapes")
            doc = self.store.open(original["id"])
        else:
            doc = create_shapes(self.store)
        self.project = doc["id"]
        self.folder = self.store.root / doc["name"]
        self.old_files = {p.name: file_hash(p) for p in (self.folder / "outputs").iterdir() if p.is_file()}
        self.update_qwen("use 图2 to edit 图1")
        self.q.start()

    def update_qwen(self, prompt, **extra):
        doc = self.store.get(self.project)
        node = next(n for n in doc["canvas"]["nodes"] if n["id"] == "generator")
        node["data"].update(mode="qwenEdit", qwenModel="standard", imageLora="none", seed=0, randomSeed=False,
                            qwenCacheDevice="auto", qwenRefResolution=96, qwenReferenceOrder=["blue","red","green"],
                            qwenSteps=40, prompt=prompt, status="idle")
        node["data"].update(extra)
        self.store.save(self.project, doc, doc["revision"])

    def original_intact(self):
        for name, sha in self.old_files.items():
            self.assertEqual(file_hash(self.folder / "outputs" / name), sha)

    def check_terminals(self, jobs):
        events = self.q.wait_completions(timeout=0)["events"]
        for job in jobs:
            self.assertEqual(sum(e.get("jobId") == job for e in events), 1, events)

    def test_old_node_full_png_receipt_and_cold_reopen(self):
        trace = self.entry("browser-qwen", project_id=self.project)
        self.assertEqual(trace["submitted"], 1)
        self.assertEqual(trace["forbidden"], [])
        job = self.q.jobs[0]
        self.assertEqual((job["backend"], job["attempts"], job["comfyPromptId"]), ("native-h3-image", 1, None))
        path = self.img.scratch / job["executionId"]
        sample = json.loads((path / "sample-call.json").read_bytes())
        self.assertEqual((sample["steps"], sample["sampler"], sample["seed"], len(sample["sigmas"])), (40,"euler",0,41))
        expected = []
        doc = self.store.get(self.project)
        for name in ["blue", "red", "green"]:
            asset = next(n for n in doc["canvas"]["nodes"] if n["id"] == name)["data"]["assetPath"]
            expected.append(file_hash(self.folder / asset))
        self.assertEqual(sample["references"], expected)
        self.assertEqual(self.route("POST", "/api/queue", self.posts[-1])[1]["id"], job["id"])
        self.assertEqual(len(self.q.jobs), 1)
        self.q.stop()
        self.store.close()
        self.store = ProjectStore(self.root / "projects")
        self.addCleanup(self.store.close)
        self.server.project_store, self.server.project_api = self.store, ProjectAPI(self.store)
        self.store.open(self.project)
        self.configure()
        prefix = "/api/projects/" + self.project + "/nodes/"
        receipt = self.route("GET", prefix + trace["card"] + "/image-receipt")[1]
        self.assertEqual(receipt["status"], "matched", receipt)
        self.assertEqual([x["sha256"] for x in receipt["recipe"]["inputs"]], expected)
        self.assertEqual(receipt["recipe"]["steps"], 40)
        self.assertEqual(self.q.get(job["id"])["executionId"], receipt["recipe"]["run"])
        if self.old_files:
            self.assertEqual(self.route("GET", prefix + "legacy/image-receipt")[1]["status"], "legacy_unknown")
            self.assertEqual(self.route("GET", prefix + "result/image-receipt")[1]["status"], "matched")
        self.original_intact()
        (self.root / "qwen-browser.json").write_text(json.dumps({"browser": trace, "sample": sample, "history": receipt,
            "oldFilesUnchanged": self.old_files, "inputArchiveUsed": bool(self.old_files)}, indent=2), encoding="utf8")

    def test_qwen_and_h3_simultaneous_then_cancel_on_live_child(self):
        self.update_qwen("hold until cancel")
        self.q.pause()
        both = threading.Barrier(2)
        with ThreadPoolExecutor(2) as pool:
            image = pool.submit(self.entry, "browser-qwen-submit", None, both, self.project)
            video = pool.submit(self.entry, "browser-h3-agent-submit", None, both, self.id)
            image_id = image.result()["queueJobId"]
            video_id = video.result()["queueJobId"]
        self.q.set_priority(image_id, 10)
        self.q.pause(False)
        imrun = until(lambda: self.q.get(image_id).get("executionId"))
        folder = self.img.scratch / imrun
        until(lambda: (folder / "sample-call.json").exists())
        process = psutil.Process(json.loads((folder / "sample-call.json").read_bytes())["pid"])
        holder = until(lambda: self.q.get(video_id).get("gpuHolder"))
        self.assertEqual(holder["run"], imrun)
        self.assertEqual(self.route("POST", "/api/queue/" + image_id + "/cancel")[1]["status"], "running")
        until(lambda: (folder / "observed-cancel").is_file())
        time.sleep(.25)
        self.assertTrue(process.is_running())
        self.assertIsNone(self.q.get(video_id)["executionId"])
        self.assertFalse(self.driver.scratch.exists())

        video_entries = {}
        clean_attempt = self.driver._clean_attempt

        def capture_video_entry(attempt):
            try:
                video_entries[attempt.name] = json.loads((attempt / "entered.json").read_bytes())
            finally:
                clean_attempt(attempt)

        self.enterContext(patch.object(self.driver, "_clean_attempt", side_effect=capture_video_entry))
        allowed = time.monotonic()
        (folder / "allow-exit").touch()
        self.wait_job(image_id, "cancelled")
        success = self.wait_job(video_id, "done")
        video_run = success["executionId"]
        video_entered = video_entries[video_run]
        self.assertGreaterEqual(video_entered["at"], allowed)
        self.assertFalse((self.driver.scratch / video_run / "entered.json").exists())
        self.assertFalse(process.is_running())
        self.entry("finish", success, project_id=self.id)
        self.assertEqual(self.entry("cold", project_id=self.id)["videoReceipt"]["owner"]["jobId"], video_id)
        self.check_terminals((image_id, video_id))
        self.original_intact()
        self.assertEqual(sorted(p.name for p in (self.folder / "outputs").iterdir()), sorted(self.old_files))
        (self.root / "qwen-h3-boundary.json").write_text(json.dumps(dict(cpuFixture=True, concurrentSubmissions=2,
            qwen=image_id, h3=video_id, holder=holder, cancelObservedAlive=True, h3DispatchBeforeExit=False,
            exitAllowedAt=allowed, h3EnteredAt=video_entered["at"], terminalEventsPerJob=1), indent=2), encoding="utf8")

    def test_readonly_then_reregister_once_without_second_sample(self):
        self.update_qwen("pause publication")
        node = self.entry("browser-qwen-agent-submit", project_id=self.project)
        jid = node["queueJobId"]
        run = until(lambda: self.q.get(jid).get("executionId"))
        folder = self.img.scratch / run
        until(lambda: (folder / "sample-call.json").exists())
        worker = psutil.Process(json.loads((folder / "sample-call.json").read_bytes())["pid"])
        self.store.release(self.project)
        self.store.open(self.project, read_only=True)
        (folder / "allow-output").touch()
        until(lambda: "恢复可写" in self.q.get(jid)["stage"])
        self.assertFalse(worker.is_running())
        self.assertFalse((self.folder / "outputs" / f"H3_Image_{run}.png").exists())
        video = self.entry("agent")
        self.wait_job(video["queueJobId"], "done")
        self.store.open(self.project)
        image = self.wait_job(jid, "done")
        self.assertEqual((image["executionId"], image["attempts"]), (run, 1))
        reopened = self.entry("browser-qwen-reopen", image, project_id=self.project)
        self.assertEqual(reopened["submitted"], 0)
        doc = self.store.get(self.project)
        self.assertEqual(sum(n["data"].get("sourceQueueJobId") == jid for n in doc["canvas"]["nodes"]), 1)
        self.check_terminals((jid, video["queueJobId"]))
        self.assertTrue((self.folder / "outputs" / f"H3_Image_{run}.png.receipt.json").is_file())
        self.original_intact()

    def test_headless_apply_rejects_generation_before_project_write(self):
        before = self.store.get(self.project)
        protocol = AgentProtocol(self.store, self.q)
        for dry in (True, False):
            with self.assertRaises(StoreError) as caught:
                protocol.apply(self.project, {"opId":"negative", "revision":before["revision"], "dryRun":dry,
                    "ops":[{"op":"generate","target":"generator","workflow":{"sample":{"steps":40}}}]})
            self.assertEqual(caught.exception.code, "CURRENT_CANVAS_REQUIRED")
        self.assertEqual(before, self.store.get(self.project))
        self.assertFalse(self.q.jobs)

    def test_prequeue_rejections_and_worker_failure(self):
        for patch_, message in (({"qwenCacheDevice":"cpu"}, "CPU"), ({"qwenSteps":8}, "40")):
            self.update_qwen("invalid setting", **patch_)
            trace = self.entry("browser-qwen-agent-reject", project_id=self.project)
            self.assertIn(message, str(trace["rejected"]))
            self.assertEqual(self.q.jobs, [])
        self.update_qwen("intentional failure")
        node = self.entry("browser-qwen-agent-submit", project_id=self.project)
        failed = self.wait_job(node["queueJobId"], "error")
        self.assertIn("controlled Qwen failure", str(failed["error"]))
        self.original_intact()
        payload = self.posts[-1]
        # A direct caller matching the saved marker must obey the same reference
        # bounds as the editor, even when the graph otherwise matches exactly.
        bad = copy.deepcopy(payload)
        bad["requestId"] = "e"*32
        compiled = "Edit <image1>: use <image4>"
        bad["workflow"]["encode"]["inputs"]["prompt"] = compiled
        marker = next(n for n in self.store.get(self.project)["canvas"]["nodes"]
                      if n["id"] == "generator")["data"]["nativeQwenRun"]
        self.update_qwen("use 图4", nativeQwenRun={**marker, "prompt": compiled, "id": bad["requestId"]})
        code, detail = self.route("POST", "/api/queue", bad)
        self.assertEqual(code, 400)
        self.assertIn("图4未连接", detail["message"])
        self.assertEqual(len(self.q.jobs), 1)
        self.update_qwen("missing", nativeQwenRun={})
        remain = len(self.q.jobs)
        self.img.weights()[next(iter(WEIGHT_BYTES))].unlink()
        code, detail = self.route("POST", "/api/queue", {**payload, "requestId": "f"*32})
        self.assertEqual(code, 400)
        self.assertIn("缺少", detail["message"])
        self.assertEqual(len(self.q.jobs), remain)
        self.check_terminals([node["queueJobId"]])
