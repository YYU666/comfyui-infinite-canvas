"""CPU-only contract checks. Devices and generation are fixtures, leases use real files."""
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import gpu_lease
# The launcher selects its data root at import. Never read a real user runtime in this fixture.
with tempfile.TemporaryDirectory() as _temp, patch.dict(os.environ, {
    "H3_WORKBENCH_RUNTIME_DIR": _temp, "H3_WORKBENCH_DATA_DIR": _temp, "H3_PROJECTS_ROOT": _temp,
}):
    import video_workbench_launcher as host
import workbench_lifecycle as lifecycle
from gpu_lease import GpuLeases
from native_seedvr2_image import BACKEND as SEEDVR2
from unified_native_queue import EXECUTORS, UnifiedNativeQueue
from workbench_queue import compact_outputs

DEVICE = "gpu-00000000-0000-0000-0000-000000000001"
PROJECT = "prj_fixture"


class Driver:
    def __init__(self, gpu=True):
        self.requires_gpu = gpu
        self.gate = threading.Event()
        self.gate.set()
        self.calls = []
        self.bad = False

    def preflight(self, job):
        if self.bad:
            raise ValueError("fixture missing weight")

    def run(self, job, grant, cancel, report):
        self.calls.append((job, grant))
        report("合约执行", 33)
        while not self.gate.wait(.01):
            if cancel.is_set():
                return None
        if job["workflow"].get("fail"):
            raise RuntimeError("fixture failed")
        name = job["id"] + ".bin"
        return {"result": {"files": [{"filename": name, "assetPath": "outputs/" + name}]}}


def payload(kind, **kwargs):
    return {"projectId": PROJECT, "nodeId": "node_" + kind, "executor": kind,
            "workflow": {"seed": 0}, **kwargs}


FIXTURE_EXECUTORS = ("native-h3-image", "native-h3-video", "native3d")


