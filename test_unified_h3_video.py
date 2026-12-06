"""Real H3 submission, queue, process, media publication and recovery with CPU inference fixtures."""
import base64
import copy
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import hashlib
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
from unittest.mock import Mock, patch

import psutil
import native_h3_video as h3
from native_h3_video_worker import generate_video
from gpu_lease import GpuLeases
from project_api import ProjectAPI
from project_store import ProjectStore
from test_unified_native_runtime import DEVICE, host
from unified_native_queue import EXECUTORS

ROOT = Path(__file__).resolve().parent


def until(read, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = read()
        if value:
            return value
        time.sleep(.015)
    raise AssertionError("timed out waiting for " + str(read))


class Peer:
    requires_gpu = True

    def __init__(self, entries, process):
        self.entries, self.process = entries, process

    def preflight(self, job):
        pass

    def run(self, job, grant, cancel, report):
        alive = self.process[0].is_running()
        self.entries.append(dict(kind=job["backend"], at=time.monotonic(), priorAlive=alive))
        if alive or grant.owner["jobId"] != job["id"]:
            raise AssertionError("dispatched before previous H3 process exited or with incorrect lease")
        time.sleep(.12)
        return {"fixture": {"files": [{"filename": "peer.bin", "assetPath": "outputs/peer.bin"}]}}


class VideoFixture(unittest.TestCase):
    def setUp(self):
        evidence = os.environ.get("REFMUSE_H3_TEST_EVIDENCE")
        if evidence:
            Path(evidence).mkdir(parents=True, exist_ok=True)
            self.root = Path(tempfile.mkdtemp(prefix="contract-", dir=evidence))
        else:
            temp = tempfile.TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            self.root = Path(temp.name)
        engine, models = self.root / "engine", self.root / "models"
        for name in ("generator/video_minimax_h3", "model_loader/minimax_h3"):
            path = engine / "src/pipelines/pipes" / name / "main.py"
            path.parent.mkdir(parents=True)
            path.touch()
        sizes = {}
        for group, name in h3.WEIGHTS.values():
            path = models / group / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"X")
            sizes[f"{group}/{name}"] = 1
        self.enterContext(patch.dict(h3.WEIGHT_BYTES, sizes))
        self.enterContext(patch.dict(os.environ, {"REFMUSE_H3_VIDEO_ENGINE": str(engine),
            "REFMUSE_H3_VIDEO_MODELS": str(models), "REFMUSE_H3_VIDEO_PYTHON": sys.executable,
            "H3_WORKBENCH_DATA_DIR": str(self.root), "H3_WORKBENCH_RUNTIME_DIR": str(self.root / "runtime"),
            "H3_PROJECTS_ROOT": str(self.root / "projects"), "H3_WORKBENCH_MODE": "unified-native"}))
        self.http = self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("network fallback")))
        self.legacy = self.enterContext(patch("gpu_lease._reconcile_comfy", side_effect=AssertionError("Comfy probe")))
        self.store = ProjectStore(self.root / "projects")
        self.addCleanup(self.store.close)
        source = {"id": "g", "type": "generator", "position": {"x": 0, "y": 0}, "data": {
            "mode": "text", "prompt": "synthetic source", "seed": 0, "randomSeed": False, "ratio": "16:9",
            "resolution": "480P", "duration": 5, "turbo": True}}
        project = self.store.create("H3 CPU contract", {"nodes": [source], "edges": [], "viewport": {"x": 0, "y": 0, "zoom": 1}})
        self.id = project["id"]
        self.store.open(self.id)
        self.server = SimpleNamespace(unified_native=True, server_port=13699, token="fixture",
            project_store=self.store, settings=SimpleNamespace(data={"queue": {"concurrency": 2}}),
            project_api=ProjectAPI(self.store), started_at="fixture")
        self.peer_entries, self.process, self.posts = [], [], []
        self.configure()
        self.health = self.route("GET", "/api/health")[1]
        self.assertFalse(self.health["comfy"]["enabled"])
        self.assertEqual(self.health["executors"][h3.VideoAdapter.backend_id]["recipe"], h3.RECIPE_ID)

    def configure(self):
        peer = Peer(self.peer_entries, self.process)
        host.configure_generation(self.server, False, drivers={EXECUTORS[0]: peer, EXECUTORS[2]: peer},
            leases=GpuLeases(self.root / "leases", probe_legacy_comfy=False), device=lambda: DEVICE,
            path=self.root / "queue.json")
        self.q = self.server.queue_manager
        self.addCleanup(self.q.stop)
        self.driver = self.q.drivers[h3.VideoAdapter.backend_id]
        self.driver.worker = ROOT / "tests/h3_video_cpu_worker.py"

    def route(self, method, path, body=None, headers=None):
        handler = object.__new__(host.WorkbenchHandler)
        raw = body if isinstance(body, bytes) else json.dumps(body or {}).encode()
        handler.path, handler.command, handler.server = path, method, self.server
        handler.headers = {"Content-Type": "application/json", "Host": "127.0.0.1:13699",
            "X-H3-Token": "fixture", "Content-Length": str(len(raw)), **(headers or {})}
        handler.rfile, handler.wfile = io.BytesIO(raw), io.BytesIO()
        response = []
        handler.send_json = lambda code, data: response.extend([code, data])
        handler.send_response = lambda code: response.append(code)
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None
        getattr(handler, "do_" + method)()
        if len(response) == 1:
            response.append(handler.wfile.getvalue())
        return response

    def entry(self, mode, job=None, barrier=None, project_id=None):
        project_id = project_id or self.id
        doc = self.store.get(project_id)
        with subprocess.Popen([shutil.which("node"), "tests/h3_video_browser.mjs" if mode.startswith("browser") else "tests/h3_video_entry.mjs"], cwd=ROOT,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf8") as proc:
            def send(obj):
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()
            send({"mode": mode, "job": job, "health": self.health, "project": doc, "server": {"unifiedNative": True,
                "backendOnline": True, "executors": self.health["executors"]}})
            result = None
            watchdog = threading.Timer(75, proc.kill)
            watchdog.start()
            try:
                for line in proc.stdout:
                    msg = json.loads(line)
                    if msg["op"] == "result":
                        result = msg["value"]
                        break
                    if msg["op"] == "native":
                        code, data = self.route("GET", msg["args"][0])
                    elif msg["op"] == "native-post" and mode == "browser-3d-pixal-cpu-preflight":
                        path, body = msg["args"]
                        self.assertEqual(path, "/api/native3d/processing/jobs")
                        code, data = self.route("POST", path, body)
                    elif msg["op"] == "upload":
                        path, content, rev, mime = msg["args"]
                        code, data = self.route("PUT", path, base64.b64decode(content),
                                                {"Content-Type": mime, "If-Match": str(rev)})
                    elif msg["op"] == "save-document":
                        body, rev = msg["args"]
                        code, data = self.route("PUT", "/api/projects/" + project_id, body, {"If-Match": str(rev)})
                    elif msg["op"] == "media":
                        code, media = self.route("GET", msg["args"][0])
                        data = base64.b64encode(media).decode()
                    elif msg["op"] == "snapshot":
                        code, data = self.route("GET", "/api/queue")
                    elif msg["op"] == "save":
                        canvas, rev = msg["args"]
                        code, data = self.route("PUT", "/api/projects/" + project_id,
                            {**doc, "canvas": canvas}, {"If-Match": str(rev)})
                    else:
                        path, payload = msg["args"]
                        expected = "/api/queue/" + job["id"] + "/cancel" if mode == "cancel" else "/api/queue"
                        self.assertEqual((msg["op"], path), ("post", expected))
                        self.posts.append(payload)
                        if barrier:
                            barrier.wait(8)
                        code, data = self.route("POST", path, payload)
                    send({"code": code, "data": data})
            finally:
                watchdog.cancel()
                proc.stdin.close()
                if result is None and proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr.read())
            self.assertIsNotNone(result)
            return result

    def wait_job(self, jid, expected):
        def read():
            row = self.q.get(jid)
            if row["status"] in {"failed", "error", "cancelled", "done"}:
                self.assertEqual(row["status"], expected, str(row.get("error") or row["stage"]))
                return row
        return until(read, 30)

    def change_prompt(self, prompt, **extra):
        doc = self.store.get(self.id)
        next(n for n in doc["canvas"]["nodes"] if n["id"] == "g")["data"].update(prompt=prompt, status="idle", **extra)
        self.store.save(self.id, doc, doc["revision"])


