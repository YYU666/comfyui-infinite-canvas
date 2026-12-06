"""Pure-CPU unit tests for P0-a persistent Qwen daemon, decode offload skip, reference precheck, and dry-run benchmark."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
import psutil

import image_benchmark_capture as bench
from gpu_lease import GpuLeases
from native_h3_image import NativeImageAdapter
from native_image_daemon import (
    IDLE_OFFLOAD_ENV,
    PERSISTENT_ENV,
    NativeImageDaemonClient,
    format_frame,
    parse_frame,
    run_daemon_loop,
)
from native_qwen_recipe import ENCODER, REALISM, STANDARD, VAE, WEIGHT_BYTES
from native_variant_worker import (
    KEEP_DIT_ON_DECODE_ENV,
    PersistentQwenState,
    can_keep_dit_for_decode,
    generate_variant,
    lookup_cached_reference,
)
from project_store import ProjectStore
from test_unified_native_runtime import DEVICE, Driver
from test_unified_qwen import create_shapes
from unified_native_queue import UnifiedNativeQueue

ROOT = Path(__file__).resolve().parent


class DecodeAndReferencePrecheckTests(unittest.TestCase):
    def test_decode_skips_dit_offload_on_24gb_and_falls_back_on_low_vram(self):
        latent_512x672 = SimpleNamespace(shape=(1, 16, 1, 84, 64))
        vae = SimpleNamespace(estimated_vram_gb=0.68)
        plan = SimpleNamespace(vae_device="cuda")

        # 24GB RTX 3090 Ti after DiT (~14 GiB free): fits with margin -> skip offload.
        gen_fits = SimpleNamespace(
            device_plan=plan,
            vae=vae,
            _causal3d_decode_fits=lambda lat, dev: True,
            _decode_need_gb=lambda lat: 7.2,
        )
        torch_24g = SimpleNamespace(cuda=SimpleNamespace(mem_get_info=lambda: (14 * 2**30, 24 * 2**30)))
        self.assertTrue(can_keep_dit_for_decode(gen_fits, latent_512x672, torch_24g, env={}))

        # Explicit opt-out forces offload.
        self.assertFalse(
            can_keep_dit_for_decode(gen_fits, latent_512x672, torch_24g, env={KEEP_DIT_ON_DECODE_ENV: "0"})
        )

        # Low VRAM (4 GiB free) -> must fallback to offload.
        torch_low = SimpleNamespace(cuda=SimpleNamespace(mem_get_info=lambda: (4 * 2**30, 12 * 2**30)))
        self.assertFalse(can_keep_dit_for_decode(gen_fits, latent_512x672, torch_low, env={}))

        # Engine fit predicate says False -> must fallback to offload.
        gen_no_fit = SimpleNamespace(
            device_plan=plan,
            vae=vae,
            _causal3d_decode_fits=lambda lat, dev: False,
            _decode_need_gb=lambda lat: 7.2,
        )
        self.assertFalse(can_keep_dit_for_decode(gen_no_fit, latent_512x672, torch_24g, env={}))

        # mem_get_info query failure -> safe fallback to offload.
        def broken_mem():
            raise RuntimeError("cuda driver unavailable")

        torch_err = SimpleNamespace(cuda=SimpleNamespace(mem_get_info=broken_mem))
        self.assertFalse(can_keep_dit_for_decode(gen_fits, latent_512x672, torch_err, env={}))

    def test_reference_cache_precheck_skips_encode_image_and_respects_tiled(self):
        class FakeTensor:
            def __init__(self, name):
                self.name = name
                self.moved_to = None

            def to(self, *, device):
                self.moved_to = device
                return self

        class FakeCache:
            def __init__(self, hit=True):
                self.hit = hit
                self.lookups = []

            def lookup(self, key, shape, dtype):
                self.lookups.append((key, shape, dtype))
                return FakeTensor("cached-latent") if self.hit else None

        class FakeGen:
            def __init__(self):
                self.encode_calls = 0

            def _is_causal3d_vae(self):
                return True

            def latent_shape_for(self, width, height):
                return (1, 16, 1, height // 8, width // 8)

            def encode_image(self, pixels):
                self.encode_calls += 1
                return FakeTensor("encoded-latent")

        gen = FakeGen()
        cache = FakeCache(hit=True)
        hit = lookup_cached_reference(
            gen, cache, {"vae": "abc"}, [("sha", (512, 672), "pix")], 0, (512, 672),
            dtype="bfloat16", device="cuda", force_tiled=False,
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit.name, "cached-latent")
        self.assertEqual(hit.moved_to, "cuda")
        self.assertEqual(gen.encode_calls, 0)
        self.assertEqual(len(cache.lookups), 1)
        self.assertEqual(cache.lookups[0][1], (1, 16, 1, 84, 64))

        # force_tiled=True must bypass precheck.
        bypassed = lookup_cached_reference(
            gen, cache, {"vae": "abc"}, [("sha", (512, 672), "pix")], 0, (512, 672),
            dtype="bfloat16", device="cuda", force_tiled=True,
        )
        self.assertIsNone(bypassed)

        # Cache miss returns None so caller falls back to gen.encode_image().
        miss_cache = FakeCache(hit=False)
        self.assertIsNone(
            lookup_cached_reference(
                gen, miss_cache, {"vae": "abc"}, [("sha", (512, 672), "pix")], 0, (512, 672),
                dtype="bfloat16", device="cuda", force_tiled=False,
            )
        )


class PersistentStateInvalidationTests(unittest.TestCase):
    def test_weight_and_lora_changes_invalidate_cached_components_and_precheck_skips_vae(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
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
            Image.new("RGB", (64, 64), (120, 80, 60)).save(ref_img, format="PNG")
            ref_sha = hashlib.sha256(ref_img.read_bytes()).hexdigest()

            load_counts = {"encoder": 0, "dit": 0, "vae": 0, "lora": 0, "encode_image": 0, "dit_offload": 0}
            free_vram = {"bytes": 14 * 2**30}

            class FakeModel:
                def __init__(self, kind):
                    self.kind = kind
                    self.module = SimpleNamespace()
                    self.compute_dtype = "bfloat16"
                    self.estimated_vram_gb = 7.2 if kind == "dit" else 0.7
                    self.device = "cuda" if kind == "dit" else "cpu"

                def offload(self):
                    self.device = "cpu"
                    if self.kind == "dit":
                        load_counts["dit_offload"] += 1

            class FakeEncoder:
                def __init__(self):
                    self.module = SimpleNamespace()
                    self.offloads = 0

                def offload(self):
                    self.offloads += 1

            class FakeLoader:
                def __init__(self, **kw):
                    pass

                def load(self, source, kind):
                    if kind == "diffusion_model":
                        load_counts["dit"] += 1
                        return FakeModel("dit")
                    load_counts["vae"] += 1
                    return FakeModel("vae")

            class FakeGenerator:
                def __init__(self, dit, te, vae, device_plan, vram_gb=None):
                    self.dit = dit
                    self.vae = vae
                    self.device_plan = device_plan

                def _is_causal3d_vae(self):
                    return True

                def _causal3d_decode_fits(self, latents, device):
                    return free_vram["bytes"] >= 10 * 2**30

                def _decode_need_gb(self, latents):
                    return 6.5

                def latent_shape_for(self, w, h):
                    return (1, 16, 1, h // 8, w // 8)

                def encode_image(self, arr):
                    load_counts["encode_image"] += 1
                    return SimpleNamespace(shape=(1, 16, 1, 8, 8))

                def sample(self, cond, shape, *, seed, steps, cfg_scale, sampler, sigmas, noise, hooks):
                    for idx in range(steps):
                        hooks[0]((idx + 1) / steps, idx, steps)
                    return SimpleNamespace(shape=shape)

                def decode(self, out):
                    return [np.full((64, 64, 3), (10, 20, 30), dtype=np.uint8)]

            class FakeGenRand:
                def __init__(self, dev):
                    pass

                def manual_seed(self, seed):
                    return np.random.default_rng(seed)

            fake_torch = ModuleType("torch")
            fake_torch.__dict__.update(
                arange=np.arange,
                tensor=np.array,
                inference_mode=lambda: patch.dict(os.environ, {}, clear=False),
                float32=np.float32,
                Generator=FakeGenRand,
                randn=lambda shape, generator, dtype: generator.standard_normal(shape, dtype=dtype),
                __version__="fixture-torch",
                version=SimpleNamespace(cuda="fixture-cuda"),
                cuda=SimpleNamespace(
                    mem_get_info=lambda: (free_vram["bytes"], 24 * 2**30),
                    empty_cache=lambda: None,
                    is_initialized=lambda: False,
                ),
            )
            fake_modules = {
                "torch": fake_torch,
                "safetensors.torch": SimpleNamespace(load_file=lambda p: {"w": 1}),
                "src.platform.runtime.native.engine": SimpleNamespace(
                    Conditioning=SimpleNamespace, NativeEngineLoader=FakeLoader, NativeGenerator=FakeGenerator,
                ),
                "src.platform.runtime.native.kernels.operations": SimpleNamespace(fp8_ops=object()),
                "src.platform.runtime.native.lora": SimpleNamespace(
                    apply_loras=lambda mod, loras, runtime_only=True: (load_counts.__setitem__("lora", load_counts["lora"] + 1) or 1, 0),
                ),
                "src.platform.runtime.native.memory.device_plan": SimpleNamespace(
                    make_device_plan=lambda preferred="cuda": SimpleNamespace(vae_device="cuda"),
                ),
                "src.platform.runtime.native.memory.text_encoder": SimpleNamespace(
                    configure_text_encoder_placement=lambda *a, **kw: None,
                ),
                "src.platform.runtime.native.sampling.hooks": SimpleNamespace(ProgressHook=lambda fn: fn),
                "src.platform.runtime.native.text_encoders.loader": SimpleNamespace(
                    load_text_encoder=lambda *a, **kw: (load_counts.__setitem__("encoder", load_counts["encoder"] + 1) or FakeEncoder()),
                ),
                "src.pipelines.pipes.model_loader.qwen_image21.qwen_image21_clip": SimpleNamespace(
                    QwenImage21ClipTextEncoder=lambda enc, device="cuda": SimpleNamespace(
                        encode_prompt=lambda *a, **kw: SimpleNamespace(embeds={}),
                    ),
                ),
            }

            class HitRefCache:
                def __init__(self, cache_root):
                    self.root = cache_root

                def lookup(self, key, shape, dtype):
                    return SimpleNamespace(shape=shape, to=lambda device=None: SimpleNamespace(shape=shape, device=device))

            vae_file = models / "vae" / VAE
            req_base = {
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
                "referenceCache": {
                    "root": str(root / "refcache"),
                    "vaeSha256": hashlib.sha256(vae_file.read_bytes()).hexdigest(),
                    "vaeStamp": list(bench.stat_key(vae_file)),
                },
            }

            state = PersistentQwenState()
            with (
                patch.dict(sys.modules, fake_modules),
                patch("native_variant_worker.ReferenceCache", HitRefCache),
                patch("native_variant_worker.inspect.getfile", return_value=str(ref_img)),
                patch.dict(os.environ, {"REFMUSE_QWEN_CACHE_ENCODER": "1", "REFMUSE_QWEN_INT8_CONVROT_FAST": "0"}),
            ):
                # Run 1: cold loads all 3 components; 24GB skips dit.offload; precheck skips encode_image!
                img1 = generate_variant(dict(req_base), lambda s, p: None, state=state)
                self.assertEqual(img1.size, (64, 64))
                self.assertEqual((load_counts["encoder"], load_counts["dit"], load_counts["vae"]), (1, 1, 1))
                self.assertEqual(load_counts["encode_image"], 0)
                self.assertEqual(load_counts["dit_offload"], 0)
                self.assertEqual(state.last_cache_hits, {"encoder": False, "dit": False, "vae": False})

                # Run 2: identical recipe -> all 3 cached components hit!
                generate_variant(dict(req_base), lambda s, p: None, state=state)
                self.assertEqual((load_counts["encoder"], load_counts["dit"], load_counts["vae"]), (1, 1, 1))
                self.assertEqual(state.last_cache_hits, {"encoder": True, "dit": True, "vae": True})

                # Run 3: LoRA strength changed -> DiT reloads with LoRA; encoder & VAE stay cached!
                req_lora = dict(req_base, loraStrength=0.6)
                generate_variant(req_lora, lambda s, p: None, state=state)
                self.assertEqual((load_counts["encoder"], load_counts["dit"], load_counts["vae"], load_counts["lora"]), (1, 2, 1, 1))
                self.assertEqual(state.last_cache_hits, {"encoder": True, "dit": False, "vae": True})

                # Run 4: DiT weight file changed on disk -> DiT reloads automatically!
                (models / "diffusion_models" / STANDARD).write_bytes(b"dit-v2-changed")
                generate_variant(req_lora, lambda s, p: None, state=state)
                self.assertEqual(load_counts["dit"], 3)
                self.assertFalse(state.last_cache_hits["dit"])

                # Run 5: Low VRAM forces dit.offload() safely before decode!
                free_vram["bytes"] = 4 * 2**30
                generate_variant(req_lora, lambda s, p: None, state=state)
                self.assertGreaterEqual(load_counts["dit_offload"], 1)


class PersistentDaemonQueueIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.root = root
        self.runtime = root / "runtime"
        self.runtime.mkdir()
        self.models, self.engine = root / "models", root / "engine"
        self.scratch = self.runtime / "qwen"
        self.enterContext(patch.dict(os.environ, {
            "H3_WORKBENCH_RUNTIME_DIR": str(self.runtime),
            "H3_WORKBENCH_DATA_DIR": str(root / "data"),
            "H3_COMFY_AUTOSTART": "0",
            "CUDA_VISIBLE_DEVICES": "-1",
            "REFMUSE_IMAGE_BENCHMARK_QUEUE_DIR": str(self.runtime),
            "REFMUSE_IMAGE_BENCHMARK_BUILD": "p0a-cpu-fixture",
            PERSISTENT_ENV: "1",
            IDLE_OFFLOAD_ENV: "120",
        }))
        self.store = ProjectStore(root / "projects")
        self.addCleanup(self.store.close)
        self.leases = GpuLeases(self.runtime / "leases", probe_legacy_comfy=False)
        for group, name in (("diffusion_models", STANDARD), ("text_encoders", ENCODER), ("vae", VAE), ("loras", REALISM)):
            target = self.models / group / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(group.encode())
        for name in (
            "src/platform/runtime/native/engine.py",
            "src/pipelines/pipes/model_loader/qwen_image21/qwen_image21_clip.py",
        ):
            target = self.engine / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()
        sizes = {path.name: path.stat().st_size for path in self.models.glob("*/*")}
        self.enterContext(patch.dict(WEIGHT_BYTES, {name: sizes[name] for name in WEIGHT_BYTES}))

        def sampler(device, process, *, worker_pid):
            def reader(dev, pid):
                return {
                    "exclusive": True, "gpu_sku": "CPU fixture GPU", "driver": "fixture-driver",
                    "vram_total_bytes": 24 << 30, "physical_used_bytes": 8 << 30,
                }
            return bench.MemorySampler(device, process, worker_pid=worker_pid, reader=reader, interval=0.01)

        self.enterContext(patch("native_image_daemon.MemorySampler", side_effect=sampler))
        self.image_driver = NativeImageAdapter(self.store, sys.executable, str(self.engine), str(self.models), self.scratch)
        self.image_driver.worker = ROOT / "tests" / "qwen_cpu_worker.py"
        self.video_driver = Driver(gpu=True)
        self.queue = UnifiedNativeQueue(
            self.runtime / "unified-queue.json",
            drivers={"native-h3-image": self.image_driver, "native-h3-video": self.video_driver},
            leases=self.leases,
            device=lambda: DEVICE,
            poll_interval=0.02,
        )
        self.addCleanup(self.queue.stop)
        self.shapes_id = create_shapes(self.store)["id"]

    def _qwen_request(self, prompt="change the shapes", *, lora_strength=0.6):
        doc = self.store.get(self.shapes_id)
        refs = [node["data"]["assetPath"] for node in doc["canvas"]["nodes"] if node["type"] == "media"]
        req_id = os.urandom(16).hex()
        full_prompt = "Edit <image1>: " + prompt
        generator = next(node for node in doc["canvas"]["nodes"] if node["id"] == "generator")
        generator["data"].update(
            prompt=prompt, seed=0, qwenRefResolution=96,
            imageLora="qwen21Realism" if lora_strength else "none",
            loraStrength=lora_strength if lora_strength else 0.6,
            nativeQwenRun={
                "id": req_id, "seed": 0, "resolution": 96, "references": refs,
                "prompt": full_prompt, "loraStrength": lora_strength,
            },
        )
        self.store.save(doc["id"], doc, doc["revision"])
        graph = {
            "model": {"class_type": "UNETLoader", "inputs": {"unet_name": STANDARD, "weight_dtype": "default"}},
            "text": {"class_type": "CLIPLoader", "inputs": {"clip_name": ENCODER, "type": "qwen_image", "device": "default"}},
            "vae": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        }
        model_ref = ["model", 0]
        if lora_strength:
            graph["realism"] = {
                "class_type": "LoraLoaderModelOnly",
                "inputs": {"model": model_ref, "lora_name": REALISM, "strength_model": lora_strength},
            }
            model_ref = ["realism", 0]
        for name, asset in zip(("source", "makeup", "reference_3"), refs, strict=True):
            graph[name] = {"class_type": "LoadImage", "inputs": {"image": asset}}
        graph["encode"] = {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "clip": ["text", 0], "vae": ["vae", 0], "prompt": full_prompt, "negative_prompt": "",
                "resolution": 96, "images.image_1": ["source", 0], "images.image_2": ["makeup", 0],
                "images.image_3": ["reference_3", 0],
            },
        }
        graph["sample"] = {
            "class_type": "KSampler",
            "inputs": {
                "model": model_ref, "seed": 0, "steps": 40, "cfg": 1, "sampler_name": "euler",
                "scheduler": "simple", "positive": ["encode", 0], "negative": ["encode", 1],
                "latent_image": ["encode", 2], "denoise": 1,
            },
        }
        graph["decode"] = {"class_type": "VAEDecode", "inputs": {"samples": ["sample", 0], "vae": ["vae", 0]}}
        graph["save"] = {"class_type": "SaveImage", "inputs": {"images": ["decode", 0], "filename_prefix": "image/H3_Qwen21Edit"}}
        return {"projectId": doc["id"], "nodeId": "generator", "requestId": req_id, "executor": "native-h3-image", "workflow": graph}

    def _wait_terminal(self, job_id, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.queue.get(job_id)
            if job["status"] in {"done", "error", "cancelled"}:
                return job
            time.sleep(0.025)
        self.fail(f"job {job_id} timed out")

    def test_persistent_daemon_reuses_pid_and_cache_and_skips_progress_json_writes(self):
        self.queue.start()
        j1 = self._wait_terminal(self.queue.enqueue(self._qwen_request("first run"))["id"])
        self.assertEqual(j1["status"], "done", j1)
        pid1 = self.image_driver._daemon.pid
        self.assertIsNotNone(pid1)
        self.assertFalse(self.leases.has_owner(DEVICE))

        # Verify pipe progress avoided writing progress.json (no 40x atomic rename).
        work1 = self.scratch / j1["executionId"]
        self.assertFalse((work1 / "progress.json").exists())
        self.assertTrue((work1 / "timings.jsonl").is_file())
        self.assertTrue((work1 / "artifact.json").is_file())

        # Second consecutive job reuses the exact same daemon PID and hits all in-process caches!
        j2 = self._wait_terminal(self.queue.enqueue(self._qwen_request("second run"))["id"])
        self.assertEqual(j2["status"], "done", j2)
        pid2 = self.image_driver._daemon.pid
        self.assertEqual(pid1, pid2)
        self.assertFalse(self.leases.has_owner(DEVICE))
        work2 = self.scratch / j2["executionId"]
        self.assertFalse((work2 / "progress.json").exists())

        r1 = json.loads((self.runtime / "image-benchmark" / f"{j1['executionId']}.json").read_bytes())
        r2 = json.loads((self.runtime / "image-benchmark" / f"{j2['executionId']}.json").read_bytes())
        self.assertTrue(r1["attempt"]["persistent_worker"])
        self.assertTrue(r2["attempt"]["persistent_worker"])
        self.assertEqual(r1["attempt"]["cache_hits"], {"encoder": False, "dit": False, "vae": False})
        self.assertEqual(r2["attempt"]["cache_hits"], {"encoder": True, "dit": True, "vae": True})
        self.assertTrue(r1["attempt"]["dit_offload_skipped"])
        self.assertTrue(r2["attempt"]["dit_offload_skipped"])
        self.assertEqual(r1["attempt"]["output"]["sha256"], r2["attempt"]["output"]["sha256"])

    def test_idle_timeout_offloads_gpu_models_automatically(self):
        with patch.dict(os.environ, {IDLE_OFFLOAD_ENV: "0.25"}):
            self.queue.start()
            j1 = self._wait_terminal(self.queue.enqueue(self._qwen_request("idle offload test"))["id"])
            self.assertEqual(j1["status"], "done", j1)
            deadline = time.monotonic() + 4.0
            pong = None
            while time.monotonic() < deadline:
                pong = self.image_driver._daemon.ping()
                if pong and not pong["resident"]["gpu_resident"] and pong["resident"]["offload_count"] >= 1:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(pong)
            self.assertFalse(pong["resident"]["gpu_resident"])
            self.assertGreaterEqual(pong["resident"]["offload_count"], 1)
            self.assertGreaterEqual(self.image_driver._daemon.idle_offload_events, 1)

    def test_other_gpu_executor_preempts_and_gracefully_shuts_down_persistent_daemon(self):
        observed_daemon_alive_during_video = []
        orig_video_run = self.video_driver.run

        def video_run(job, grant, cancel, report):
            observed_daemon_alive_during_video.append(self.image_driver._daemon.is_alive())
            return orig_video_run(job, grant, cancel, report)

        self.video_driver.run = video_run
        self.queue.start()

        j_img = self._wait_terminal(self.queue.enqueue(self._qwen_request("before video"))["id"])
        self.assertEqual(j_img["status"], "done", j_img)
        daemon_pid = self.image_driver._daemon.pid
        self.assertIsNotNone(daemon_pid)
        self.assertTrue(psutil.pid_exists(daemon_pid))

        j_vid = self._wait_terminal(self.queue.enqueue({
            "projectId": self.shapes_id,
            "nodeId": "node_video",
            "executor": "native-h3-video",
            "workflow": {"seed": 0},
        })["id"])
        self.assertEqual(j_vid["status"], "done", j_vid)
        self.assertEqual(observed_daemon_alive_during_video, [False])
        self.assertFalse(self.image_driver._daemon.is_alive())
        self.assertFalse(psutil.pid_exists(daemon_pid))
        self.assertFalse(self.leases.has_owner(DEVICE))

    def test_offline_socket_audit_hook_and_stray_stdout_isolation(self):
        # Verify real native_h3_worker --daemon enforces socket.connect + comfy import bans
        # AND isolates stray print() output from the NDJSON protocol pipe.
        probe_worker = self.root / "audit_probe_worker.py"
        probe_worker.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from native_image_daemon import run_daemon_loop\n"
            "def require_local_runtime(event, args):\n"
            "    if event == 'socket.connect':\n"
            "        raise RuntimeError('独立生图进程仅使用本地模型文件。')\n"
            "    if event == 'import' and args[0].split('.', 1)[0] in {'comfy', 'comfy_extras', 'comfy_execution', 'folder_paths', 'nodes'}:\n"
            "        raise ImportError('独立生图进程不能加载 ComfyUI。')\n"
            "sys.addaudithook(require_local_runtime)\n"
            "def execute_job(request, progress, *, state=None):\n"
            "    print('NOISY_THIRD_PARTY_STDOUT_PRINT')\n"
            "    progress('阶段一', 50)\n"
            "    action = request.get('action')\n"
            "    if action == 'socket':\n"
            "        import socket\n"
            "        s = socket.socket()\n"
            "        try:\n"
            "            s.connect(('127.0.0.1', 8188))\n"
            "        finally:\n"
            "            s.close()\n"
            "    if action == 'comfy':\n"
            "        import comfy\n"
            "    return {'ok': True}\n"
            "run_daemon_loop(execute_job)\n",
            encoding="utf-8",
        )
        client = NativeImageDaemonClient(self.runtime / "audit-daemon")
        self.addCleanup(client.shutdown)
        cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(probe_worker)]
        cancel = threading.Event()
        stages = []
        work_ok = self.runtime / "w_ok"
        work_ok.mkdir()
        ok = client.run_job(cmd, work_ok, {"action": "ok"}, None, cancel, lambda s, p: stages.append((s, p)), "Probe", dict(os.environ))
        self.assertTrue(ok)
        self.assertEqual(stages, [("阶段一", 50)])

        work_sock = self.runtime / "w_sock"
        work_sock.mkdir()
        with self.assertRaisesRegex(RuntimeError, "仅使用本地模型文件"):
            client.run_job(cmd, work_sock, {"action": "socket"}, None, cancel, lambda s, p: None, "Probe", dict(os.environ))

        work_comfy = self.runtime / "w_comfy"
        work_comfy.mkdir()
        with self.assertRaisesRegex(RuntimeError, "不能加载 ComfyUI"):
            client.run_job(cmd, work_comfy, {"action": "comfy"}, None, cancel, lambda s, p: None, "Probe", dict(os.environ))

        # Daemon remains healthy and cleanly shuts down!
        pong = client.ping()
        self.assertIsNotNone(pong)
        client.shutdown()
        self.assertFalse(client.is_alive())

    def test_windows_daemon_lazy_import_numpy_no_deadlock(self):
        """Regression test for Windows ReadFile + numpy/OpenBLAS DLL init deadlock."""
        lazy_worker = self.root / "lazy_numpy_daemon_worker.py"
        lazy_worker.write_text(
            "import sys\n"
            "assert 'numpy' not in sys.modules\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from native_image_daemon import run_daemon_loop\n"
            "def execute_job(request, progress, *, state=None):\n"
            "    progress('导入 numpy', 20)\n"
            "    import numpy as np\n"
            "    arr = np.arange(16, dtype=np.float32)\n"
            "    progress('计算完成', 90)\n"
            "    return {'sum': float(arr.sum()), 'tag': request.get('tag')}\n"
            "run_daemon_loop(execute_job)\n",
            encoding="utf-8",
        )
        client = NativeImageDaemonClient(self.runtime / "lazy-numpy-daemon")
        self.addCleanup(client.shutdown)
        cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(lazy_worker)]
        cancel = threading.Event()

        # Run inside a helper thread with strict timeout so a deadlock fails fast instead of hanging.
        errors = []
        stages = []

        def _run_two():
            try:
                for idx in (1, 2):
                    work = self.runtime / f"lazy_np_{idx}"
                    work.mkdir()
                    ok = client.run_job(
                        cmd, work, {"tag": idx}, None, cancel,
                        lambda s, p: stages.append((s, p)), "LazyNumpy", dict(os.environ),
                    )
                    if not ok:
                        errors.append(f"run {idx} returned False")
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=_run_two, daemon=True)
        t.start()
        t.join(timeout=15.0)
        if t.is_alive():
            client.shutdown(timeout=1.0, reason="deadlock_timeout")
            self.fail("Daemon deadlocked while lazily importing numpy with active stdin reader!")
        self.assertEqual(errors, [])
        self.assertIn(("计算完成", 90), stages)
        pong = client.ping(timeout=3.0)
        self.assertIsNotNone(pong)
        client.shutdown()
        self.assertFalse(client.is_alive())


class BenchDryRunTests(unittest.TestCase):
    def test_bench_qwen_p0_dry_run_cpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "bench-out"
            env = {**os.environ, "CUDA_VISIBLE_DEVICES": "-1"}
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "bench_qwen_p0.py"),
                    "--exp", "all",
                    "--dry-run",
                    "--python", str(sys.executable),
                    "--engine", str(ROOT),
                    "--models", str(tmp),
                    "--output-dir", str(out_dir),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            plan = json.loads(proc.stdout)
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["cuda_visible_devices"], "-1")
            recipe = plan["recipe"]
            self.assertEqual((recipe["width"], recipe["height"], recipe["steps"], recipe["seed"], recipe["cfg"]),
                             (512, 672, 40, 0, 1))
            self.assertEqual((recipe["sampler"], recipe["scheduler"]), ("euler", "simple"))
            by_name = {exp["name"]: exp for exp in plan["experiments"]}
            self.assertEqual(set(by_name.keys()), {"exp0", "exp1", "exp2"})
            self.assertEqual(by_name["exp0"]["env"]["REFMUSE_QWEN_PERSISTENT_WORKER"], "0")
            self.assertEqual(by_name["exp0"]["env"]["REFMUSE_QWEN_CONVROT_CACHE_MIB"], "0")
            self.assertEqual(by_name["exp1"]["env"]["REFMUSE_QWEN_PERSISTENT_WORKER"], "1")
            self.assertEqual(by_name["exp1"]["env"]["REFMUSE_QWEN_INT8_CONVROT_FAST"], "0")
            self.assertNotIn("REFMUSE_QWEN_CONVROT_CACHE_MIB", by_name["exp1"]["env"])
            self.assertEqual(by_name["exp2"]["env"]["REFMUSE_QWEN_PERSISTENT_WORKER"], "1")
            self.assertEqual(by_name["exp2"]["env"]["REFMUSE_QWEN_INT8_CONVROT_FAST"], "1")
            self.assertNotIn("REFMUSE_QWEN_CONVROT_CACHE_MIB", by_name["exp2"]["env"])
            self.assertIn("--daemon", by_name["exp1"]["worker_command"])
            self.assertIn("--daemon", by_name["exp2"]["worker_command"])
            self.assertTrue((out_dir / "dry-run-plan.json").is_file())


if __name__ == "__main__":
    unittest.main()