class Runtime(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.leases = GpuLeases(self.root / "leases", probe_legacy_comfy=False)
        self.drivers = {kind: Driver() for kind in FIXTURE_EXECUTORS}
        self.q = UnifiedNativeQueue(self.root / "q.json", drivers=self.drivers,
                                    leases=self.leases, device=lambda: DEVICE, poll_interval=.01)
        self.addCleanup(self.q.stop)
        self.http = self.enter_mock(patch("urllib.request.urlopen", side_effect=AssertionError("unexpected HTTP")))
        self.probe = self.enter_mock(patch("gpu_lease._reconcile_comfy", side_effect=AssertionError("legacy probe")))

    def enter_mock(self, ctx):
        result = ctx.start()
        self.addCleanup(ctx.stop)
        return result

    def tearDown(self):
        self.http.assert_not_called()
        self.probe.assert_not_called()

    def wait(self, job, **expected):
        end = time.monotonic() + 4
        while time.monotonic() < end:
            row = self.q.get(job["id"])
            if all(row.get(k) == v for k, v in expected.items()):
                return row
            time.sleep(.01)
        self.fail(f"Expected {expected}, got {row}")

    def test_common_queue_three_drivers_single_slot_and_terminal_events(self):
        image, video, mesh = FIXTURE_EXECUTORS
        self.drivers[image].gate.clear()
        jobs = [self.q.enqueue(payload(kind)) for kind in FIXTURE_EXECUTORS]
        self.q.start()
        self.wait(jobs[0], status="running", progress=33)
        waiter = self.wait(jobs[1], waitingForGpu=True)
        holder = self.leases.live_holder(DEVICE)["owner"]
        self.assertEqual(waiter["gpuHolder"], holder)
        self.assertEqual(holder["jobId"], jobs[0]["id"])
        self.drivers[image].gate.set()
        for kind, job in zip(FIXTURE_EXECUTORS, jobs):
            row = self.wait(job, status="done")
            self.assertEqual(row["backend"], kind)
            self.assertEqual(row["leaseOwner"]["run"], row["executionId"])
            self.assertEqual(row["attempts"], 1)
        self.assertFalse(self.leases.has_owner(DEVICE))
        events = self.q.wait_completions(timeout=0)["events"]
        self.assertEqual([e["backend"] for e in events], list(FIXTURE_EXECUTORS))
        self.assertTrue(all(e["outputs"][0]["assetPath"].startswith("outputs/") for e in events))
        self.assertNotIn("comfy/view", json.dumps(events))
        self.assertEqual(len({e["executionId"] for e in events}), 3)

    def test_cpu_driver_bypasses_occupied_device_with_two_slots(self):
        self.q.set_concurrency(2)
        image, video, mesh = FIXTURE_EXECUTORS
        self.drivers[mesh].requires_gpu = False
        outside, _ = GpuLeases(self.leases.root, probe_legacy_comfy=False).claim(DEVICE, {"kind": "external"})
        self.addCleanup(outside.release)
        waiter = self.q.enqueue(payload(video))
        cpu = self.q.enqueue(payload(mesh))
        self.q.start()
        self.assertEqual(self.wait(waiter, waitingForGpu=True)["gpuHolder"], {"kind": "external"})
        self.wait(cpu, status="done")
        self.assertIsNone(self.drivers[mesh].calls[0][1])
        self.assertTrue(outside.release())
        self.wait(waiter, status="done")

    def test_slow_dispatch_preflight_can_cancel_and_retry_without_stale_execution(self):
        kind = EXECUTORS[1]
        job = self.q.enqueue(payload(kind))
        entered, release = threading.Event(), threading.Event()
        def preflight(snapshot):
            if not entered.is_set():
                entered.set()
                release.wait(4)
        self.drivers[kind].preflight = preflight
        self.q.start()
        self.assertTrue(entered.wait(2))
        try:
            self.assertFalse(self.q.begin_shutdown())
            self.assertEqual(self.q.cancel(job["id"])["status"], "cancelled")
            self.assertEqual(self.q.retry(job["id"])["status"], "queued")
            self.assertFalse(self.drivers[kind].calls)
        finally:
            release.set()
        row = self.wait(job, status="done")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(self.drivers[kind].calls[0][0]["queueVersion"], 1)
        self.assertEqual(len(self.drivers[kind].calls), 1)

    def test_overlapping_enqueue_preflights_deduplicate_on_commit(self):
        kind = EXECUTORS[1]
        barrier = threading.Barrier(2)
        self.drivers[kind].preflight = lambda job: barrier.wait(2)
        results, errors = [], []
        def submit():
            try:
                results.append(self.q.enqueue(payload(kind, clientId="agent:simultaneous")))
            except Exception as exc:
                errors.append(str(exc))
        workers = [threading.Thread(target=submit) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(3)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["id"], results[1]["id"])
        self.assertEqual(len(self.q.jobs), 1)

    def test_shutdown_declines_active_and_closes_idle_queue_to_new_work(self):
        h = object.__new__(host.WorkbenchHandler)
        h.server = SimpleNamespace(unified_native=True, queue_manager=self.q, shutdown=Mock())
        h.guard_request = lambda **kw: True
        h.send_json = Mock()
        h.path = "/api/shutdown"
        job = self.q.enqueue(payload(EXECUTORS[0]))
        h.do_POST()
        self.assertEqual(h.send_json.call_args.args[1]["code"], "NATIVE_QUEUE_BUSY")
        h.server.shutdown.assert_not_called()
        self.q.cancel(job["id"])
        self.assertTrue(self.q.begin_shutdown())
        with self.assertRaisesRegex(ValueError, "关闭"):
            self.q.enqueue(payload(EXECUTORS[1]))
        with self.assertRaises(ValueError):
            self.q.retry(job["id"])

    def test_uppercase_uuid_from_older_runtime_names_the_same_allocation(self):
        grant, _ = self.leases.claim(DEVICE.upper(), {"kind": "old"})
        with self.leases._row(DEVICE) as (state, row):
            lifecycle.atomic_write_json(state, {**row, "device": DEVICE.upper()})
        self.assertEqual(self.leases.live_holder(DEVICE)["owner"], grant.owner)
        other, holder = self.leases.claim(DEVICE, {"kind": "new"})
        self.assertIsNone(other)
        self.assertEqual(holder, grant.owner)
        self.assertTrue(grant.release())

    def test_read_only_extensions_and_project_thumbnails_do_not_query_legacy(self):
        api = host.ExtensionAPI(host.ExtensionStore(self.root / "extensions"), comfy_root=self.root)
        h = Mock()
        with patch.object(api, "object_info", side_effect=AssertionError("legacy lookup")):
            self.assertTrue(api.handle_get(h, "/api/extensions"))
            self.assertEqual(h.send_json.call_args.args[0], 200)
        cache = host.ThumbnailCache(self.root / "thumb", Mock(), "unused")
        with patch.object(cache, "_comfy", side_effect=AssertionError("legacy lookup")), \
             patch.object(cache, "_project", return_value="project-thumb"):
            self.assertEqual(cache.get({"project": PROJECT, "asset": "assets/ref.png"}), "project-thumb")

    def test_same_3d_slot_decides_device_per_operation(self):
        mesh = EXECUTORS[2]
        self.q.set_concurrency(2)
        self.drivers[mesh].requires_gpu = lambda job: job["workflow"]["op"] == "gpu"
        external, _ = self.leases.claim(DEVICE, {"kind": "image"})
        self.addCleanup(external.release)
        gpu = self.q.enqueue(payload(mesh, workflow={"op": "gpu"}))
        lod = self.q.enqueue(payload(mesh, workflow={"op": "cpu-lod"}))
        self.q.start()
        self.wait(gpu, waitingForGpu=True)
        self.wait(lod, status="done")
        self.assertIsNone(self.drivers[mesh].calls[0][1])
        self.assertTrue(external.release())
        self.wait(gpu, status="done")
        self.assertEqual(self.drivers[mesh].calls[1][1].owner["kind"], mesh)

    def test_failure_cancel_retry_and_next_submission(self):
        image, video, mesh = FIXTURE_EXECUTORS
        self.drivers[video].gate.clear()
        failed = self.q.enqueue(payload(image, workflow={"fail": True}))
        active = self.q.enqueue(payload(video))
        queued = self.q.enqueue(payload(mesh))
        self.q.start()
        self.assertIn("fixture failed", self.wait(failed, status="error")["error"]["message"])
        self.wait(active, progress=33)
        self.assertEqual(self.q.cancel(queued["id"])["status"], "cancelled")
        self.q.cancel(active["id"])
        self.wait(active, status="cancelled")
        self.q.retry(queued["id"])
        success = self.wait(queued, status="done")
        with self.assertRaises(ValueError):
            self.q.retry(queued["id"])
        fresh = self.q.enqueue(payload(image))
        self.wait(fresh, status="done")
        self.assertEqual(self.q.get(queued["id"])["outputs"], success["outputs"])
        self.assertFalse(self.leases.has_owner(DEVICE))

    def test_restart_keeps_ambiguous_attempt_and_original_queue_files(self):
        job = self.q.enqueue(payload(EXECUTORS[0]))
        file = json.loads(self.q.path.read_text(encoding="utf-8"))
        file["jobs"][0].update(status="running", executionId="original")
        legacy = self.root / "queue.json"
        legacy.write_bytes(b"old queue sentinel")
        self.q.path.write_text(json.dumps(file), encoding="utf-8")
        restored = UnifiedNativeQueue(self.q.path, drivers=self.drivers, leases=self.leases, device=lambda: DEVICE)
        row = restored.get(job["id"])
        self.assertEqual(row["error"]["code"], "NATIVE_INTERRUPTED")
        self.assertEqual(row["executionId"], "original")
        self.assertEqual(legacy.read_bytes(), b"old queue sentinel")
        self.assertFalse(self.drivers[EXECUTORS[0]].calls)

    def test_missing_driver_invalid_route_and_missing_device_never_enqueue(self):
        bad = UnifiedNativeQueue(self.root / "empty", leases=self.leases)
        self.assertTrue(all(not c["registered"] for c in bad.capabilities().values()))
        for kind in (*EXECUTORS, "comfy", None):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                bad.enqueue(payload(kind or "missing", executor=kind))
        with patch.object(self.q, "device", side_effect=RuntimeError("missing NVIDIA")):
            with self.assertRaisesRegex(ValueError, "GPU.*missing NVIDIA"):
                self.q.enqueue(payload(EXECUTORS[1]))
        self.drivers[EXECUTORS[1]].bad = True
        with self.assertRaisesRegex(ValueError, "missing weight"):
            self.q.enqueue(payload(EXECUTORS[1]))
        self.assertEqual(self.q.snapshot()["jobs"], [])
        self.assertEqual(bad.snapshot()["jobs"], [])

    def test_retry_submission_identifies_original_recipe_even_if_driver_missing(self):
        p = payload(EXECUTORS[1], clientId="agent:1", promptDialect="h3-video-v2")
        first = self.q.enqueue(p)
        self.q.drivers[EXECUTORS[1]] = None
        self.assertEqual(self.q.enqueue(p)["id"], first["id"])
        for change in ({"workflow": {"seed": 1}}, {"nodeId": "other"}, {"executor": EXECUTORS[0]},
                       {"promptDialect": None}, {"shotId": "other"}):
            with self.assertRaisesRegex(ValueError, "标识"):
                self.q.enqueue({**p, **change})
        self.assertEqual(len(self.q.jobs), 1)

    def test_late_driver_notification_cannot_change_a_completed_attempt(self):
        kind = EXECUTORS[1]
        original = self.drivers[kind].run
        callbacks = []
        def run(job, grant, cancel, report):
            callbacks.append(report)
            return original(job, grant, cancel, report)
        self.drivers[kind].run = run
        job = self.q.enqueue(payload(kind))
        self.q.start()
        done = self.wait(job, status="done")
        callbacks[0]("过期的上次进度", 12)
        self.assertEqual(self.q.get(job["id"]), done)

    def test_malformed_result_fails_and_queue_accepts_next_attempt(self):
        image, video, _ = FIXTURE_EXECUTORS
        self.drivers[image].run = lambda job, grant, cancel, report: {
            "node": {"files": [{"filename": "a.png", "assetPath": "outputs/a.png", "extra": object()}]}}
        first = self.q.enqueue(payload(image))
        next_job = self.q.enqueue(payload(video))
        self.q.start()
        self.assertIsNone(self.wait(first, status="error")["outputs"])
        self.wait(next_job, status="done")
        self.assertFalse(self.leases.has_owner(DEVICE))

    def test_paired_image_request_id_is_bound_across_browser_reconnect(self):
        p = payload(EXECUTORS[0], nativeQwenRequestId="0" * 32, clientId="browser-before")
        first = self.q.enqueue(p)
        self.assertEqual(first["requestId"], p["nativeQwenRequestId"])
        self.assertEqual(self.q.enqueue({**p, "clientId": "browser-after"})["id"], first["id"])
        for change in ({"nodeId": "other"}, {"requestId": "wrong"}, {"executor": EXECUTORS[1]}):
            with self.assertRaises(ValueError):
                self.q.enqueue({**p, **change})
        self.assertEqual(len(self.q.jobs), 1)

    def test_device_and_weights_rechecked_before_run(self):
        first = self.q.enqueue(payload(EXECUTORS[0]))
        second = self.q.enqueue(payload(EXECUTORS[1]))
        self.drivers[EXECUTORS[1]].bad = True
        self.drivers[EXECUTORS[0]].requires_gpu = False
        self.q.start()
        self.assertIn("设备", self.wait(first, status="error")["error"]["message"])
        self.assertIn("weight", self.wait(second, status="error")["error"]["message"])
        self.assertFalse(self.leases.has_owner(DEVICE))
        self.assertFalse(any(d.calls for d in self.drivers.values()))

    def test_cancel_live_adopted_child_never_unlocks_its_device(self):
        kind = EXECUTORS[1]
        def run(job, grant, cancel, report):
            self.leases._change(DEVICE, grant.token, phase="worker", worker=gpu_lease.process_identity())
            report("child", 23)
            cancel.wait(3)
        self.drivers[kind].run = run
        job = self.q.enqueue(payload(kind))
        self.q.start()
        self.wait(job, progress=23)
        self.q.cancel(job["id"])
        self.assertIn("子进程", self.wait(job, status="error")["error"]["message"])
        self.assertEqual(self.leases.live_holder(DEVICE)["owner"]["jobId"], job["id"])

    def test_real_cpu_child_adopts_then_parent_releases_after_exit(self):
        owner = {"kind": "native3d", "projectId": PROJECT, "nodeId": "node", "jobId": "job"}
        grant, _ = self.leases.claim(DEVICE, owner)
        env = grant.worker_environment(os.environ)
        code = ("import sys,os;sys.path.insert(0,os.getcwd());from gpu_lease import adopt_worker_lease;"
                "print(adopt_worker_lease(),flush=True);input()")
        with subprocess.Popen([sys.executable, "-B", "-c", code], env=env, cwd=Path(__file__).parent,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), DEVICE)
                self.assertFalse(grant.release())
                self.assertFalse(self.leases.reconcile_worker_release(DEVICE, owner, token=grant.token))
            finally:
                _, stderr = child.communicate(input="exit\n", timeout=5)
        self.assertEqual(child.returncode, 0, stderr)
        self.assertTrue(self.leases.reconcile_worker_release(DEVICE, owner, token=grant.token))
        other, _ = self.leases.claim(DEVICE, {"kind": "other"})
        self.assertFalse(grant.release())
        self.assertTrue(self.leases.reconcile_worker_release(DEVICE, owner, token=grant.token))
        self.assertEqual(self.leases.live_holder(DEVICE)["owner"], other.owner)
        self.assertTrue(other.release())

    def test_old_probe_parameter_is_clamped_and_foreign_token_never_released(self):
        with patch.dict(os.environ, {"H3_WORKBENCH_MODE": "unified-native"}):
            manager = GpuLeases(self.leases.root, probe_legacy_comfy=True)
            old, _ = manager.claim(DEVICE, {"kind": "legacy"})
            old.dispatch("http://127.0.0.1:8188", None)
            old.uncertain()
            grant, holder = manager.claim(DEVICE, {"kind": "native3d"}, probe_legacy_comfy=True)
            self.assertIsNone(grant)
            self.assertEqual(holder, old.owner)
            self.assertFalse(manager._clear(DEVICE, "foreign"))
            self.assertTrue(manager.has_owner(DEVICE))
            self.assertEqual(manager.status(DEVICE)["state"], "retained")
            self.assertFalse(old.retire_comfy(lambda: self.fail("foreign unload")))
            old.rejected()
            self.assertTrue(old.release())

    def test_native_output_locations_never_imply_comfy_view(self):
        files = [{"filename": "a.png", "assetPath": "assets/a.png"}, {"filename": "b", "assetPath": "../outside"},
                 {"filename": "no-location"}, {"filename": "wrong", "assetPath": "outputs/x"}]
        rows = compact_outputs({"out": {"images": files}}, native_project=PROJECT)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], "/api/projects/prj_fixture/assets/a.png")

    def test_real_queue_handler_rejects_unregistered_then_dispatches_explicit_fixture(self):
        server = SimpleNamespace(unified_native=True, settings=SimpleNamespace(data={"queue": {"concurrency": 1}}),
                                 project_store=Mock())
        kind = EXECUTORS[0]
        with patch.object(host, "ComfyQueueAdapter", side_effect=AssertionError("legacy adapter")):
            host.configure_generation(server, True, drivers={kind: self.drivers[kind]},
                                      device=lambda: DEVICE, leases=self.leases, path=self.root / "host")
        def submit(body):
            handler = Mock()
            raw = json.dumps(body).encode()
            handler.rfile = io.BytesIO(raw)
            handler.headers = {"Content-Length": str(len(raw))}
            server.queue_api.handle_post(handler, "/api/queue")
            return handler.send_json.call_args.args
        code, error = submit(payload(EXECUTORS[1]))
        self.assertEqual(code, 400)
        self.assertIn("独立 H3 视频缺少", error["message"])
        code, row = submit(payload(kind))
        self.assertEqual((code, row["backend"]), (201, kind))
        self.assertIs(server.queue_api.manager, server.queue_manager)

    def test_authenticated_queue_surface_reports_allocation_without_disclosing_authority(self):
        from queue_api import QueueAPI
        handler = Mock()
        api = QueueAPI(self.q)
        def read():
            self.assertTrue(api.handle_get(handler, "/api/queue/gpu"))
            return handler.send_json.call_args.args[1]
        self.assertEqual(read()["state"], "free")
        grant, _ = self.leases.claim(DEVICE, {"kind": "other", "jobId": "one"})
        row = read()
        self.assertEqual(row, {"device": DEVICE, "owner": grant.owner, "state": "held"})
        self.assertNotIn(grant.token, json.dumps(row))
        self.assertTrue(grant.release())
        with patch.object(self.q, "device", side_effect=RuntimeError("missing NVIDIA")):
            self.assertEqual(read()["state"], "unavailable")

    def test_protected_routes_and_health_without_any_comfy_manager(self):
        h = object.__new__(host.WorkbenchHandler)
        h.server = SimpleNamespace(unified_native=True, server_port=4444, token="fixture", started_at="fixture",
                                   queue_manager=self.q)
        h.headers = {"Host": "127.0.0.1:4444", "X-H3-Token": "fixture", "Content-Type": "application/json"}
        h.send_json = Mock()
        h.command = "GET"
        for path in ("/api/comfy/queue", "/api/local-comfy/start", "/api/doctor", "/api/native3d/capabilities",
                     "/api/thumbnails?filename=a"):
            h.path = path
            self.assertFalse(h.guard_request())
            self.assertEqual(h.send_json.call_args.args[0], 409)
        h.path = "/api/health"
        h.do_GET()
        health = h.send_json.call_args.args[1]
        self.assertFalse(health["comfy"]["enabled"])
        self.assertEqual(health["runtimeMode"], "unified-native")
        self.assertEqual(set(health["executors"]), set(EXECUTORS))
        self.assertFalse(health["executors"][SEEDVR2]["registered"])

    def test_empty_start_selects_host_interpreter_and_forbids_autostart(self):
        instance = {"runtimeMode": "unified-native", "port": 1234}
        health = {"pid": 9001, "runtimeMode": "unified-native", "comfy": {"enabled": False}}
        with patch("workbench_settings.WorkbenchSettings") as settings, \
             patch.object(lifecycle, "read_instance", side_effect=[None, instance]), \
             patch.object(lifecycle, "probe_health", return_value=health), \
             patch.object(lifecycle, "request_comfy_start") as legacy, patch("subprocess.Popen") as spawn:
            settings.return_value.data = {"comfyRoot": str(self.root / "absent")}
            spawn.return_value.pid = 9001
            result = lifecycle.ensure_workbench(.5, unified_native=True)
            self.assertTrue(result["started"])
            self.assertEqual(Path(spawn.call_args.args[0][0]), Path(sys.executable))
            env = spawn.call_args.kwargs["env"]
            self.assertEqual((env["H3_WORKBENCH_MODE"], env["H3_COMFY_AUTOSTART"]), ("unified-native", "0"))
            legacy.assert_not_called()

    def test_original_modes_keep_their_adapter_and_3d_jobs(self):
        for enabled in (True, False):
            server = SimpleNamespace(unified_native=False, settings=SimpleNamespace(data={"queue": {"concurrency": 1}}),
                                     project_store=Mock())
            with patch.object(host, "Native3DJobs") as three_d, patch.object(host, "QueueManager") as manager, \
                 patch.object(host, "ComfyQueueAdapter") as legacy, patch.object(host, "_ComfyDisabled") as disabled:
                host.configure_generation(server, enabled)
                self.assertIs(server.native3d_jobs, three_d.return_value)
                self.assertIs(manager.call_args.kwargs["adapter"], (legacy if enabled else disabled).return_value)
                (disabled if enabled else legacy).assert_not_called()

    def test_mode_reuse_or_reject_without_legacy_probe_or_second_host(self):
        instance = {"port": 1234, "runtimeMode": "unified-native"}
        health = {"pid": 123, "runtimeMode": "unified-native", "comfy": {"enabled": False}}
        with patch.object(lifecycle, "read_instance", return_value=instance), \
             patch.object(lifecycle, "probe_health", return_value=health) as probe, \
             patch.object(lifecycle, "instance_process_alive", return_value=True), \
             patch.object(lifecycle, "request_comfy_start") as start, patch("subprocess.Popen") as spawn:
            result = lifecycle.ensure_workbench(.2, unified_native=True)
            self.assertFalse(result["comfyRequired"])
            with self.assertRaises(RuntimeError):
                lifecycle.ensure_workbench(.2)
            for bad in (None, {**health, "comfy": {"enabled": True}}, {**health, "runtimeMode": "other"}):
                probe.return_value = bad
                with self.assertRaises(RuntimeError):
                    lifecycle.ensure_workbench(.2, unified_native=True)
            with self.assertRaises(ValueError):
                lifecycle.ensure_workbench(.2, unified_native=True, native3d_only=True)
            start.assert_not_called()
            spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