class VideoBoundary(VideoFixture):
    @unittest.skipUnless(os.environ.get("H3_TEST_DIST_DIR") and os.environ.get("H3_TEST_MISSING_DEPS_PYTHON"),
                         "requires matching Vite build and the existing incomplete worker interpreter")
    def test_incomplete_worker_is_disabled_before_queue_from_ui_and_agent(self):
        incomplete = Path(os.environ["H3_TEST_MISSING_DEPS_PYTHON"]).resolve(strict=True)
        with patch.dict(os.environ, {"REFMUSE_H3_VIDEO_PYTHON": str(incomplete)}):
            host.configure_generation(self.server, False,
                leases=GpuLeases(self.root / "missing-leases", probe_legacy_comfy=False),
                device=lambda: self.fail("missing dependencies touched the GPU"),
                path=self.root / "missing-queue.json")
        rejected_queue = self.server.queue_manager
        self.addCleanup(rejected_queue.stop)
        self.health = self.route("GET", "/api/health")[1]
        capability = self.health["executors"][h3.VideoAdapter.backend_id]
        self.assertFalse(capability["registered"])
        self.assertIn("jsonschema、attrs、referencing、rpds-py、jsonschema-specifications", capability["reason"])
        verdict = self.entry("browser-h3-dependencies")
        self.assertEqual(verdict["submitted"], 0)

        graph = copy.deepcopy(h3.TEMPLATE)
        graph["7"]["inputs"]["prompt"] = "synthetic source"
        graph["9"]["inputs"]["noise_seed"] = 0
        request = {"executor": h3.VideoAdapter.backend_id, "workflow": graph, "promptDialect": "h3-video-v2",
                   "projectId": self.id, "nodeId": "g", "requestId": "b" * 32}
        code, error = self.route("POST", "/api/queue", request)
        self.assertEqual(code, 400)
        self.assertIn("jsonschema", error["message"])
        self.assertEqual(rejected_queue.jobs, [])

        # A configured interpreter can change after startup. The actual enqueue
        # admission must check its isolated mode too, even with registered health.
        self.driver.python = incomplete
        self.q.device = lambda: self.fail("enqueue probed the GPU before checking dependencies")
        with self.assertRaisesRegex(ValueError, "jsonschema"):
            self.q.enqueue(request)
        self.assertEqual(self.q.jobs, [])
        self.http.assert_not_called()
        self.legacy.assert_not_called()
        (self.root / "dependency-admission.json").write_text(json.dumps({
            **verdict, "directQueueRejected": True, "registrationDriftRejected": True,
            "gpuProbeBeforeRejection": False, "queueJobs": 0,
        }, indent=2), encoding="utf-8")

    @unittest.skipUnless(os.environ.get("H3_TEST_DIST_DIR"), "set H3_TEST_DIST_DIR to the matching Vite build")
    def test_mounted_button_registered_tool_and_reloaded_result(self):
        self.q.start()
        trace = self.entry("browser")
        self.assertEqual(trace["submitted"], 1)
        self.assertIn("done", trace["stages"])
        (self.root / "browser.json").write_text(json.dumps(trace, indent=2), encoding="utf8")

    def test_worker_rejects_comfy_package_before_model_load(self):
        (self.driver.engine / "comfy.py").write_text("raise AssertionError('must never import')", encoding="utf8")
        self.q.start()
        node = self.entry("button")
        failed = self.wait_job(node["queueJobId"], "error")
        self.assertIn("不含 ComfyUI", failed["error"]["message"])
        self.assertFalse((self.driver.scratch / failed["executionId"] / "entered.json").exists())
        self.assertFalse(list(self.store.video_output_folder(self.id).glob("*.mp4")))

    def test_unresponsive_worker_and_its_helper_exit_before_next_dispatch(self):
        self.change_prompt("ignore cancel")
        self.q.start()
        jid = self.entry("button")["queueJobId"]
        run = until(lambda: self.q.get(jid).get("executionId"))
        folder = self.driver.scratch / run
        until(lambda: (folder / "helper.json").is_file())
        worker = psutil.Process(json.loads((folder / "entered.json").read_bytes())["pid"])
        helper = psutil.Process(json.loads((folder / "helper.json").read_bytes())["pid"])
        self.process.append(worker)
        peer = self.route("POST", "/api/queue", {"executor": EXECUTORS[2], "projectId": self.id,
            "nodeId": "fixture-mesh", "workflow": {"test": True}})[1]["id"]
        until(lambda: self.q.get(peer).get("waitingForGpu"))
        self.route("POST", "/api/queue/" + jid + "/cancel")
        until(lambda: (folder / "cancel.requested").is_file())
        self.assertTrue(worker.is_running() and helper.is_running())
        self.assertEqual(self.peer_entries, [])
        self.wait_job(jid, "cancelled")
        self.wait_job(peer, "done")
        self.assertFalse(worker.is_running() or helper.is_running())
        self.assertFalse(self.peer_entries[0]["priorAlive"])

    def test_publish_after_project_reopens_without_resampling(self):
        self.change_prompt("pause before encoding")
        self.q.start()
        sent = self.entry("button")
        jid = sent["queueJobId"]
        run = until(lambda: self.q.get(jid).get("executionId"))
        folder = self.driver.scratch / run
        until(lambda: (folder / "entered.json").is_file())
        process = psutil.Process(json.loads((folder / "entered.json").read_bytes())["pid"])
        self.store.release(self.id)
        self.store.open(self.id, read_only=True)
        (folder / "encode").touch()
        until(lambda: "恢复可写" in self.q.get(jid)["stage"])
        self.assertFalse(process.is_running())
        self.assertTrue((folder / "result.mp4").is_file())
        self.assertEqual(list(self.store.video_output_folder(self.id).glob("*.mp4")), [])
        self.process.append(process)
        peer = self.route("POST", "/api/queue", {"executor": EXECUTORS[0], "projectId": self.id,
            "nodeId": "fixture-image", "workflow": {"test": True}})[1]["id"]
        self.wait_job(peer, "done")
        self.assertFalse(self.peer_entries[0]["priorAlive"])
        self.store.open(self.id)
        job = self.wait_job(jid, "done")
        self.assertEqual((job["attempts"], job["executionId"]), (1, run))
        self.entry("finish", job)
        self.assertEqual(self.entry("cold")["videoReceipt"]["owner"]["run"], run)

    def test_locked_recipe_missing_weight_and_stale_saved_node_reject_before_dispatch(self):
        self.q.pause()
        self.entry("button")
        payload = self.posts[-1]
        self.assertEqual(len(self.q.jobs), 1)
        self.assertEqual(self.route("POST", "/api/queue", payload)[1]["id"], self.q.jobs[0]["id"])
        request = "c" * 32
        self.change_prompt("synthetic source", nativeVideoRequestId=request)
        candidate = {**payload, "requestId": request}
        graph = copy.deepcopy(candidate["workflow"])
        graph["11"]["inputs"]["steps"] = 4
        for update in ({"workflow": graph}, {"promptDialect": "other"}, {"nodeId": "missing"}):
            self.assertEqual(self.route("POST", "/api/queue", {**candidate, **update})[0], 400)
        self.store.release(self.id)
        self.store.open(self.id, read_only=True)
        code, info = self.route("POST", "/api/queue", candidate)
        self.assertEqual(code, 400)
        self.assertIn("只读", info["message"])
        self.store.open(self.id)
        lora = h3.video_weight_paths(self.driver.models)["lora"]
        lora.unlink()
        code, info = self.route("POST", "/api/queue", candidate)
        self.assertEqual(code, 400)
        self.assertIn(lora.name, info["message"])
        self.assertEqual(len(self.q.jobs), 1)
        self.assertFalse(self.driver.scratch.exists())
        self.http.assert_not_called()
        self.legacy.assert_not_called()

    def test_submission_publication_and_cancel_at_real_dispatch(self):
        self.q.start()
        first = self.entry("agent")
        self.assertIn("queueJobId", first, first)
        job = self.wait_job(first["queueJobId"], "done")
        self.entry("finish", job)
        card = self.entry("cold")
        original = self.store.asset_file(self.id, card["assetPath"])
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        receipt = card["videoReceipt"]
        self.assertEqual(receipt["sha256"], digest)
        self.assertEqual(receipt["owner"]["run"], job["executionId"])
        self.assertEqual((receipt["recipe"]["seed"], receipt["recipe"]["steps"]), (0, 8))
        self.assertTrue(receipt["media"]["hasAudio"])
        self.assertEqual(self.route("GET", card["url"], headers={"Range": "bytes=0-15"}), [206, original.read_bytes()[:16]])
        self.change_prompt("hold until cancel")
        self.q.pause()
        barrier = threading.Barrier(3)
        def peer(kind):
            barrier.wait(8)
            response = self.route("POST", "/api/queue", {"executor": kind, "projectId": self.id,
                "nodeId": "fixture-" + kind, "workflow": {"fixture": True}, "priority": -1})
            self.assertEqual(response[0], 201, response)
            return response[1]["id"]
        with ThreadPoolExecutor(max_workers=3) as pool:
            button_mode = "browser-submit" if os.environ.get("H3_TEST_DIST_DIR") else "button"
            f = pool.submit(self.entry, button_mode, None, barrier)
            peers = [pool.submit(peer, k) for k in (EXECUTORS[0], EXECUTORS[2])]
            button = f.result()
            self.assertIn("queueJobId", button, button)
            held = button["queueJobId"]
            others = [p.result() for p in peers]
        self.assertTrue(all(self.q.get(j)["status"] == "queued" for j in [held, *others]))
        self.q.pause(False)
        run = until(lambda: self.q.get(held).get("executionId"))
        folder = self.driver.scratch / run
        until(lambda: (folder / "entered.json").is_file())
        self.process.append(psutil.Process(json.loads((folder / "entered.json").read_bytes())["pid"]))
        for peer_id in others:
            until(lambda: self.q.get(peer_id).get("waitingForGpu"))
            self.assertEqual(self.q.get(peer_id)["gpuHolder"]["run"], run)
        reply = self.entry("cancel", self.q.get(held))
        self.assertEqual(reply["status"], "running")
        self.assertEqual(self.q.get(held)["cancelRequested"], True)
        until(lambda: (folder / "observed-cancel").exists())
        time.sleep(.25)
        self.assertTrue(self.process[0].is_running())
        self.assertEqual(self.peer_entries, [])
        self.assertTrue(all(self.q.get(p)["status"] == "queued" for p in others))
        self.assertEqual(self.q.get(held)["status"], "running")
        allowed = time.monotonic()
        (folder / "allow-exit").touch()
        self.wait_job(held, "cancelled")
        for peer_id in others:
            self.wait_job(peer_id, "done")
        self.assertEqual(len(self.peer_entries), 2)
        self.assertTrue(all(not p["priorAlive"] and p["at"] >= allowed for p in self.peer_entries))
        self.change_prompt("intentional failure")
        failed = self.entry("button")
        failure = self.wait_job(failed["queueJobId"], "error")
        self.assertIn("controlled failure", str(failure))
        count = len(self.posts)
        self.change_prompt("unsupported", turbo=False)
        self.assertEqual(self.entry("button")["status"], "error")
        self.assertEqual(len(self.posts), count)
        self.assertEqual(list(original.parent.glob("*.mp4")), [original])
        self.q.stop()
        self.store.close()
        self.store = ProjectStore(self.root / "projects")
        self.addCleanup(self.store.close)
        self.server.project_store, self.server.project_api = self.store, ProjectAPI(self.store)
        self.store.open(self.id)
        self.configure()
        self.assertEqual(self.q.get(job["id"])["executionId"], job["executionId"])
        self.assertEqual(self.entry("cold")["videoReceipt"], receipt)
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), digest)
        self.http.assert_not_called()
        self.legacy.assert_not_called()
        (self.root / "boundary.json").write_text(json.dumps({"fixture": "CPU FFmpeg, simulated GPU device",
            "recipe": receipt["recipe"], "media": receipt["media"], "sha256": digest, "executionId": job["executionId"],
            "queueConcurrency": 2, "simultaneousH3Entry": button_mode, "cancelAcknowledgedAlive": True, "peerDispatch": self.peer_entries,
            "cancelExitAllowedAt": allowed, "oldOutputPreserved": True, "coldReopen": True}, indent=2), encoding="utf8")


