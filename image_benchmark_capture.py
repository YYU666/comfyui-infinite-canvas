"""Opt-in, per-attempt image instrumentation for isolated native queues."""
from contextlib import contextmanager
from contextvars import ContextVar
import csv
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
import time

from workbench_lifecycle import atomic_write_json


BACKENDS = {"native-h3-image"}
TIMING = ("queue_ms", "worker_ms", "preprocess_ms", "model_load_ms", "sample_ms", "save_verify_ms")
DEVICE = ("physical_id", "gpu_sku", "vram_total_bytes", "driver", "cuda", "torch", "exclusive")
VRAM = ("source", "interval_ms", "samples", "physical_used_bytes", "torch_allocated_bytes", "torch_reserved_bytes")
CHILD_FLAG = "REFMUSE_IMAGE_BENCHMARK_CHILD"
CURRENT = ContextVar("image_benchmark", default=None)
LOG = logging.getLogger(__name__)
INTERVAL = 0.5


def current():
    return CURRENT.get()


def elapsed(start):
    return round((time.perf_counter_ns() - start) / 1_000_000, 3)


def queue_ms(job):
    try:
        queued = datetime.fromisoformat(job.get("benchmarkQueuedAt") or job["createdAt"])
        ended = datetime.fromisoformat(job.get("startedAt") or job["finishedAt"])
        duration = (ended - queued).total_seconds() * 1000
        return round(duration, 3) if duration >= 0 else None
    except (KeyError, TypeError, ValueError):
        return None


def benchmark_root(queue_path):
    queue_path = Path(queue_path)
    value = os.environ.get("REFMUSE_IMAGE_BENCHMARK_QUEUE_DIR")
    if value and Path(value).is_absolute() and Path(value).resolve() == queue_path.resolve().parent:
        path = queue_path.resolve().parent / "image-benchmark"
        if path.resolve() == path:
            return path
    return None


