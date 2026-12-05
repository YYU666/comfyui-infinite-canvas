"""CPU evidence for the shipped Qwen runner and host-side sampler ownership."""
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

import image_benchmark_capture as bench
from native_h3_image import NativeImageAdapter
from native_qwen_recipe import ENCODER, REALISM, STANDARD, VAE, WEIGHT_BYTES
from gpu_lease import GpuLeases
from project_store import ProjectStore
from unified_native_queue import UnifiedNativeQueue
from test_unified_native_runtime import DEVICE
from test_unified_qwen import create_shapes


def owned_reading(device, pid):
    return {"exclusive": True, "gpu_sku": "CPU fixture GPU", "driver": "fixture-driver",
            "vram_total_bytes": 4096, "physical_used_bytes": 2048 + pid % 23}


class SamplingOwnership(unittest.TestCase):
    def test_idle_does_not_read_and_stop_joins_thread(self):
        readings = []
        process = SimpleNamespace(pid=17, returncode=0)
        process.poll = lambda: process.returncode

        def read(device, pid):
            readings.append((device, pid))
            return owned_reading(device, pid)

        with bench.MemorySampler("assigned", process, reader=read, interval=.005) as idle:
            idle.thread.join(timeout=1)
        self.assertEqual(readings, [])
        process.returncode = None
        with bench.MemorySampler("assigned", process, reader=read, interval=.005) as active:
            deadline = time.monotonic() + 1
            while active.samples < 2 and time.monotonic() < deadline:
                time.sleep(.005)
        self.assertGreaterEqual(active.samples, 2)
        self.assertTrue(all(row == ("assigned", 17) for row in readings))
        self.assertFalse(active.thread.is_alive())
        self.assertTrue(active.stop.is_set())

    def test_inflight_read_is_discarded_if_worker_exits(self):
        process = SimpleNamespace(pid=17, returncode=None)
        process.poll = lambda: process.returncode

        def crossing(device, pid):
            process.returncode = 0
            return owned_reading(device, pid)

        with bench.MemorySampler("assigned", process, reader=crossing, interval=.005) as sampler:
            sampler.thread.join(timeout=1)
        self.assertEqual(sampler.samples, 0)
        self.assertIsNone(sampler.peak)

    def test_probe_does_not_count_neighbor_or_anonymous_board_usage(self):
        device = DEVICE
        responses = [
            ([], None, 1),
            ([(device, "41")], {"exclusive": False}, 1),
        ]
        for rows, expected, calls in responses:
            with self.subTest(rows=rows), patch.object(bench, "gpu_csv", return_value=rows) as query:
                self.assertEqual(bench.nvidia_sample(device, 17), expected)
                self.assertEqual(query.call_count, calls)
        with patch.object(bench, "gpu_csv", side_effect=[
            [(device, "17")],
            [(device, "test gpu", "driver", "200", "100")],
            [(device, "17"), (device, "41")],
        ]):
            self.assertEqual(bench.nvidia_sample(device, 17), {"exclusive": False})

    def test_driver_query_preserves_uuid_and_memory_units(self):
        device = DEVICE
        with patch.object(bench, "gpu_csv", side_effect=[
            [(device, "17")],
            [(device, "test gpu", "driver", "200", "100")],
            [(device, "17")],
        ]) as query:
            result = bench.nvidia_sample(device, 17)
        self.assertTrue(all(call.args[0] == device for call in query.call_args_list))
        self.assertEqual(result["physical_used_bytes"], 100 << 20)