class FrozenRecipe(unittest.TestCase):
    def setUp(self):
        self.graph = copy.deepcopy(h3.TEMPLATE)
        self.graph["7"]["inputs"]["prompt"] = "red cube"
        self.graph["9"]["inputs"]["noise_seed"] = 20261202

    def test_original_text_only_contract(self):
        settings = h3.recipe(self.graph, "h3-video-v2")
        self.assertEqual((settings["width"], settings["height"], settings["frames"], settings["fps"]), (832,480,124,24))
        for node, key, value in (("7","first_frame",["17",0]), ("11","scheduler","simple"), ("9","noise_seed",True),
                                 ("2","strength_model",0.7), ("7","width",1280), ("7","length",120)):
            changed = copy.deepcopy(self.graph)
            changed[node]["inputs"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                h3.recipe(changed, "h3-video-v2")

    def test_prompt_version_applies_only_to_one_resident_encode_even_on_error(self):
        from native_h3_video_prompt import COMPAT
        from native_h3_video_worker import encode_video_prompt
        base = Mock(return_value=[1])
        encoder = SimpleNamespace(tokenizer=base)
        clip = Mock(encoder=encoder)
        observed = []
        def encode(prompt, *args, **kwargs):
            observed.append(encoder.tokenizer(prompt))
            raise RuntimeError("inference failure")
        clip.encode_prompt.side_effect = encode
        for settings in ({}, {"promptDialect": COMPAT}):
            with self.assertRaisesRegex(RuntimeError, "inference failure"):
                encode_video_prompt(clip, {"prompt": "<d>", **settings})
            self.assertIs(encoder.tokenizer, base)
        self.assertEqual(observed, [[1], [151669]])

    def test_v2_keeps_the_seven_published_ids_and_only_unescapes_parentheses(self):
        from native_h3_video_prompt import COMPAT, video_tokenizer
        class Plain:
            def __call__(self, text):
                return list(map(ord, text))

            def convert_tokens_to_ids(self, token):
                return 151643 if token == "<|endoftext|>" else 42

        plain = Plain()
        v2 = video_tokenizer(plain, COMPAT)
        tags = "<d></d><|cutoff|><|lyrics_start|><|lyrics_end|><|caption_start|><|caption_end|>"
        self.assertEqual(v2(tags), list(range(151669, 151676)))
        self.assertEqual(v2(r"\(a:1.3\)\z<d>"), plain(r"(a:1.3)\z") + [151669])
        self.assertEqual(v2(""), [151643])
        self.assertIs(video_tokenizer(plain, None), plain)

    def test_memory_reserve_does_not_arm_a_periodic_stack_dump(self):
        gib = 1024**3
        cuda = Mock()
        cuda.mem_get_info.return_value = (30 * gib, 32 * gib)
        cuda.get_device_properties.return_value.total_memory = 32 * gib
        model = Mock()
        model.generation_lease.return_value = nullcontext()
        bundle = {"model":Mock(), "text_encoder":Mock()}
        loader = Mock()
        loader.return_value.process.return_value.output = bundle

        class Generator:
            def __init__(self, config):
                self.config = config

            def process(self, inputs, report):
                report(SimpleNamespace(current_step_num=1, total_steps=self.config["steps"]))
                return SimpleNamespace(output={"video":["fixture.mp4"]})

        modules = {
            "torch":SimpleNamespace(cuda=cuda),
            "src.pipelines.contracts":SimpleNamespace(PipeInput=SimpleNamespace),
            "src.pipelines.pipes.model_loader.minimax_h3.main":SimpleNamespace(ModelLoaderMinimaxH3Pipe=loader),
            "src.pipelines.pipes.generator.video_minimax_h3.main":SimpleNamespace(GeneratorMinimaxH3Pipe=Generator),
            "src.platform.runtime.model_lifecycle.lifecycle":SimpleNamespace(ModelLifecycle=lambda: model),
        }
        progress = Mock()
        with patch.dict("sys.modules", modules), patch.dict("os.environ", {
            "REFMUSE_H3_VIDEO_HEADROOM_MIB":"5120", "POTIONUI_VRAM_CAP_GB":"",
        }), patch("native_h3_video_worker.faulthandler.dump_traceback_later") as dump, \
                patch("native_h3_video_worker.logging.getLogger"), patch("builtins.print"):
            self.assertEqual(generate_video({"device":"cuda"}, h3.recipe(self.graph, "h3-video-v2"), "fixture", progress), "fixture.mp4")
            cuda.set_per_process_memory_fraction.assert_called_once_with(25 / 32, 0)
            dump.assert_not_called()
            progress.assert_any_call("音视频联合采样 · 1/8 步", 41)
