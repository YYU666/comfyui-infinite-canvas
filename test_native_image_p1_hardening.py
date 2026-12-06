"""Pure-CPU tests for P0 review hardenings (1-4) and P1 switches / Exp-3 benchmark dry-run."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image
import psutil

from gpu_lease import GpuLeases
from native_h3_image import NativeImageAdapter
from native_image_daemon import (
    NativeImageDaemonClient,
    _iter_daemon_lines,
    _set_binary_mode_win32,
    open_protocol_channel,
    run_daemon_loop,
)
from native_qwen_acceleration import (
    ATTENTION_BACKEND_ENV,
    FBCACHE_THRESHOLD_ENV,
    FUSED_ELEMENTWISE_ENV,
    SAGE_ATTENTION_ENV,
    SPEED_MODE_ENV,
    configure_attention_backend,
    configure_fused_elementwise,
    observe_step_cache_stats,
    prepare_step_cache_for_generator,
    resolve_speed_mode,
)
from native_qwen_recipe import ENCODER, REALISM, STANDARD, VAE, read_recipe
from native_variant_worker import PersistentQwenState, generate_variant
from scripts.bench_qwen_p1 import (
    compare_images_with_regions,
    extract_review_crops,
    resolve_crop_boxes,
)
from test_unified_native_runtime import DEVICE
from unified_native_queue import UnifiedNativeQueue

ROOT = Path(__file__).resolve().parent


class Hardening1LeaseRelinquishFailureTests(unittest.TestCase):
    """Hardening 1: lease relinquish failure must never be swallowed; host force-kills & reconciles."""

    def _run_case(self, mode: str, *, job_ok: bool = True):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            leases = GpuLeases(root / "leases", probe_legacy_comfy=False)
            owner = {"kind": "native-h3-image", "projectId": "p1", "nodeId": "n1", "jobId": "j1", "run": "a" * 32, "attempt": 1}
            grant, holder = leases.claim(DEVICE, owner, probe_legacy_comfy=False)
            self.assertIsNotNone(grant)
            self.assertIsNone(holder)

            worker_py = root / f"relinquish_{mode}_{job_ok}.py"
            worker_py.write_text(
                "import sys\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from gpu_lease import adopt_worker_lease_payload\n"
                "from native_image_daemon import run_daemon_loop\n"
                "def execute_job(request, progress, *, state=None):\n"
                "    progress('运行中', 50)\n"
                f"    if not {job_ok!r}:\n"
                "        raise RuntimeError('simulated job boom')\n"
                "    return {'done': True}\n"
                "def bad_relinquish(lease):\n"
                f"    if {mode!r} == 'false':\n"
                "        return False\n"
                "    raise OSError('lease disk lock failed')\n"
                "run_daemon_loop(execute_job, lease_adopter=adopt_worker_lease_payload, lease_relinquisher=bad_relinquish)\n",
                encoding="utf-8",
            )

            client = NativeImageDaemonClient(root / "daemon")
            self.addCleanup(client.shutdown)
            cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(worker_py)]
            work = root / "work"
            work.mkdir()
            cancel = threading.Event()

            reconcile_calls = []
            orig_reconcile = leases.reconcile_worker_release

            def spy_reconcile(dev, own, *, token=None):
                res = orig_reconcile(dev, own, token=token)
                reconcile_calls.append((dev, own, token, res))
                return res

            with patch.object(leases, "reconcile_worker_release", side_effect=spy_reconcile):
                if job_ok:
                    ok = client.run_job(cmd, work, {"prompt": "test"}, grant, cancel, lambda s, p: None, "Qwen", dict(os.environ))
                    self.assertTrue(ok)
                else:
                    with self.assertRaisesRegex(RuntimeError, "simulated job boom"):
                        client.run_job(cmd, work, {"prompt": "test"}, grant, cancel, lambda s, p: None, "Qwen", dict(os.environ))

            # Host must have force-killed the daemon AND reconciled the lease so GPU is free!
            self.assertFalse(client.is_alive())
            self.assertEqual(len(reconcile_calls), 1)
            self.assertTrue(reconcile_calls[0][3])
            self.assertFalse(leases.has_owner(DEVICE))
            self.assertEqual(leases.status(DEVICE)["state"], "free")

    def test_relinquish_returns_false_force_kills_daemon_and_reconciles_lease(self):
        self._run_case("false", job_ok=True)
        self._run_case("false", job_ok=False)

    def test_relinquish_raises_force_kills_daemon_and_reconciles_lease(self):
        self._run_case("raise", job_ok=True)
        self._run_case("raise", job_ok=False)

    def test_daemon_loop_emits_explicit_lease_relinquish_failure_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            inp = io.StringIO(json.dumps({"op": "run", "id": "r1", "work": str(work), "request": {}, "lease": {"k": 1}}) + "\n")
            out = io.StringIO()
            run_daemon_loop(
                lambda req, prog, *, state=None: {"ok": True},
                proto_out=out,
                cmd_in=inp,
                lease_adopter=lambda lease: True,
                lease_relinquisher=lambda lease: (_ for _ in ()).throw(RuntimeError("fs full")),
            )
            frames = [
                json.loads(line[len("@@REFMUSE_IPC@@ "):])
                for line in out.getvalue().splitlines()
                if line.startswith("@@REFMUSE_IPC@@ ")
            ]
            result_frame = next(f for f in frames if f["op"] == "result")
            self.assertTrue(result_frame["ok"])
            self.assertTrue(result_frame["lease_relinquish_failed"])
            self.assertIn("fs full", result_frame["lease_relinquish_error"])


class Hardening2ShutdownDecouplingTests(unittest.TestCase):
    """Hardening 2: shutdown must decouple from wedged run_job lock and queue.stop join timeouts."""

    def test_daemon_shutdown_does_not_deadlock_when_run_job_holds_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sleeper = root / "hung_daemon.py"
            sleeper.write_text(
                "import sys, time\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from native_image_daemon import open_protocol_channel, format_frame\n"
                "out = open_protocol_channel()\n"
                "out.write(format_frame({'op': 'ready', 'pid': 1}))\n"
                "out.flush()\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            client = NativeImageDaemonClient(root / "daemon")
            cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(sleeper)]

            # Start daemon normally, then hold client._lock on a separate thread simulating a wedged run_job.
            with client._lock:
                client._start_locked(cmd, DEVICE, dict(os.environ))
                daemon_pid = client.pid
                self.assertIsNotNone(daemon_pid)

            lock_acquired = threading.Event()
            release_lock = threading.Event()

            def wedge_holder():
                with client._lock:
                    lock_acquired.set()
                    release_lock.wait(timeout=10.0)

            holder_thread = threading.Thread(target=wedge_holder, daemon=True)
            holder_thread.start()
            self.assertTrue(lock_acquired.wait(timeout=2.0))
            try:
                t0 = time.monotonic()
                client.shutdown(timeout=0.5, reason="wedged_test")
                elapsed = time.monotonic() - t0
                # Must return within bounded time (well under 3s, never hang on the 10s lock!).
                self.assertLess(elapsed, 3.0)
                self.assertFalse(client.is_alive())
                self.assertFalse(psutil.pid_exists(daemon_pid))
            finally:
                release_lock.set()
                holder_thread.join(timeout=2.0)

    def test_run_job_keeps_process_snapshot_during_shutdown_fallback(self):
        run_thread = threading.current_thread()
        waiting_for_event = threading.Event()
        at_process_read = threading.Event()
        shutdown_done = threading.Event()

        def overlap_shutdown():
            if threading.current_thread() is run_thread and waiting_for_event.is_set():
                waiting_for_event.clear()
                at_process_read.set()
                self.assertTrue(shutdown_done.wait(timeout=3.0))

        class Client(NativeImageDaemonClient):
            def __getattribute__(self, name):
                value = super().__getattribute__(name)
                if name == "_process" and not self._proc_lock.locked():
                    # Pause an unsafe reader just after it tests the shared handle.
                    overlap_shutdown()
                return value

        def poll():
            overlap_shutdown()
            return proc.returncode

        def no_event(*, timeout):
            waiting_for_event.set()
            raise queue.Empty

        proc = SimpleNamespace(pid=42, poll=poll, returncode=None, stdin=None, stdout=None)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            client = Client(work)
            client._process = proc

            def shutdown():
                if at_process_read.wait(timeout=3.0):
                    client.shutdown(timeout=0.1, reason="read_race_test")
                    shutdown_done.set()

            with (
                patch.object(client, "_start_locked"),
                patch.object(client, "_send_locked"),
                patch.object(client._events, "get", side_effect=no_event),
                patch("native_image_daemon._kill_process_tree", side_effect=lambda child, **_: setattr(child, "returncode", 0)),
            ):
                shutdown_thread = threading.Thread(target=shutdown, daemon=True)
                shutdown_thread.start()
                try:
                    self.assertFalse(client.run_job([], work, {}, None, threading.Event(), MagicMock(), "Qwen", {}))
                finally:
                    waiting_for_event.clear()
                    shutdown_thread.join(timeout=3.0)
            self.assertTrue(shutdown_done.is_set())
            self.assertIsNone(client._process)

    def test_reader_join_uses_remaining_deadline_on_release_and_shutdown(self):
        for action in ("release", "shutdown", "shutdown_fallback"):
            for budget, elapsed, expected in ((1.0, 0.75, 0.25), (5.0, 1.0, 2.0), (1.0, 1.0, 0.0)):
                with self.subTest(action=action, budget=budget, elapsed=elapsed):
                    client = NativeImageDaemonClient(ROOT)
                    client._process = SimpleNamespace(poll=lambda: 0, pid=42, stdin=None, stdout=None)
                    reader = MagicMock()
                    reader.is_alive.return_value = True
                    client._reader_thread = reader
                    clock = MagicMock(side_effect=[10.0, 10.0 + elapsed, 10.0 + elapsed])
                    client._lock = MagicMock()
                    client._lock.acquire.return_value = action != "shutdown_fallback"

                    with patch("native_image_daemon.time.monotonic", clock):
                        if action == "release":
                            self.assertTrue(client.release(timeout=budget))
                        else:
                            client.shutdown(timeout=budget)

                    if expected:
                        reader.join.assert_called_once_with(timeout=expected)
                    else:
                        reader.join.assert_not_called()
                    self.assertIsNone(client._reader_thread)

    def test_unified_queue_stop_advances_after_worker_thread_join_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            leases = GpuLeases(root / "leases", probe_legacy_comfy=False)
            release_calls = []
            unblock_worker = threading.Event()
            worker_entered = threading.Event()

            worker_done = threading.Event()

            class HungDriver:
                requires_gpu = True

                def preflight(self, job):
                    return None

                def run(self, job, grant, cancel, report):
                    worker_entered.set()
                    # Deliberately ignore cancel until unblock_worker is set.
                    try:
                        unblock_worker.wait(timeout=10.0)
                    finally:
                        worker_done.set()
                    return None

                def release_gpu_resources(self, *, reason="explicit", device=None, timeout=5.0):
                    release_calls.append((reason, timeout))

            driver = HungDriver()
            q = UnifiedNativeQueue(
                root / "queue.json",
                drivers={"native-h3-image": driver},
                leases=leases,
                device=lambda: DEVICE,
                poll_interval=0.02,
            )
            q.start()
            q.enqueue({
                "projectId": "p1",
                "nodeId": "n1",
                "executor": "native-h3-image",
                "workflow": {"a": 1},
            })
            self.assertTrue(worker_entered.wait(timeout=3.0))
            try:
                t0 = time.monotonic()
                q.stop(timeout=0.4)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 2.5)
                self.assertEqual(len(release_calls), 1)
                self.assertEqual(release_calls[0][0], "queue_stop_timeout")
                self.assertGreater(release_calls[0][1], 0.0)
            finally:
                unblock_worker.set()
                worker_done.wait(timeout=2.0)
                time.sleep(0.05)


class Hardening3ResidentBudgetAndCleanupTests(unittest.TestCase):
    """Hardening 3: dit_reused=False offload before budget, encoder finally offload, exact gpu_resident sync."""

    def _build_fixture(self, root: Path):
        models = root / "models"
        for group, name, payload in (
            ("diffusion_models", STANDARD, b"dit-v1"),
            ("text_encoders", ENCODER, b"enc-v1"),
            ("vae", VAE, b"vae-v1"),
            ("loras", REALISM, b"lora-v1"),
        ):
            p = models / group / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(payload)
        ref_img = root / "ref.png"
        Image.new("RGB", (64, 64), (100, 120, 140)).save(ref_img, format="PNG")
        ref_sha = hashlib.sha256(ref_img.read_bytes()).hexdigest()
        req = {
            "models": str(models),
            "encoder": str(models / "text_encoders" / ENCODER),
            "pictures": [{"path": str(ref_img), "sha256": ref_sha}],
            "prompt": "Edit <image1>: test",
            "resolution": 64,
            "width": 64,
            "height": 64,
            "steps": 4,
            "seed": 0,
            "loraStrength": None,
        }
        return models, req

    def test_dit_reused_false_offloads_old_dit_and_empties_cache_before_measuring_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _, req = self._build_fixture(root)
            events = []
            loader_budgets = []
            old_dit_on_gpu = {"active": False}

            class FakeModel:
                def __init__(self, kind, tag):
                    self.kind = kind
                    self.tag = tag
                    self.module = SimpleNamespace()
                    self.compute_dtype = "bfloat16"
                    self.estimated_vram_gb = 7.3 if kind == "dit" else 0.7
                    self.device = "cuda" if kind == "dit" else "cpu"
                    if kind == "dit":
                        old_dit_on_gpu["active"] = True

                def offload(self):
                    self.device = "cpu"
                    if self.kind == "dit":
                        old_dit_on_gpu["active"] = False
                        events.append(f"offload_dit:{self.tag}")

            dit_seq = {"n": 0}

            class FakeLoader:
                def __init__(self, *, device="cuda", vram_gb=None, fp8_quantize="off"):
                    loader_budgets.append(vram_gb)

                def load(self, source, kind):
                    if kind == "diffusion_model":
                        dit_seq["n"] += 1
                        return FakeModel("dit", dit_seq["n"])
                    return FakeModel("vae", 1)

            class FakeGen:
                def __init__(self, dit, te, vae, device_plan, vram_gb=None):
                    self.dit, self.vae, self.device_plan = dit, vae, device_plan

                def _causal3d_decode_fits(self, lat, dev):
                    return True

                def _decode_need_gb(self, lat):
                    return 4.0

                def latent_shape_for(self, w, h):
                    return (1, 16, 1, h // 8, w // 8)

                def encode_image(self, arr):
                    return SimpleNamespace(shape=(1, 16, 1, 8, 8))

                def sample(self, cond, shape, *, seed, steps, cfg_scale, sampler, sigmas, noise, hooks):
                    return SimpleNamespace(shape=shape)

                def decode(self, out):
                    return [np.full((64, 64, 3), 50, dtype=np.uint8)]

            class FakeRand:
                def __init__(self, dev):
                    pass

                def manual_seed(self, seed):
                    return np.random.default_rng(seed)

            def mem_get_info():
                # Old DiT occupying 8 GiB while resident; once offloaded, 14 GiB free!
                free_gb = 6 if old_dit_on_gpu["active"] else 14
                events.append(f"mem_get_info:{free_gb}g")
                return (free_gb * 2**30, 24 * 2**30)

            def empty_cache():
                events.append("empty_cache")

            fake_torch = ModuleType("torch")
            fake_torch.__dict__.update(
                arange=np.arange,
                tensor=np.array,
                inference_mode=lambda: patch.dict(os.environ, {}, clear=False),
                float32=np.float32,
                Generator=FakeRand,
                randn=lambda shape, generator, dtype: generator.standard_normal(shape, dtype=dtype),
                __version__="fixture",
                version=SimpleNamespace(cuda="fixture"),
                cuda=SimpleNamespace(mem_get_info=mem_get_info, empty_cache=empty_cache, is_initialized=lambda: False),
            )
            fake_modules = {
                "torch": fake_torch,
                "safetensors.torch": SimpleNamespace(load_file=lambda p: {"w": 1}),
                "src.platform.runtime.native.engine": SimpleNamespace(
                    Conditioning=SimpleNamespace, NativeEngineLoader=FakeLoader, NativeGenerator=FakeGen,
                ),
                "src.platform.runtime.native.kernels.operations": SimpleNamespace(fp8_ops=object()),
                "src.platform.runtime.native.lora": SimpleNamespace(apply_loras=lambda m, l, runtime_only=True: (1, 0)),
                "src.platform.runtime.native.memory.device_plan": SimpleNamespace(make_device_plan=lambda preferred="cuda": SimpleNamespace(vae_device="cuda")),
                "src.platform.runtime.native.memory.text_encoder": SimpleNamespace(configure_text_encoder_placement=lambda *a, **kw: None),
                "src.platform.runtime.native.sampling.hooks": SimpleNamespace(ProgressHook=lambda fn: fn),
                "src.platform.runtime.native.text_encoders.loader": SimpleNamespace(
                    load_text_encoder=lambda *a, **kw: SimpleNamespace(module=SimpleNamespace(), offload=lambda: None),
                ),
                "src.pipelines.pipes.model_loader.qwen_image21.qwen_image21_clip": SimpleNamespace(
                    QwenImage21ClipTextEncoder=lambda enc, device="cuda": SimpleNamespace(
                        encode_prompt=lambda *a, **kw: SimpleNamespace(embeds={}),
                    ),
                ),
            }
            state = PersistentQwenState()
            with (
                patch.dict(sys.modules, fake_modules),
                patch.dict(os.environ, {"REFMUSE_QWEN_CACHE_ENCODER": "1", "REFMUSE_QWEN_INT8_CONVROT_FAST": "0"}),
            ):
                # Run 1: load dit #1 (no LoRA) -> stays resident on CUDA.
                generate_variant(dict(req), lambda s, p: None, state=state)
                self.assertEqual(state.dit.tag, 1)
                self.assertTrue(state.gpu_resident)

                # Run 2: switch LoRA -> dit_reused=False; must offload dit #1 + empty_cache BEFORE mem_get_info!
                events.clear()
                loader_budgets.clear()
                generate_variant(dict(req, loraStrength=0.6), lambda s, p: None, state=state)
                self.assertEqual(state.dit.tag, 2)
                offload_idx = events.index("offload_dit:1")
                empty_after_offload = events.index("empty_cache", offload_idx)
                mem_after_empty = events.index("mem_get_info:14g", empty_after_offload)
                self.assertLess(offload_idx, empty_after_offload)
                self.assertLess(empty_after_offload, mem_after_empty)
                # Budget must reflect freed 14 GiB - 4 = 10 GiB (NOT 6 - 4 = 2 GiB!).
                self.assertEqual(loader_budgets, [10.0])

    def test_encoder_and_decode_failures_sync_gpu_residency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _, req = self._build_fixture(root)
            encoder_offloads = {"count": 0}
            empty_cache_calls = {"count": 0}

            class FakeEncoder:
                def __init__(self):
                    self.module = SimpleNamespace()
                    self.device = "cuda"

                def offload(self):
                    self.device = "cpu"
                    encoder_offloads["count"] += 1

            class FakeModel:
                def __init__(self, kind):
                    self.kind = kind
                    self.module = SimpleNamespace()
                    self.compute_dtype = "bfloat16"
                    self.estimated_vram_gb = 7.3 if kind == "dit" else 0.7
                    self.device = "cuda" if kind == "dit" else "cpu"

                def offload(self):
                    self.device = "cpu"

            class FakeLoader:
                def __init__(self, **kw):
                    pass

                def load(self, source, kind):
                    return FakeModel("dit" if kind == "diffusion_model" else "vae")

            class DecodeOomFallbackGen:
                def __init__(self, dit, te, vae, device_plan, vram_gb=None):
                    self.dit, self.vae, self.device_plan = dit, vae, device_plan

                def _causal3d_decode_fits(self, lat, dev):
                    return True

                def _decode_need_gb(self, lat):
                    return 4.0

                def latent_shape_for(self, w, h):
                    return (1, 16, 1, h // 8, w // 8)

                def encode_image(self, arr):
                    return SimpleNamespace(shape=(1, 16, 1, 8, 8))

                def sample(self, cond, shape, *, seed, steps, cfg_scale, sampler, sigmas, noise, hooks):
                    return SimpleNamespace(shape=shape)

                def decode(self, out):
                    # Simulate decode()-internal OOM fallback offloading DiT to CPU even though skip_offload was True!
                    self.dit.offload()
                    return [np.full((64, 64, 3), 20, dtype=np.uint8)]

            class FakeRand:
                def __init__(self, dev):
                    pass

                def manual_seed(self, seed):
                    return np.random.default_rng(seed)

            encode_prompt = MagicMock(side_effect=RuntimeError("encoder syntax boom"))

            fake_torch = ModuleType("torch")
            fake_torch.__dict__.update(
                arange=np.arange,
                tensor=np.array,
                inference_mode=lambda: patch.dict(os.environ, {}, clear=False),
                float32=np.float32,
                Generator=FakeRand,
                randn=lambda shape, generator, dtype: generator.standard_normal(shape, dtype=dtype),
                __version__="fixture",
                version=SimpleNamespace(cuda="fixture"),
                cuda=SimpleNamespace(
                    mem_get_info=lambda: (14 * 2**30, 24 * 2**30),
                    empty_cache=lambda: empty_cache_calls.__setitem__("count", empty_cache_calls["count"] + 1),
                    is_initialized=lambda: False,
                ),
            )
            fake_modules = {
                "torch": fake_torch,
                "safetensors.torch": SimpleNamespace(load_file=lambda p: {}),
                "src.platform.runtime.native.engine": SimpleNamespace(
                    Conditioning=SimpleNamespace, NativeEngineLoader=FakeLoader, NativeGenerator=DecodeOomFallbackGen,
                ),
                "src.platform.runtime.native.kernels.operations": SimpleNamespace(fp8_ops=object()),
                "src.platform.runtime.native.lora": SimpleNamespace(apply_loras=lambda m, l, runtime_only=True: (1, 0)),
                "src.platform.runtime.native.memory.device_plan": SimpleNamespace(make_device_plan=lambda preferred="cuda": SimpleNamespace(vae_device="cuda")),
                "src.platform.runtime.native.memory.text_encoder": SimpleNamespace(configure_text_encoder_placement=lambda *a, **kw: None),
                "src.platform.runtime.native.sampling.hooks": SimpleNamespace(ProgressHook=lambda fn: fn),
                "src.platform.runtime.native.text_encoders.loader": SimpleNamespace(load_text_encoder=lambda *a, **kw: FakeEncoder()),
                "src.pipelines.pipes.model_loader.qwen_image21.qwen_image21_clip": SimpleNamespace(
                    QwenImage21ClipTextEncoder=lambda enc, device="cuda": SimpleNamespace(encode_prompt=encode_prompt),
                ),
            }
            state = PersistentQwenState()
            with (
                patch.dict(sys.modules, fake_modules),
                patch.dict(os.environ, {"REFMUSE_QWEN_CACHE_ENCODER": "1", "REFMUSE_QWEN_INT8_CONVROT_FAST": "0"}),
            ):
                # 1) Encoder exception -> finally MUST offload encoder and empty CUDA cache.
                with self.assertRaisesRegex(RuntimeError, "encoder syntax boom"):
                    generate_variant(dict(req), lambda s, p: None, state=state)
                self.assertEqual(encoder_offloads["count"], 1)
                self.assertGreaterEqual(empty_cache_calls["count"], 1)

                # 2) The retry offloads DiT and VAE even if encoding raises again.
                state.dit = FakeModel("dit")
                state.vae = FakeModel("vae")
                state.vae.device = "cuda"
                state.gpu_resident = True
                encode_prompt.reset_mock()
                encode_prompt.side_effect = [RuntimeError("out of memory"), RuntimeError("encoder retry boom")]
                with self.assertRaisesRegex(RuntimeError, "encoder retry boom"):
                    generate_variant(dict(req), lambda s, p: None, state=state)
                self.assertEqual(encode_prompt.call_count, 2)
                self.assertEqual(state.dit.device, "cpu")
                self.assertEqual(state.vae.device, "cpu")
                self.assertEqual(state.encoder.device, "cpu")
                self.assertFalse(state.gpu_resident)
                self.assertFalse(state.is_gpu_resident())

                # 3) A successful retry reaches decode, whose internal offload also updates residency.
                # Also verify empty_cache() is invoked both before and after decode to avoid WDDM fragmentation spikes.
                empty_before_run2 = empty_cache_calls["count"]
                state.dit.device = "cuda"
                state.gpu_resident = True
                encode_prompt.reset_mock()
                encode_prompt.side_effect = [RuntimeError("out of memory"), SimpleNamespace(embeds={})]
                image = generate_variant(dict(req), lambda s, p: None, state=state)
                self.assertEqual(encode_prompt.call_count, 2)
                self.assertEqual(image.size, (64, 64))
                self.assertFalse(state.gpu_resident)
                self.assertFalse(state.is_gpu_resident())
                self.assertGreaterEqual(empty_cache_calls["count"] - empty_before_run2, 3)


class Hardening4Win32BinaryModeAndDeviceFilterTests(unittest.TestCase):
    """Hardening 4: Win32 O_BINARY mode on pipes and device-filtered release_gpu_resources."""

    def test_win32_binary_mode_helper_and_pipe_reader_compatibility(self):
        # Memory stream (no fileno) must work cleanly without raising.
        lines = list(_iter_daemon_lines(io.StringIO('{"op":"ping"}\n')))
        self.assertEqual(lines, ['{"op":"ping"}\n'])
        self.assertFalse(_set_binary_mode_win32(None))
        self.assertFalse(_set_binary_mode_win32(-1))

        if sys.platform == "win32":
            import msvcrt

            r_fd, w_fd = os.pipe()
            try:
                with patch.object(msvcrt, "setmode", wraps=msvcrt.setmode) as spy_setmode:
                    self.assertTrue(_set_binary_mode_win32(r_fd))
                    spy_setmode.assert_called_with(r_fd, os.O_BINARY)

                os.write(w_fd, b'{"op":"ping"}\n')
                os.close(w_fd)
                w_fd = None
                with os.fdopen(r_fd, "r", encoding="utf-8") as reader:
                    r_fd = None
                    with patch.object(msvcrt, "setmode", wraps=msvcrt.setmode) as spy_pipe_mode:
                        got = list(_iter_daemon_lines(reader))
                    self.assertEqual(got, ['{"op":"ping"}\n'])
                    self.assertTrue(any(call.args[1] == os.O_BINARY for call in spy_pipe_mode.call_args_list))
            finally:
                if w_fd is not None:
                    os.close(w_fd)
                if r_fd is not None:
                    os.close(r_fd)

    def test_release_gpu_resources_filters_by_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            adapter = NativeImageAdapter(None, None, None, None, root / "scratch")
            fake_proc = MagicMock()
            fake_proc.poll.return_value = None
            fake_proc.pid = 999999
            adapter._daemon._process = fake_proc
            adapter._daemon._device = "gpu-11111111-1111-1111-1111-111111111111"

            with patch.object(adapter._daemon, "shutdown") as mock_shutdown:
                # Different device -> must NOT touch daemon!
                released_other = adapter.release_gpu_resources(
                    reason="preempt", device="gpu-22222222-2222-2222-2222-222222222222",
                )
                self.assertFalse(released_other)
                mock_shutdown.assert_not_called()

                # Matching device (case-insensitive) -> releases daemon!
                released_same = adapter.release_gpu_resources(
                    reason="preempt", device="GPU-11111111-1111-1111-1111-111111111111",
                )
                self.assertTrue(released_same)
                self.assertEqual(mock_shutdown.call_count, 1)

                # device=None -> releases unconditionally!
                released_all = adapter.release_gpu_resources(reason="shutdown", device=None)
                self.assertTrue(released_all)
                self.assertEqual(mock_shutdown.call_count, 2)


class P1AccelerationSwitchesAndDryRunTests(unittest.TestCase):
    """P1: SageAttention2 switch + fallback, FBCache standard/fast tier, and Exp-3 dry-run + 4 crops."""

    def test_sageattention2_auto_probe_and_safe_sdpa_fallback(self):
        class FakeDispatch:
            def __init__(self, avail):
                self._avail = list(avail)
                self._override = None

            def available_backends(self, device_index=None):
                return list(self._avail)

            def get_backend_override(self):
                return self._override

            def set_backend_override(self, name):
                self._override = name

            def get_attention_backend(self, override=None, device_index=None):
                target = override if override is not None else self._override
                if target in self._avail:
                    return target
                return self._avail[0]

        # 1) Default env -> conservative SDPA.
        d1 = FakeDispatch(["sdpa"])
        with configure_attention_backend({}, dispatch_mod=d1, probe={"triton_available": False, "sageattention_installed": False, "sageattention_is_v2": False}) as info:
            self.assertEqual(info["requested"], "sdpa")
            self.assertEqual(info["active"], "sdpa")
            self.assertIsNone(info["fallback_reason"])
        self.assertIsNone(d1.get_backend_override())

        # 2) Zero sageattention env requesting sage2 -> 100% safe fallback to SDPA without raising.
        d2 = FakeDispatch(["sdpa"])
        with configure_attention_backend(
            {ATTENTION_BACKEND_ENV: "sage2"},
            dispatch_mod=d2,
            probe={"triton_available": False, "sageattention_installed": False, "sageattention_is_v2": False},
        ) as info:
            self.assertEqual(info["requested"], "sage2")
            self.assertEqual(info["active"], "sdpa")
            self.assertEqual(info["fallback_reason"], "sageattention_not_installed")

        # 3) SAGE_ATTENTION=1 with sageattention v2 + triton + sage2 available -> activates sage2 unpinned & restores!
        d3 = FakeDispatch(["sage2", "sage", "sdpa"])
        d3._broken_kernels = {}
        d3._resolve_dispatch = lambda *a, **kw: "sage2" if not kw.get("masked") else "sdpa"
        d3.set_backend_override("sdpa")
        with configure_attention_backend(
            {SAGE_ATTENTION_ENV: "1"},
            dispatch_mod=d3,
            probe={"triton_available": True, "sageattention_installed": True, "sageattention_version": "2.2.0", "sageattention_is_v2": True},
        ) as info:
            self.assertEqual(info["requested"], "sage2")
            self.assertEqual(info["active"], "sage2")
            self.assertIsNone(info["fallback_reason"])
            # Unpinned (None) when sage2 is top priority so PotionUI keeps runtime KernelLoadError fallback!
            self.assertIsNone(d3.get_backend_override())
            self.assertEqual(d3._resolve_dispatch(), "sage2")
            self.assertEqual(d3._resolve_dispatch(), "sage2")
            self.assertEqual(d3._resolve_dispatch(masked=True), "sdpa")
        self.assertEqual(d3.get_backend_override(), "sdpa")
        self.assertEqual(info["dispatch_counts"], {"sage2": 2, "sdpa": 1})
        self.assertEqual(info["broken_kernels"], {})
        self.assertEqual(info["active_after"], "sage2")

        # 4) Fused elementwise opt-in guard: off by default, safe fallback without triton, toggles & restores with triton.
        flags_store = {"native_fused_elementwise": False}
        fake_flags = SimpleNamespace(runtime_flag_values=lambda: flags_store)
        with configure_fused_elementwise({}, runtime_flags_mod=fake_flags, probe={"triton_available": True}) as f_off:
            self.assertFalse(f_off["enabled"])
        with configure_fused_elementwise({FUSED_ELEMENTWISE_ENV: "1"}, runtime_flags_mod=fake_flags, probe={"triton_available": False}) as f_no_triton:
            self.assertFalse(f_no_triton["enabled"])
            self.assertEqual(f_no_triton["fallback_reason"], "triton_not_installed")
        with configure_fused_elementwise({FUSED_ELEMENTWISE_ENV: "1"}, runtime_flags_mod=fake_flags, probe={"triton_available": True}) as f_on:
            self.assertTrue(f_on["enabled"])
            self.assertTrue(flags_store["native_fused_elementwise"])
        self.assertFalse(flags_store["native_fused_elementwise"])

    def test_speed_mode_recipe_parsing_and_fbcache_fallback_gates(self):
        base_graph = {
            "model": {"class_type": "UNETLoader", "inputs": {"unet_name": STANDARD, "weight_dtype": "default"}},
            "text": {"class_type": "CLIPLoader", "inputs": {"clip_name": ENCODER, "type": "qwen_image", "device": "default"}},
            "vae": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
            "source": {"class_type": "LoadImage", "inputs": {"image": "assets/" + "a" * 64 + ".png"}},
            "encode": {
                "class_type": "TextEncodeQwenImage21",
                "inputs": {
                    "clip": ["text", 0], "vae": ["vae", 0], "prompt": "Edit <image1>: test",
                    "negative_prompt": "", "resolution": 1024, "images.image_1": ["source", 0],
                },
            },
            "sample": {
                "class_type": "KSampler",
                "inputs": {
                    "model": ["model", 0], "seed": 0, "steps": 40, "cfg": 1, "sampler_name": "euler",
                    "scheduler": "simple", "positive": ["encode", 0], "negative": ["encode", 1],
                    "latent_image": ["encode", 2], "denoise": 1,
                },
            },
            "decode": {"class_type": "VAEDecode", "inputs": {"samples": ["sample", 0], "vae": ["vae", 0]}},
            "save": {"class_type": "SaveImage", "inputs": {"images": ["decode", 0], "filename_prefix": "image/H3_Qwen21Edit"}},
        }
        # Default graph stays unchanged (no qwenSpeedMode key injected).
        opts_default = read_recipe(base_graph)
        self.assertNotIn("qwenSpeedMode", opts_default)

        # Explicit fast mode accepted.
        fast_graph = {**base_graph, "speedMode": {"mode": "fast"}}
        opts_fast = read_recipe(fast_graph)
        self.assertEqual(opts_fast["qwenSpeedMode"], "fast")

        # Invalid speedMode rejected.
        with self.assertRaisesRegex(ValueError, "推理速度档位无效"):
            read_recipe({**base_graph, "speedMode": {"mode": "hyper"}})

        # resolve_speed_mode defaults & overrides.
        m0, o0, fb0 = resolve_speed_mode({}, {})
        self.assertEqual((m0, o0, fb0), ("standard", None, None))
        m1, o1, fb1 = resolve_speed_mode({"qwenSpeedMode": "fast"}, {FBCACHE_THRESHOLD_ENV: "0.10"})
        self.assertEqual(m1, "fast")
        self.assertAlmostEqual(o1["rel_threshold"], 0.10)
        self.assertIsNone(fb1)
        m2, o2, fb2 = resolve_speed_mode({}, {SPEED_MODE_ENV: "fbcache"})
        self.assertEqual(m2, "fast")
        self.assertEqual(o2["warmup_steps"], 4)

        # Gate 1: generator without step_cache_options falls back safely to standard.
        gen_no_opt = SimpleNamespace(sample=lambda cond, shape, seed=0: None)
        dit_ok = SimpleNamespace(module=SimpleNamespace(forward=lambda x, **kw: x))
        sc, tel = prepare_step_cache_for_generator(gen_no_opt, dit_ok, "fast", o1)
        self.assertIsNone(sc)
        self.assertEqual(tel["speed_mode_active"], "standard")
        self.assertFalse(tel["fbcache_enabled"])
        self.assertEqual(tel["fbcache_fallback_reason"], "generator_sample_no_step_cache_options")

        # Gate 2: model without step_cache kwarg falls back safely to standard.
        gen_ok = SimpleNamespace(sample=lambda cond, shape, step_cache_options=None: None)
        dit_no_cache = SimpleNamespace(module=SimpleNamespace(forward=lambda x, t: x))
        sc2, tel2 = prepare_step_cache_for_generator(gen_ok, dit_no_cache, "fast", o1)
        self.assertIsNone(sc2)
        self.assertEqual(tel2["fbcache_fallback_reason"], "model_no_step_cache_support")

        # Gate 3: both support step_cache -> activates fast mode!
        sc3, tel3 = prepare_step_cache_for_generator(gen_ok, dit_ok, "fast", o1)
        self.assertEqual(sc3, o1)
        self.assertEqual(tel3["speed_mode_active"], "fast")
        self.assertTrue(tel3["fbcache_enabled"])
        self.assertIsNone(tel3["fbcache_fallback_reason"])

        # Gate 4: observe_step_cache_stats captures FirstBlockCache computed/skipped counts & restores forward cleanly.
        class FakeStepCache:
            def __init__(self):
                self.c = 0
                self.s = 0

            def stats(self):
                return {"computed": self.c, "skipped": self.s}

        class FakeDitModule:
            def forward(self, x, **kwargs):
                sc = kwargs.get("step_cache")
                if sc is not None:
                    if x % 2 == 0:
                        sc.c += 1
                    else:
                        sc.s += 1
                return x

        fake_dit = SimpleNamespace(module=FakeDitModule())
        cache_obj = FakeStepCache()
        with observe_step_cache_stats(fake_dit, tel3):
            for step in range(10):
                fake_dit.module.forward(step, step_cache=cache_obj)
        self.assertNotIn("forward", vars(fake_dit.module))
        self.assertEqual(
            tel3["fbcache_stats"],
            {"branches": 1, "computed_steps": 5, "skipped_steps": 5, "total_steps": 10, "skip_ratio": 0.5},
        )

    def test_bench_qwen_p1_dry_run_and_four_region_crops(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "p1-bench-out"
            env = {**os.environ, "CUDA_VISIBLE_DEVICES": "-1"}
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "bench_qwen_p1.py"),
                    "--exp", "all",
                    "--dry-run",
                    "--python", str(sys.executable),
                    "--engine", str(ROOT),
                    "--models", str(root),
                    "--output-dir", str(out_dir),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            plan = json.loads(proc.stdout)
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["suite"], "p1_exp3")
            self.assertEqual(plan["cuda_visible_devices"], "-1")
            res_labels = [r["label"] for r in plan["resolutions"]]
            self.assertEqual(res_labels, ["512x672", "1024x1024"])
            for r in plan["resolutions"]:
                self.assertEqual(len(r["review_crops"]), 4)
            by_name = {e["name"]: e for e in plan["experiments"]}
            self.assertEqual(set(by_name.keys()), {"exp3_standard", "exp3_fast_fbcache"})
            self.assertEqual(by_name["exp3_standard"]["env"]["REFMUSE_QWEN_SPEED_MODE"], "standard")
            self.assertEqual(by_name["exp3_standard"]["env"]["REFMUSE_QWEN_ATTENTION_BACKEND"], "sage2")
            self.assertEqual(by_name["exp3_standard"]["env"]["REFMUSE_QWEN_INT8_CONVROT_TRITON"], "1")
            self.assertEqual(by_name["exp3_fast_fbcache"]["env"]["REFMUSE_QWEN_SPEED_MODE"], "fast")
            self.assertTrue((out_dir / "dry-run-plan.json").is_file())

            # Exercise 4-region review crop extraction & per-region MAE/PSNR comparison on CPU PNGs.
            ref_png = root / "ref_512x672.png"
            cand_png = root / "cand_512x672.png"
            arr = np.full((672, 512, 3), 120, dtype=np.uint8)
            Image.fromarray(arr).save(ref_png, format="PNG")
            arr2 = arr.copy()
            arr2[60:200, 140:300] = 130  # perturb face_upper region only
            Image.fromarray(arr2).save(cand_png, format="PNG")
            boxes = resolve_crop_boxes(512, 672)
            metrics = compare_images_with_regions(ref_png, cand_png, boxes, crops_dir=root / "crops", prefix="test_")
            self.assertEqual(len(metrics["regions"]), 4)
            self.assertGreater(metrics["regions"]["face_upper"]["mae_u8"], 0.0)
            self.assertEqual(metrics["regions"]["lower_bg"]["mae_u8"], 0.0)
            self.assertEqual(len(metrics["candidate_crops"]), 4)
            for crop_path in metrics["candidate_crops"].values():
                self.assertTrue(Path(crop_path).is_file())


if __name__ == "__main__":
    unittest.main()