class WorkerCapture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.runtime = root / "runtime"
        self.runtime.mkdir()
        self.models, self.engine = root / "models", root / "engine"
        self.scratch = self.runtime / "qwen"
        self.enterContext(patch.dict(os.environ, {
            "H3_WORKBENCH_RUNTIME_DIR": str(self.runtime),
            "H3_WORKBENCH_DATA_DIR": str(root / "data"),
            "H3_COMFY_AUTOSTART": "0",
            "CUDA_VISIBLE_DEVICES": "-1",
        }))
        for key in ("REFMUSE_IMAGE_BENCHMARK_QUEUE_DIR", "REFMUSE_IMAGE_BENCHMARK_BUILD"):
            os.environ.pop(key, None)
        self.store = ProjectStore(root / "projects")
        self.addCleanup(self.store.close)
        self.leases = GpuLeases(self.runtime / "leases", probe_legacy_comfy=False)

    def configure(self):
        queue = UnifiedNativeQueue(self.runtime / "unified-queue.json", leases=self.leases,
                                   device=lambda: DEVICE, poll_interval=.025)
        self.addCleanup(queue.stop)
        return SimpleNamespace(queue_manager=queue)

    def wait_until(self, predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if (result := predicate()):
                return result
            time.sleep(.025)
        self.fail("test timed out")

    def terminal(self, server, job_id):
        def get():
            job = server.queue_manager.get(job_id)
            return job if job["status"] in {"done", "error", "cancelled"} else None
        return self.wait_until(get)

    def open_queue(self, *, reader=owned_reading, enabled=True):
        if enabled:
            self.enterContext(patch.dict(os.environ, {"REFMUSE_IMAGE_BENCHMARK_QUEUE_DIR": str(self.runtime),
                                                       "REFMUSE_IMAGE_BENCHMARK_BUILD": "cpu-fixture-only"}))
        self.monitors = []

        def sampler(device, process, *, worker_pid):
            monitor = bench.MemorySampler(device, process, worker_pid=worker_pid, reader=reader, interval=.012)
            self.monitors.append(monitor)
            return monitor

        self.enterContext(patch("native_worker_process.MemorySampler", side_effect=sampler))
        server = self.configure()
        self.queue = server.queue_manager

    def qwen_driver(self):
        for group, name in (("diffusion_models", STANDARD), ("text_encoders", ENCODER), ("vae", VAE), ("loras", REALISM)):
            target = self.models / group / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(group.encode())
        for name in ("src/platform/runtime/native/engine.py",
                     "src/pipelines/pipes/model_loader/qwen_image21/qwen_image21_clip.py"):
            target = self.engine / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()
        sizes = dict((path.name, path.stat().st_size) for path in self.models.glob("*/*"))
        self.enterContext(patch.dict(WEIGHT_BYTES, {name: sizes[name] for name in WEIGHT_BYTES}))
        driver = NativeImageAdapter(self.store, sys.executable, str(self.engine), str(self.models), self.runtime / "qwen")
        driver.worker = Path(__file__).resolve().parent / "tests/qwen_cpu_worker.py"
        self.queue.drivers[driver.backend_id] = driver

    def qwen_request(self, prompt):
        if not hasattr(self, "shapes_id"):
            self.shapes_id = create_shapes(self.store)["id"]
        doc = self.store.get(self.shapes_id)
        refs = [node["data"]["assetPath"] for node in doc["canvas"]["nodes"] if node["type"] == "media"]
        request = os.urandom(16).hex()
        full_prompt = "Edit <image1>: " + prompt
        generator = next(node for node in doc["canvas"]["nodes"] if node["id"] == "generator")
        generator["data"].update(prompt=prompt, seed=0, qwenRefResolution=96, imageLora="qwen21Realism", loraStrength=.6,
                                 nativeQwenRun={"id": request, "seed": 0, "resolution": 96, "references": refs,
                                                "prompt": full_prompt, "loraStrength": .6})
        self.store.save(doc["id"], doc, doc["revision"])
        graph = {}

        def add(key, kind, **inputs):
            graph[key] = {"class_type": kind, "inputs": inputs}

        add("model", "UNETLoader", unet_name=STANDARD, weight_dtype="default")
        add("text", "CLIPLoader", clip_name=ENCODER, type="qwen_image", device="default")
        add("vae", "VAELoader", vae_name=VAE)
        add("realism", "LoraLoaderModelOnly", model=["model", 0], lora_name=REALISM, strength_model=.6)
        for name, asset in zip(("source", "makeup", "reference_3"), refs, strict=True):
            add(name, "LoadImage", image=asset)
        add("encode", "TextEncodeQwenImage21", clip=["text", 0], vae=["vae", 0], prompt=full_prompt,
            negative_prompt="", resolution=96, **dict(zip(("images.image_1", "images.image_2", "images.image_3"),
                                                          (["source", 0], ["makeup", 0], ["reference_3", 0]))))
        add("sample", "KSampler", model=["realism", 0], seed=0, steps=40, cfg=1, sampler_name="euler",
            scheduler="simple", positive=["encode", 0], negative=["encode", 1], latent_image=["encode", 2], denoise=1)
        add("decode", "VAEDecode", samples=["sample", 0], vae=["vae", 0])
        add("save", "SaveImage", images=["decode", 0], filename_prefix="image/H3_Qwen21Edit")
        return {"projectId": doc["id"], "nodeId": "generator", "requestId": request, "executor": "native-h3-image", "workflow": graph}

    def read(self, job, *, name):
        run = job.get("executionId") or job["id"] + "-" + str(job.get("queueVersion", 0))
        path = self.runtime / "image-benchmark" / (run + ".json")
        self.wait_until(path.is_file)
        receipt = json.loads(path.read_bytes())
        self.assertEqual(receipt["attempt"]["status"], job["status"])
        self.assertEqual(receipt["reported_job"], job["id"])
        self.assertEqual(receipt["attempt"]["receipt_id"], run)
        evidence_root = os.environ.get("IMAGE_BENCHMARK_TEST_EVIDENCE")
        if evidence_root:
            target = Path(evidence_root)
            target.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target / (name + ".json"))
            if job.get("executionId"):
                for worker_dir in (self.scratch, self.runtime / "qwen"):
                    candidate = worker_dir / job["executionId"] / "benchmark-worker.json"
                    if candidate.is_file():
                        shutil.copyfile(candidate, target / (name + "-worker.json"))

        return receipt

    def test_qwen_first_and_consecutive_capture_same_recipe_with_actual_child_ids(self):
        self.open_queue()
        self.qwen_driver()
        request = self.qwen_request("change the shapes")
        first_queued = self.queue.enqueue(request)
        self.assertEqual(self.monitors, [])
        self.assertFalse((self.runtime / "image-benchmark").exists())
        self.queue.start()
        initial = self.read(self.terminal(SimpleNamespace(queue_manager=self.queue), first_queued["id"]), name="qwen-first")
        second = self.qwen_request("change the shapes")
        later = self.read(self.terminal(SimpleNamespace(queue_manager=self.queue), self.queue.enqueue(second)["id"]),
                          name="qwen-consecutive")
        for receipt in (initial, later):
            self.assertEqual(receipt["attempt"]["status"], "done")
            self.assertTrue(receipt["attempt"]["output"]["verified"])
            self.assertEqual(receipt["recipe"]["settings"]["seed"], 0)
            self.assertEqual(receipt["recipe"]["settings"]["steps"], 40)
            self.assertEqual(receipt["recipe"]["loras"], [{"sha256": sha256(b"loras").hexdigest(),
                                                         "model_strength": .6, "text_strength": 0}])
            self.assertTrue(receipt["weight_files_unchanged"])
            self.assertIsNotNone(receipt["generation_ms"], receipt)
            self.assertGreater(receipt["generation_ms"], 0)
            self.assertEqual(receipt["memory_status"], "ok")
            self.assertEqual(receipt["attempt"]["vram"]["torch_allocated_bytes"], 1100)
            for key in ("worker_ms", "sample_ms", "save_verify_ms"):
                self.assertGreater(receipt["attempt"]["timing"][key], 0)
        self.assertEqual(initial["recipe"], later["recipe"])
        self.assertNotEqual(initial["attempt"]["worker_instance"], later["attempt"]["worker_instance"])
        self.assertTrue(all(not monitor.thread.is_alive() for monitor in self.monitors))

    def test_paint_mask_roundtrip_through_cpu_fixture_and_output_receipt(self):
        self.open_queue(enabled=False)
        self.qwen_driver()
        request = self.qwen_request("change the shapes")
        project = request["projectId"]
        mask = Image.new("L", (96, 96))
        mask.paste(255, (48, 0, 96, 96))
        encoded = io.BytesIO()
        mask.save(encoded, format="PNG")
        encoded.seek(0)
        asset = self.store.put_asset(project, "mask.png", encoded, "image/png")["asset"]["path"]
        doc = self.store.get(project)
        artwork, *_, target = doc["canvas"]["nodes"]
        artwork["type"] = "paint"
        artwork["data"]["localMask"] = {"assetPath": asset}
        target["data"]["nativeQwenRun"]["maskAsset"] = asset
        doc["canvas"]["edges"].append(dict(id="mask", source=artwork["id"], sourceHandle="mask",
                                          target=target["id"], targetHandle="mask"))
        self.store.save(project, doc, doc["revision"])
        request["workflow"]["paintMask"] = {"asset": asset}
        queued = self.queue.enqueue(request)
        self.queue.start()
        job = self.terminal(SimpleNamespace(queue_manager=self.queue), queued["id"])
        self.assertEqual(job["status"], "done", job)
        folder = self.store.native_output_folder(project)
        path = folder / ("H3_Image_" + job["executionId"] + ".png")
        with Image.open(path) as image:
            self.assertEqual(image.getpixel((0, 0)), (255, 0, 0, 255))
            self.assertEqual(image.getpixel((95, 0)), (32, 76, 119, 255))
        receipt = json.loads(path.with_suffix(".png.receipt.json").read_bytes())
        self.assertEqual(receipt["paintMask"], {"asset": asset, "sha256": Path(asset).stem})
        self.assertEqual(receipt["outputSha256"], sha256(path.read_bytes()).hexdigest())

    def test_qwen_unknown_monitor_is_reported_as_missing(self):
        def unavailable(device, pid):
            raise OSError("CPU fixture has no monitor")

        self.open_queue(reader=unavailable)
        self.qwen_driver()
        self.queue.start()
        job = self.queue.enqueue(self.qwen_request("change the shapes"))
        receipt = self.read(self.terminal(SimpleNamespace(queue_manager=self.queue), job["id"]),
                            name="qwen-no-monitor")
        self.assertEqual(receipt["attempt"]["status"], "done")
        self.assertIsNone(receipt["attempt"]["vram"]["physical_used_bytes"])
        self.assertEqual(receipt["memory_status"], "monitor_unavailable")
        self.assertTrue(receipt["attempt"]["output"]["verified"])
        self.assertTrue(all(not monitor.thread.is_alive() for monitor in self.monitors))
        self.assertFalse(self.leases.has_owner(DEVICE))

    def test_qwen_failure_and_forced_cancel_keep_owned_partial_diagnostics(self):
        self.open_queue()
        self.qwen_driver()
        self.queue.start()
        server = SimpleNamespace(queue_manager=self.queue)
        for prompt, status, name in (("intentional failure", "error", "qwen-failed"),
                                     ("hold until cancel", "cancelled", "qwen-cancelled")):
            job = self.queue.enqueue(self.qwen_request(prompt))
            if status == "cancelled":
                scratch = self.runtime / "qwen"
                self.wait_until(lambda: (scratch / str(self.queue.get(job["id"]).get("executionId")) / "sample-call.json").is_file())
                self.queue.cancel(job["id"])
            terminal = self.terminal(server, job["id"])
            receipt = self.read(terminal, name=name)
            self.assertEqual(terminal["status"], status)
            self.assertIsNone(receipt["attempt"]["output"])
            self.assertTrue(receipt["attempt"]["error"])
            self.assertIsNotNone(receipt["attempt"]["worker_instance"])
            self.assertGreater(receipt["attempt"]["timing"]["model_load_ms"], 0)
            self.assertFalse(self.leases.has_owner(DEVICE))
        self.assertTrue(all(not monitor.thread.is_alive() for monitor in self.monitors))

    def test_queued_cancel_does_not_create_a_monitor(self):
        self.open_queue()
        self.qwen_driver()
        job = self.queue.enqueue(self.qwen_request("change the shapes"))
        cancelled = self.queue.cancel(job["id"])
        result = self.read(cancelled, name="qwen-queued-cancelled")
        self.assertEqual(result["memory_status"], "no_worker")
        self.assertIsNone(result["attempt"]["worker_instance"])
        self.assertIsNone(result["attempt"]["timing"]["worker_ms"])
        self.assertEqual(self.monitors, [])

    def test_default_queue_has_no_diagnostic_side_effects(self):
        self.open_queue(enabled=False)
        self.queue.start()
        self.qwen_driver()
        job = self.queue.enqueue(self.qwen_request("change the shapes"))
        result = self.terminal(SimpleNamespace(queue_manager=self.queue), job["id"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(self.monitors, [])
        self.assertFalse((self.runtime / "image-benchmark").exists())
        self.assertFalse(list(self.scratch.rglob("benchmark-worker.json")))


if __name__ == "__main__":
    unittest.main()