def stat_key(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


@lru_cache(maxsize=24)
def cached_sha256(path, stamp):
    if stat_key(path) != stamp:
        raise ValueError("weight changed before fingerprinting")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if stat_key(path) != stamp:
        raise ValueError("weight changed during fingerprinting")
    return digest


def gpu_csv(device, query):
    if not re.fullmatch(r"gpu-[a-f0-9-]{36}", device):
        raise ValueError("expected a physical NVIDIA GPU UUID")
    out = subprocess.run(["nvidia-smi", "-i", "GPU-" + device[4:], query, "--format=csv,noheader,nounits"],
                         check=True, capture_output=True, text=True, timeout=0.8, stdin=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return list(csv.reader(line for line in out.stdout.splitlines() if line.strip()))


def nvidia_sample(device, pid):
    # No all-GPU fallback. WDDM/driver ambiguity never marks the task exclusive.
    processes = gpu_csv(device, "--query-compute-apps=gpu_uuid,pid")
    pids = set()
    for uuid, process in processes:
        if uuid.strip().lower() != device:
            raise ValueError("compute process returned for another device")
        pids.add(int(process.strip()))
    if pids - {pid}:
        return {"exclusive": False}
    if pid not in pids:
        return None  # The child has not opened a CUDA context yet, or has already released it.
    row, = gpu_csv(device, "--query-gpu=uuid,name,driver_version,memory.total,memory.used")
    uuid, name, driver, total, used = (item.strip() for item in row)
    if uuid.lower() != device:
        raise ValueError("memory reading returned for another device")
    # Require the tracked job to still be the sole compute PID after the memory read.
    check = gpu_csv(device, "--query-compute-apps=gpu_uuid,pid")
    verified = {(u.strip().lower(), int(p.strip())) for u, p in check}
    if verified - {(device, pid)}:
        return {"exclusive": False}
    if not verified:
        return None
    total_bytes, used_bytes = int(total) << 20, int(used) << 20
    if not 0 <= used_bytes <= total_bytes or not name or not driver:
        raise ValueError("invalid device memory reading")
    return {"exclusive": True, "gpu_sku": name, "driver": driver, "vram_total_bytes": total_bytes,
            "physical_used_bytes": used_bytes}


class MemorySampler:
    def __init__(self, device, process, *, worker_pid=None, reader=None, interval=INTERVAL):
        self.device = device
        self.process = process
        self.reader = reader or nvidia_sample
        self.worker_pid = worker_pid or (lambda: process.pid)
        self.interval = interval
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.watch, name="image-vram-sampler", daemon=True)
        self.samples = 0
        self.peak = None
        self.metadata = {}
        self.reason = "no_owned_compute_samples"

    def watch(self):
        last_sample = None
        while not self.stop.is_set() and self.process.poll() is None:
            began = time.monotonic()
            try:
                pid = self.worker_pid()
                reading = self.reader(self.device, pid) if pid is not None else None
                if pid is not None and self.worker_pid() != pid:
                    return
            except (OSError, ValueError, subprocess.SubprocessError):
                if not self.stop.is_set() and self.process.poll() is None:
                    self.reason = "monitor_unavailable"
                return
            if self.stop.is_set() or self.process.poll() is not None:
                return  # Discard a read that crossed the child process boundary.
            if reading is not None:
                if not reading["exclusive"]:
                    self.metadata["exclusive"] = False
                    self.reason = "foreign_compute_detected"
                    return
                metadata = {key: reading[key] for key in ("exclusive", "gpu_sku", "driver", "vram_total_bytes")}
                if self.metadata and self.metadata != metadata:
                    self.reason = "device_metadata_changed"
                    return
                if last_sample is not None and began - last_sample > max(0.1, self.interval * 2):
                    self.reason = "monitor_gap"
                    return
                last_sample = began
                self.metadata = metadata
                self.samples += 1
                self.peak = max(self.peak or 0, reading["physical_used_bytes"])
                self.reason = "ok" if self.samples >= 2 else "insufficient_samples"
            self.stop.wait(max(0, self.interval - (time.monotonic() - began)))

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()


class Capture:
    def __init__(self, job, root):
        self.root = root
        self.job_id = job["id"]
        self.device = dict.fromkeys(DEVICE)
        self.device["physical_id"] = job.get("device")
        self.timing = dict.fromkeys(TIMING)
        self.timing["queue_ms"] = queue_ms(job)
        self.vram = dict.fromkeys(VRAM)
        self.memory_reason = "no_worker"
        self.recipe = None
        self.output = None
        self.worker_id = None
        self.child = {}
        self.weights_ms = None
        self.attempt_wall_ms = None
        self.weights_unchanged = None
        self.weights = {}
        self.build = os.environ.get("REFMUSE_IMAGE_BENCHMARK_BUILD") or None

    @contextmanager
    def activate(self):
        token = CURRENT.set(self)
        started = time.perf_counter_ns()
        try:
            yield
        finally:
            self.attempt_wall_ms = elapsed(started)
            self.timing["worker_ms"] = round(max(0, self.attempt_wall_ms - (self.weights_ms or 0)), 3)
            CURRENT.reset(token)

    def fingerprint(self, weights):
        start = time.perf_counter_ns()
        result = {}
        try:
            for role, path in weights.items():
                try:
                    resolved = path.resolve(strict=True)
                    stamp = stat_key(resolved)
                    result[role] = cached_sha256(resolved, stamp)
                    self.weights[path] = resolved, stamp
                except (OSError, ValueError):
                    result[role] = None
        finally:
            self.weights_ms = elapsed(start)
        return result

    def read_child(self, folder, grant, monitor):
        if monitor is not None:
            self.memory_reason = monitor.reason
            self.device.update(monitor.metadata)
            if monitor.reason == "ok":
                self.vram.update(source="nvidia-smi", interval_ms=monitor.interval * 1000, samples=monitor.samples,
                                 physical_used_bytes=monitor.peak)
            elif self.device["exclusive"] is not False:
                self.device["exclusive"] = None
        try:
            pid = grant.worker_pid()
            if pid is None:
                return
            self.worker_id = f"{folder.name}:{pid}"
            child = json.loads((folder / "benchmark-worker.json").read_bytes())
            if child.get("pid") != pid:
                return
            self.child = child
        except (OSError, ValueError, AttributeError):
            pass

    def finish(self, job):
        if self.timing["queue_ms"] is None:
            self.timing["queue_ms"] = queue_ms(job)
        if self.recipe is not None:
            verified_weights = self.child.get("weights")
            if verified_weights is not None:
                self.recipe["weights"] = verified_weights
            self.recipe["settings"]["compute_dtype"] = self.child.get("compute_dtype")
            if self.child.get("vae_compute_dtype") is not None:
                self.recipe["settings"]["vae_compute_dtype"] = self.child["vae_compute_dtype"]
        phases = self.child.get("timing", {})
        for key in ("preprocess_ms", "model_load_ms", "vision_text_ms", "reference_vae_ms", "sample_ms", "decode_ms"):
            self.timing[key] = phases.get(key)
        save = [value for value in (self.timing["save_verify_ms"], phases.get("save_verify_ms")) if value is not None]
        self.timing["save_verify_ms"] = round(sum(save), 3) if save else None
        self.device.update({key: self.child.get(key) for key in ("torch", "cuda")})
        self.vram.update({key: self.child.get(key) for key in ("torch_allocated_bytes", "torch_reserved_bytes")})
        if self.weights:
            try:
                self.weights_unchanged = all(path.resolve(strict=True) == resolved and stat_key(resolved) == stamp
                                             for path, (resolved, stamp) in self.weights.items())
            except OSError:
                self.weights_unchanged = False
            if not self.weights_unchanged:
                for item in self.recipe["weights"] + self.recipe["loras"]:
                    item["sha256"] = None
        run = job.get("executionId") or f"{self.job_id}-{job.get('queueVersion', 0)}"
        status = job["status"]
        record = {
            "version": 1, "backend": job["backend"], "runner_build": self.build, "device": self.device,
            "recipe": self.recipe, "memory_status": self.memory_reason, "weight_fingerprint_ms": self.weights_ms,
            "weight_files_unchanged": self.weights_unchanged,
            "attempt_wall_ms": self.attempt_wall_ms,
            "generation_ms": phases.get("generation_ms"), "reported_job": self.job_id,
            "attempt": {"receipt_id": run, "worker_instance": self.worker_id, "status": status,
                        "error": None if status == "done" else (job.get("error") or {}).get("message", status),
                        "timing": self.timing, "vram": self.vram, "output": self.output if status == "done" else None,
                        "fidelity": {"status": "unreviewed", "issues": []}},
        }
        if status == "done" and "reference_paths" in self.child:
            record["attempt"]["reference_paths"] = self.child["reference_paths"]
        if "convrot_operand_cache" in self.child:
            record["attempt"]["convrot_operand_cache"] = self.child["convrot_operand_cache"]
        for extra_key in (
            "int8_convrot",
            "persistent_worker",
            "dit_offload_skipped",
            "cache_hits",
            "attention_backend",
            "speed_mode",
            "fused_elementwise",
        ):
            if extra_key in self.child:
                record["attempt"][extra_key] = self.child[extra_key]
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.root / (run + ".json"), record)
        except OSError:
            LOG.exception("could not persist isolated image benchmark receipt")


