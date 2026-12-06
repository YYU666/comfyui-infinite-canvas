"""Real isolated queue dispatcher and Worker lifecycle with a CPU render substitution."""
import base64
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw
from gpu_lease import GpuLeases
from native_seedvr2_image import BACKEND, DIT, MODEL, RECIPE, VAE, file_sha256
from native_seedvr2_service import ENABLE, LOCATIONS, Seedvr2Adapter
from project_store import ProjectStore
from thumbnail_cache import ThumbnailCache
import video_workbench_launcher as host
from workbench_lifecycle import atomic_write_json

DEVICE = "gpu-12345678-1234-1234-1234-1234567890ab"


class HTTP:
    def __init__(self, body=None):
        encoded = json.dumps(body or {}).encode()
        self.rfile = io.BytesIO(encoded)
        self.headers = {"Content-Length": str(len(encoded))}
        self.result = None

    def send_json(self, status, body):
        self.result = status, body


class Seedvr2QueueIntegration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runtime, self.data, self.projects = (self.root / value for value in ("runtime", "data", "projects"))
        self.runtime.mkdir()
        self.engine = self.root / "cpu-fixture-engine"
        self.models = self.root / "cpu-fixture-models"
        self.path = self.runtime / "unified-queue.json"
        self.scratch = self.runtime / "seedvr2-worker"
        pipe = self.engine / "src/pipelines/pipes/generator/seedvr2/main.py"
        pipe.parent.mkdir(parents=True)
        pipe.write_text("class GeneratorSeedVR2Pipe:\n    def process(self): pass\n", encoding="utf-8")
        for directory, (name, _size), content in (("diffusion_models", DIT, b"fixture-3b"),
                                                     ("vae", VAE, b"fixture-vae")):
            target = self.models / directory / name
            target.parent.mkdir(parents=True)
            target.write_bytes(content)
        env = {key: value for key, value in os.environ.items() if not key.startswith(("REFMUSE_", "H3_"))}
        env.update({ENABLE: "1", **dict(zip(LOCATIONS, (sys.executable, str(self.engine), str(self.models)))),  "H3_WORKBENCH_RUNTIME_DIR": str(self.runtime),
                    "H3_WORKBENCH_DATA_DIR": str(self.data), "H3_PROJECTS_ROOT": str(self.projects),
                    "H3_WORKBENCH_MODE": "unified-native", "H3_COMFY_AUTOSTART": "0",
                    "CUDA_VISIBLE_DEVICES": "-1"})
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(Seedvr2Adapter, "worker", Path(__file__).resolve().parent / "tests/seedvr2_queue_cpu_worker.py"))
        self.probe_comfy = self.enterContext(patch("gpu_lease._reconcile_comfy", side_effect=AssertionError("legacy Comfy probe")))
        self.legacy = self.enterContext(patch.object(host, "ComfyQueueAdapter", side_effect=AssertionError("legacy Comfy adapter")))
        self.leases = GpuLeases(self.runtime / "leases", probe_legacy_comfy=False)
        self.store = ProjectStore(self.projects)
        self.addCleanup(self.store.close)
        self.device_probes = 0

    def device(self):
        self.device_probes += 1
        return DEVICE

    def configure(self):
        server = SimpleNamespace(unified_native=True, settings=SimpleNamespace(data={"queue": {"concurrency": 1}}),
                                 project_store=self.store)
        host.configure_generation(server, False, path=self.path, leases=self.leases, device=self.device)
        self.addCleanup(server.queue_manager.stop)
        return server

    def health(self, server):
        target = object.__new__(host.WorkbenchHandler)
        target.server = server
        server.server_port, server.token, server.started_at = 4371, "fixture-only", "fixture"
        target.path, target.command = "/api/health", "GET"
        target.headers = {"Host": "127.0.0.1:4371", "X-H3-Token": "fixture-only"}
        reply = HTTP()
        target.send_json = reply.send_json
        target.do_GET()
        code, body = reply.result
        self.assertEqual(code, 200)
        self.assertFalse(body["comfy"]["enabled"])
        return body

    def project(self, seed=0):
        doc = self.store.create(f"isolated-seed-{seed}")
        pid = doc["id"]
        with io.BytesIO() as content:
            Image.new("RGB", (64, 96)).save(content, format="PNG")
            content.seek(0)
            source = self.store.put_asset(pid, "source.png", content, "image/png")["asset"]["path"]
        recipe = {"recipe": RECIPE, "model": MODEL, "sourceNodeId": "source", "sourceAsset": source,
                  "scale": 1.5, "seed": seed}
        request = format(seed + 17, "032x")
        doc = self.store.get(pid)
        doc["canvas"] = {"nodes": [
            {"id": "source", "type": "media", "position": {"x": 0, "y": 0}, "data": {"kind": "image", "assetPath": source}},
            {"id": "hd", "type": "generator", "position": {"x": 330, "y": 0}, "data": {
                "mode": "imageUpscale", "seed": seed, "upscaleModel": MODEL, "imageScale": 1.5,
                "nativeSeedvr2Run": dict(recipe, id=request)}},
        ], "edges": [{"id": "from-png", "source": "source", "sourceHandle": "ref", "target": "hd", "targetHandle": "guide"}],
                         "viewport": {"x": 0, "y": 0, "zoom": 1}}
        self.store.save(pid, doc, doc["revision"])
        return {"projectId": pid, "nodeId": "hd", "requestId": request, "executor": BACKEND, "workflow": recipe}

    def post(self, server, body):
        reply = HTTP(body)
        self.assertTrue(server.queue_api.handle_post(reply, "/api/queue"))
        return reply.result

    def wait_until(self, predicate):
        end = time.monotonic() + 14
        while time.monotonic() < end:
            result = predicate()
            if result:
                return result
            time.sleep(.025)
        self.fail("test timed out")

    def terminal(self, server, job_id):
        def get():
            job = server.queue_manager.get(job_id)
            return job if job["status"] in {"done", "error", "cancelled"} else None
        return self.wait_until(get)

    def assert_clean(self, server):
        self.assertEqual(server.queue_manager.snapshot()["jobs"], [])
        self.assertEqual(self.device_probes, 0)
        self.probe_comfy.assert_not_called()
        self.legacy.assert_not_called()

    def test_default_and_relative_paths_never_run_probe(self):
        request = self.project()
        with patch.dict(os.environ, {ENABLE: ""}):
            default = self.configure()
            self.assertFalse(self.health(default)["executors"][BACKEND]["registered"])
            self.assertEqual(self.post(default, request)[0], 400)
            self.assert_clean(default)
        with patch.dict(os.environ, {LOCATIONS[2]: "relative-models"}):
            wrong_scope = self.configure()
            self.assertFalse(self.health(wrong_scope)["executors"][BACKEND]["registered"])
            self.assertEqual(self.post(wrong_scope, request)[0], 400)
            self.assert_clean(wrong_scope)
        self.assertFalse(self.scratch.exists())

    def test_reject_bad_preflight_hash_and_drift_before_job_or_gpu(self):
        model = self.models / "diffusion_models" / DIT[0]
        model.write_bytes(b"wrong 3b")
        blocked = self.configure()
        capability = self.health(blocked)["executors"][BACKEND]
        self.assertFalse(capability["registered"])
        self.assertIn("SHA-256", capability["reason"])
        self.assertEqual(self.post(blocked, self.project())[0], 400)
        self.assert_clean(blocked)
        model.write_bytes(b"fixture-3b")
        ready = self.configure()
        state = self.health(ready)["executors"][BACKEND]
        self.assertTrue(state["registered"] and state["preflight"])
        model.write_bytes(b"wrong 3b")
        self.assertFalse(self.health(ready)["executors"][BACKEND]["preflight"])
        self.assertEqual(self.post(ready, self.project(seed=1))[0], 400)
        self.assert_clean(ready)
        self.assertTrue(all(folder.name.startswith("probe-") for folder in self.scratch.iterdir()))

    def test_missing_dependencies_and_unwritable_project_reject_before_gpu(self):
        request = self.project()
        with patch("native_seedvr2_service.subprocess.run", side_effect=PermissionError("Worker dependency access refused")):
            blocked = self.configure()
        status, body = self.post(blocked, request)
        self.assertEqual(status, 400)
        self.assertIn("Worker dependency access refused", body["message"])
        self.assert_clean(blocked)
        ready = self.configure()
        with patch.object(self.store, "native_output_folder", side_effect=PermissionError("Project output access refused")):
            status, body = self.post(ready, request)
        self.assertEqual(status, 400)
        self.assertIn("Project output access refused", body["message"])
        self.assert_clean(ready)

    def test_drift_while_queued_blocks_worker_before_second_device_check(self):
        server = self.configure()
        request = self.project()
        code, job = self.post(server, request)
        self.assertEqual(code, 201)
        probes_at_admission = self.device_probes
        (self.models / "diffusion_models" / DIT[0]).write_bytes(b"changed after admission")
        server.queue_manager.start()
        rejected = self.terminal(server, job["id"])
        self.assertEqual(rejected["status"], "error", rejected)
        self.assertIn("预检失效", rejected["error"]["message"])
        self.assertEqual(self.device_probes, probes_at_admission)
        self.assertTrue(all(folder.name.startswith("probe-") for folder in self.scratch.iterdir()))
        self.assertFalse(self.leases.has_owner(DEVICE))

    def test_actual_native_dispatch_publish_and_recover_exact_job(self):
        server = self.configure()
        cap = self.health(server)["executors"][BACKEND]
        self.assertEqual(cap, {"registered": True, "recipe": RECIPE, "model": MODEL, "preflight": True, "reason": None})
        request = self.project()
        unknown = dict(request, workflow=dict(request["workflow"], model="seedvr2_7b"))
        self.assertEqual(self.post(server, unknown)[0], 400)
        self.assert_clean(server)
        server.queue_manager.start()
        code, submitted = self.post(server, request)
        self.assertEqual(code, 201, submitted)
        job = self.terminal(server, submitted["id"])
        self.assertEqual(job["status"], "done", job)
        output = job["history"]["outputs"]["seedvr2"]["images"][0]
        folder = self.scratch / job["executionId"]
        fixture = json.loads((folder / "cpu_fixture.json").read_bytes())
        self.assertTrue(fixture["nativeWorker"] and fixture["cpuSubstitution"])
        self.assertEqual(fixture["seed"], 0)
        self.assertFalse(fixture["modelLoad"] or fixture["cuda"])
        self.assertNotEqual(fixture["pid"], os.getpid())
        path = self.store.asset_file(request["projectId"], output["assetPath"])
        self.assertEqual(path.name, f"H3_SeedVR2_Image_{job['executionId']}.png")
        self.assertEqual(output["seedvr2Receipt"]["outputSize"], [96, 144])
        self.assertEqual(output["seedvr2Receipt"]["outputSha256"], file_sha256(path))
        self.assertEqual(self.post(server, request)[1]["id"], job["id"])
        self.assertFalse(self.leases.has_owner(DEVICE))
        server.queue_manager.stop()
        self.store.close()
        reopened = self.configure()
        status, recovered = self.post(reopened, dict(request, action="seedvr2Status"))
        self.assertEqual(status, 200)
        self.assertEqual(recovered["job"]["executionId"], job["executionId"])
        self.assertEqual(recovered["job"]["history"], job["history"])
        self.assertEqual(self.store.asset_file(request["projectId"], output["assetPath"]), path)
        self.assertEqual(len(reopened.queue_manager.snapshot()["jobs"]), 1)
        evidence = os.environ.get("SEEDVR2_QUEUE_EVIDENCE")
        if evidence:
            atomic_write_json(Path(evidence), {"capability": cap, "cpuWorker": fixture, "published": output,
                              "reopenedSameJobAndOutput": True, "nativeBackend": job["backend"], "gpuLeaseReleased": True})

    def test_cancel_after_publish_only_removes_this_attempt_output(self):
        server = self.configure()
        request = self.project()
        driver = server.queue_manager.drivers[BACKEND]
        publish = driver._publish
        published, continue_to_commit = threading.Event(), threading.Event()

        def stage_at_publish(job, folder, saved, cancel):
            outputs = publish(job, folder, saved, cancel)
            published.set()
            if not continue_to_commit.wait(10):
                raise RuntimeError("fixture did not release the publish barrier")
            return outputs

        project_outputs = self.store.native_output_folder(request["projectId"], writable=True)
        old_file = project_outputs / "old.png"
        Image.new("RGB", (24, 24)).save(old_file)
        old_sha = file_sha256(old_file)
        with patch.object(driver, "_publish", new=stage_at_publish):
            server.queue_manager.start()
            code, job = self.post(server, request)
            self.assertEqual(code, 201)
            try:
                self.assertTrue(published.wait(12))
                self.assertEqual(len(list(project_outputs.glob("H3_SeedVR2_Image_*.png"))), 1)
                self.assertEqual(self.post(server, dict(request, action="seedvr2Cancel"))[0], 200)
            finally:
                continue_to_commit.set()
            status = self.terminal(server, job["id"])
        self.assertEqual(status["status"], "cancelled")
        self.assertFalse(status.get("history"))
        self.assertEqual(list(project_outputs.iterdir()), [old_file])
        self.assertEqual(file_sha256(old_file), old_sha)
        self.assertTrue((self.scratch / status["executionId"] / "result.png").is_file())
        self.assertFalse(self.leases.has_owner(DEVICE))

    def test_failed_receipts_and_cancel_leave_no_project_result_and_release(self):
        server = self.configure()
        server.queue_manager.start()
        for seed, expected in ((2, "模拟原生加载失败"), (4, "SHA-256 不匹配")):
            with self.subTest(seed=seed):
                request = self.project(seed)
                code, job = self.post(server, request)
                self.assertEqual(code, 201)
                failed = self.terminal(server, job["id"])
                self.assertEqual(failed["status"], "error", failed)
                self.assertIn(expected, failed["error"]["message"])
                self.assertFalse(failed.get("history"))
                self.assertEqual(list(self.store.native_output_folder(request["projectId"]).iterdir()), [])
                self.assertFalse(self.leases.has_owner(DEVICE))
        request = self.project(seed=3)
        code, job = self.post(server, request)
        self.assertEqual(code, 201)
        self.wait_until(lambda: any(self.scratch.glob("*/cpu_fixture.json")) and
                        any(row["status"] == "running" and (self.scratch / row["executionId"] / "cpu_fixture.json").is_file()
                            for row in server.queue_manager.snapshot()["jobs"] if row["id"] == job["id"]))
        self.assertEqual(self.post(server, dict(request, action="seedvr2Cancel"))[0], 200)
        cancelled = self.terminal(server, job["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertFalse(cancelled.get("history"))
        self.assertEqual(list(self.store.native_output_folder(request["projectId"]).iterdir()), [])
        self.assertFalse(self.leases.has_owner(DEVICE))
        self.probe_comfy.assert_not_called()
        self.legacy.assert_not_called()

    @unittest.skipUnless(os.environ.get("SEEDVR2_COMPARE_DIST") and os.environ.get("SEEDVR2_COMPARE_EVIDENCE"),
                         "requires a built UI and local Chromium")
    def test_result_comparison_from_original_button_through_cold_reopen(self):
        evidence = Path(os.environ["SEEDVR2_COMPARE_EVIDENCE"]).resolve()
        dist = Path(os.environ["SEEDVR2_COMPARE_DIST"]).resolve()
        evidence.mkdir(parents=True, exist_ok=True)
        request = self.project()
        pid = request["projectId"]
        # A transparent, asymmetric little potion prop. The CPU fixture only changes an inset.
        with io.BytesIO() as stream:
            prop = Image.new("RGBA", (80, 112))
            draw = ImageDraw.Draw(prop)
            draw.rounded_rectangle((28, 8, 50, 30), radius=5, fill=(181, 120, 67, 255))
            draw.ellipse((11, 25, 68, 101), fill=(27, 80, 107, 255), outline=(111, 206, 216, 255), width=2)
            draw.ellipse((18, 35, 62, 95), fill=(35, 121, 163, 255))
            draw.polygon(((28, 54), (41, 30), (56, 60), (44, 82)), fill=(106, 167, 179, 255))
            draw.line(((21, 51), (23, 43), (28, 37)), fill=(187, 255, 247, 135), width=3)
            draw.ellipse((44, 66, 49, 71), fill=(229, 238, 166, 220))
            prop.save(stream, format="PNG")
            stream.seek(0)
            source = self.store.put_asset(pid, "transparent-prop.png", stream, "image/png")["asset"]["path"]
        doc = self.store.get(pid)
        a, hd = doc["canvas"]["nodes"]
        a["data"].update(assetPath=source, title="透明小道具")
        hd.update(position={"x": 495, "y": 55})
        hd["data"].pop("nativeSeedvr2Run", None)
        hd["data"].update(title="SeedVR2 3B 图片二采", randomSeed=False)
        self.store.save(pid, doc, doc["revision"])
        original = self.store.asset_file(pid, source)
        original_sha = file_sha256(original)
        server = self.configure()
        server.queue_manager.start()
        health = self.health(server)
        thumbs = ThumbnailCache(self.root / "thumbs", self.store, "disabled", comfy_enabled=False)

        def call(name, args):
            nonlocal server, thumbs
            if name == "read":
                return self.store.get(pid)
            if name == "save":
                return self.store.save(pid, args[0], args[1])
            if name == "asset":
                file = self.store.asset_file(pid, args[0])
                return base64.b64encode(file.read_bytes()).decode("ascii")
            if name == "thumbnail":
                file = thumbs.get({"project": pid, "asset": args[0]})
                return base64.b64encode(file.read_bytes()).decode("ascii")
            if name == "snapshot":
                return server.queue_manager.snapshot()
            if name == "post":
                status, data = self.post(server, args[0])
                return {"status": status, "data": data}
            if name == "cold":
                server.queue_manager.stop()
                self.store.close()
                self.store = ProjectStore(self.projects)
                self.addCleanup(self.store.close)
                self.store.open(pid)
                server = self.configure()
                thumbs = ThumbnailCache(self.root / "thumbs", self.store, "disabled", comfy_enabled=False)
                return True
            self.fail(f"unexpected test browser call {name}")

        entry = Path(__file__).resolve().parent / "tests" / "seedvr2_compare_browser.mjs"
        with subprocess.Popen([shutil.which("node"), str(entry)], cwd=entry.parents[1],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8") as browser:
            def send(value):
                browser.stdin.write(json.dumps(value) + "\n")
                browser.stdin.flush()

            watchdog = threading.Timer(78, browser.kill)
            watchdog.start()
            result = None
            try:
                send({"project": self.store.get(pid), "health": health, "evidence": str(evidence), "dist": str(dist)})
                for line in browser.stdout:
                    request = json.loads(line)
                    if request["name"] == "result":
                        result = request["args"][0]
                        break
                    send(call(request["name"], request["args"]))
            finally:
                watchdog.cancel()
                browser.stdin.close()
                if result is None and browser.poll() is None:
                    browser.terminate()
                browser.wait(timeout=12)
            self.assertEqual(browser.returncode, 0, browser.stderr.read())
            self.assertIsNotNone(result)
        jobs = server.queue_manager.snapshot()["jobs"]
        self.assertCountEqual([job["status"] for job in jobs], ["done", "done", "error", "cancelled"])
        self.assertEqual(file_sha256(original), original_sha)
        self.assertEqual(result["receipt"]["sourceSha256"], original_sha)
        saved = self.store.get(pid)
        card = next(node for node in saved["canvas"]["nodes"] if node["id"] == result["resultId"])
        output = self.store.asset_file(pid, card["data"]["assetPath"])
        self.assertEqual(file_sha256(output), result["receipt"]["outputSha256"])
        self.assertIn(source, self.store._asset_references({"canvas": {"nodes": [card]}}))
        repeated_card = next(node for node in saved["canvas"]["nodes"] if node["id"] == result["repeatedId"])
        repeated = self.store.asset_file(pid, repeated_card["data"]["assetPath"])
        self.assertEqual(file_sha256(repeated), result["repeatedReceipt"]["outputSha256"])
        self.assertEqual(result["repeatedReceipt"]["sourceSha256"], original_sha)
        self.assertNotEqual(output, repeated)
        self.assertIn(source, self.store._asset_references({"canvas": {"nodes": [repeated_card]}}))
        self.assertEqual(len(list(output.parent.glob("*.png"))), 2)
        with Image.open(original) as before, Image.open(output) as after:
            self.assertEqual((before.mode, after.mode), ("RGBA", "RGBA"))
            self.assertEqual(before.getpixel((0, 0)), after.getpixel((0, 0)))
            self.assertNotEqual(before.getpixel((40, 39)), after.getpixel((56, 56)))
            result.update(sourceSize=before.size, outputSize=after.size,
                          sourceDetail=before.getpixel((40, 39)), outputDetail=after.getpixel((56, 56)))
        self.probe_comfy.assert_not_called()
        self.legacy.assert_not_called()
        self.assertFalse(self.leases.has_owner(DEVICE))
        result.update(sourceShaBefore=original_sha, sourceShaAfter=file_sha256(original),
                      outputSha=file_sha256(output), newJobsAfterCold=len(jobs) - result["submitted"],
                      synthetic=True, cuda=False)
        (evidence / "browser-receipt.json").write_text(json.dumps(result, indent=2), "utf-8")


if __name__ == "__main__":
    unittest.main()