@contextmanager
def timed_parent(capture, key):
    start = time.perf_counter_ns()
    try:
        yield
    finally:
        if capture:
            capture.timing[key] = elapsed(start)


_CHILD = {"pid": os.getpid(), "timing": {}}
_CHILD_PATH = None


def reset_child(path=None, *, enabled=None):
    """Reset per-attempt child metrics for persistent workers."""
    global _CHILD, _CHILD_PATH
    _CHILD = {"pid": os.getpid(), "timing": {}}
    _CHILD_PATH = Path(path) if path is not None else None
    if enabled is True:
        os.environ[CHILD_FLAG] = "1"
    elif enabled is False:
        os.environ.pop(CHILD_FLAG, None)


def emit_child(**data):
    if os.environ.get(CHILD_FLAG) != "1":
        return
    _CHILD.update(data)
    target = _CHILD_PATH if _CHILD_PATH is not None else Path("benchmark-worker.json")
    try:
        atomic_write_json(target, _CHILD)
    except OSError:
        LOG.exception("could not persist isolated worker measurements")


@contextmanager
def child_phase(key, *, synchronize=None):
    if os.environ.get(CHILD_FLAG) != "1":
        yield
        return
    sync = getattr(getattr(synchronize, "cuda", None), "synchronize", None)
    if sync:
        sync()
    start = time.perf_counter_ns()
    try:
        yield
        if sync:
            sync()
    finally:
        timings = _CHILD["timing"]
        timings[key] = round(timings.get(key, 0) + elapsed(start), 3)
        emit_child()


def child_torch(torch, *, compute_dtype=None, vae_dtype=None):
    if os.environ.get(CHILD_FLAG) != "1":
        return
    data = {"cuda": getattr(getattr(torch, "version", None), "cuda", None), "torch": getattr(torch, "__version__", None)}
    if compute_dtype is not None:
        data["compute_dtype"] = str(compute_dtype)
    if vae_dtype is not None:
        data["vae_compute_dtype"] = str(vae_dtype)
    try:
        if torch.cuda.is_initialized():
            data.update(torch_allocated_bytes=torch.cuda.max_memory_allocated(),
                        torch_reserved_bytes=torch.cuda.max_memory_reserved())
    except (AttributeError, AssertionError, RuntimeError):
        pass
    emit_child(**data)
