"""Stdio NDJSON persistent worker protocol and supervisor for offline native image generation.

Uses only parent/child stdin/stdout pipes (zero sockets) so it remains 100% compatible
with native_h3_worker's sys.addaudithook(socket.connect) offline sandbox.
"""
from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import uuid

import psutil

from image_benchmark_capture import CHILD_FLAG, MemorySampler, current as benchmark_capture, reset_child
from workbench_lifecycle import atomic_write_json

PERSISTENT_ENV = "REFMUSE_QWEN_PERSISTENT_WORKER"
IDLE_OFFLOAD_ENV = "REFMUSE_QWEN_IDLE_OFFLOAD_SECONDS"
DEFAULT_IDLE_OFFLOAD_SECONDS = 120.0
PROTO_PREFIX = "@@REFMUSE_IPC@@ "
FORWARDED_JOB_ENV_KEYS = (
    "REFMUSE_QWEN_CONVROT_CACHE_MIB",
    "REFMUSE_QWEN_INT8_CONVROT_FAST",
    "REFMUSE_QWEN_INT8_CONVROT_TRITON",
    "REFMUSE_QWEN_ATTENTION_BACKEND",
    "REFMUSE_QWEN_SAGE_ATTENTION",
    "REFMUSE_QWEN_FUSED_ELEMENTWISE",
    "REFMUSE_QWEN_SPEED_MODE",
    "REFMUSE_QWEN_FBCACHE_THRESHOLD",
    "REFMUSE_QWEN_FBCACHE_WARMUP",
    "REFMUSE_QWEN_FBCACHE_MAX_SKIP",
    "REFMUSE_QWEN_KEEP_DIT_ON_DECODE",
    "REFMUSE_QWEN_CACHE_ENCODER",
    "TRITON_CACHE_DIR",
    CHILD_FLAG,
)


def _set_binary_mode_win32(fd) -> bool:
    """Explicitly put a real Win32 file descriptor into O_BINARY mode."""
    if sys.platform != "win32" or not isinstance(fd, int) or isinstance(fd, bool) or fd < 0:
        return False
    o_binary = getattr(os, "O_BINARY", None)
    if o_binary is None:
        return False
    try:
        import msvcrt

        msvcrt.setmode(fd, o_binary)
        return True
    except (OSError, ValueError, AttributeError, ImportError):
        return False


def persistent_worker_enabled(env=None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(PERSISTENT_ENV, "")).strip() == "1"


def idle_offload_seconds(env=None) -> float:
    source = os.environ if env is None else env
    raw = str(source.get(IDLE_OFFLOAD_ENV, "")).strip()
    if not raw:
        return DEFAULT_IDLE_OFFLOAD_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_IDLE_OFFLOAD_SECONDS
    return max(0.0, value)


def format_frame(payload: dict) -> str:
    return PROTO_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"


def parse_frame(line: str) -> dict | None:
    if not line.startswith(PROTO_PREFIX):
        return None
    raw = line[len(PROTO_PREFIX):].strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def open_protocol_channel():
    """Reserve OS fd 1 for NDJSON protocol frames and route stdout prints to stderr."""
    sys.stdout.flush()
    sys.stderr.flush()
    proto_fd = os.dup(1)
    _set_binary_mode_win32(proto_fd)
    os.dup2(2, 1)
    proto_out = os.fdopen(proto_fd, "w", encoding="utf-8", newline="\n", buffering=1)
    sys.stdout = sys.stderr
    return proto_out


def _write_frame(stream, lock, payload: dict) -> None:
    line = format_frame(payload)
    with lock:
        stream.write(line)
        stream.flush()


def _kill_process_tree(process: subprocess.Popen, *, timeout: float = 5.0) -> None:
    try:
        children = psutil.Process(process.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        children = []
    try:
        for child in reversed(children):
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        _, remaining = psutil.wait_procs(children, timeout=timeout)
        if remaining:
            raise RuntimeError("常驻图像 Worker 的辅助进程未在期限内退出。")
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass


def _iter_daemon_lines(inp, *, poll_interval: float = 0.01):
    """Yield NDJSON lines from inp without blocking Windows ReadFile during DLL loads.

    On Windows, a background thread blocked in synchronous ReadFile on an anonymous
    stdin pipe can deadlock with main-thread DLL initialization (e.g. numpy/OpenBLAS).
    Polling the OS pipe with PeekNamedPipe avoids holding a blocked ReadFile call.
    """
    if sys.platform == "win32" and hasattr(inp, "fileno"):
        try:
            fd = inp.fileno()
        except (OSError, ValueError):
            fd = None
        if fd is not None:
            is_pipe = False
            ok = 0
            try:
                import ctypes
                from ctypes import wintypes
                import msvcrt

                handle = msvcrt.get_osfhandle(fd)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                peek = kernel32.PeekNamedPipe
                peek.argtypes = [
                    wintypes.HANDLE,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                    ctypes.POINTER(wintypes.DWORD),
                    ctypes.POINTER(wintypes.DWORD),
                    ctypes.POINTER(wintypes.DWORD),
                ]
                peek.restype = wintypes.BOOL

                avail = wintypes.DWORD(0)
                ok = peek(wintypes.HANDLE(handle), None, 0, None, ctypes.byref(avail), None)
                err = ctypes.get_last_error() if not ok else 0
                # ERROR_BROKEN_PIPE (109) / ERROR_PIPE_NOT_CONNECTED (233) indicate a valid pipe at EOF.
                is_pipe = bool(ok) or err in (109, 233)
            except Exception:
                is_pipe = False

            if is_pipe:
                _set_binary_mode_win32(fd)
                if not ok:
                    return
                buf = bytearray()
                while True:
                    avail = wintypes.DWORD(0)
                    ok = peek(wintypes.HANDLE(handle), None, 0, None, ctypes.byref(avail), None)
                    if not ok:
                        if buf:
                            yield buf.decode("utf-8", errors="replace")
                        return
                    if avail.value == 0:
                        time.sleep(poll_interval)
                        continue
                    try:
                        chunk = os.read(fd, min(int(avail.value), 65536))
                    except OSError:
                        if buf:
                            yield buf.decode("utf-8", errors="replace")
                        return
                    if not chunk:
                        if buf:
                            yield buf.decode("utf-8", errors="replace")
                        return
                    buf.extend(chunk)
                    while True:
                        nl = buf.find(b"\n")
                        if nl < 0:
                            break
                        line_bytes = bytes(buf[:nl + 1])
                        del buf[:nl + 1]
                        yield line_bytes.decode("utf-8", errors="replace")

    for raw in inp:
        yield raw


def run_daemon_loop(
    execute_job,
    *,
    state=None,
    idle_timeout: float | None = None,
    proto_out=None,
    cmd_in=None,
    lease_adopter=None,
    lease_relinquisher=None,
):
    """Worker-side persistent NDJSON event loop."""
    out = proto_out if proto_out is not None else open_protocol_channel()
    inp = cmd_in if cmd_in is not None else sys.stdin
    write_lock = threading.Lock()
    cmd_queue: queue.Queue = queue.Queue()
    cancel_lock = threading.Lock()
    active_cancel: dict[str, object] = {"id": None, "event": None}
    timeout = idle_offload_seconds() if idle_timeout is None else max(0.0, float(idle_timeout))
    home_cwd = os.getcwd()

    def _emit(payload: dict) -> None:
        _write_frame(out, write_lock, payload)

    def _reader() -> None:
        try:
            for raw in _iter_daemon_lines(inp):
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("op") == "cancel":
                    with cancel_lock:
                        ev = active_cancel.get("event")
                        req_id = active_cancel.get("id")
                        if ev is not None and (msg.get("id") is None or msg.get("id") == req_id):
                            ev.set()
                    continue
                cmd_queue.put(msg)
        finally:
            cmd_queue.put({"op": "shutdown", "reason": "eof"})

    reader = threading.Thread(target=_reader, name="native-image-daemon-stdin", daemon=True)
    reader.start()
    _emit({"op": "ready", "pid": os.getpid(), "idle_offload_seconds": timeout})

    def _state_summary():
        if state is not None and hasattr(state, "summary"):
            return state.summary()
        return {"gpu_resident": False}

    def _is_gpu_resident():
        if state is not None and hasattr(state, "is_gpu_resident"):
            return bool(state.is_gpu_resident())
        return False

    def _offload_gpu():
        if state is not None and hasattr(state, "offload_gpu"):
            return bool(state.offload_gpu())
        return False

    def _clear_all():
        if state is not None and hasattr(state, "clear_all"):
            state.clear_all()
        else:
            _offload_gpu()

    last_active = time.monotonic()

    while True:
        if timeout > 0 and _is_gpu_resident():
            wait_timeout = max(0.0, (last_active + timeout) - time.monotonic())
        else:
            wait_timeout = None
        try:
            msg = cmd_queue.get(timeout=wait_timeout)
        except queue.Empty:
            if _offload_gpu():
                _emit({"op": "idle_offloaded", "pid": os.getpid(), "resident": _state_summary()})
            continue

        op = msg.get("op")
        req_id = msg.get("id")

        if op == "ping":
            if timeout > 0 and _is_gpu_resident() and (time.monotonic() - last_active) >= timeout:
                if _offload_gpu():
                    _emit({"op": "idle_offloaded", "pid": os.getpid(), "resident": _state_summary()})
            _emit({"op": "pong", "id": req_id, "pid": os.getpid(), "resident": _state_summary()})
            continue

        if op == "release":
            cleared = _offload_gpu()
            _emit({"op": "released", "id": req_id, "pid": os.getpid(),
                   "vram_cleared": cleared, "resident": _state_summary()})
            continue

        if op == "shutdown":
            _clear_all()
            _emit({"op": "bye", "id": req_id, "pid": os.getpid(), "reason": msg.get("reason", "requested")})
            return

        if op != "run":
            _emit({"op": "error", "id": req_id, "error": f"unknown op: {op}"})
            continue

        work = Path(msg["work"])
        request = msg["request"]
        lease = msg.get("lease")
        job_env = msg.get("env") or {}
        benchmark_child = bool(msg.get("benchmark_child"))
        cancel_event = threading.Event()
        with cancel_lock:
            active_cancel["id"] = req_id
            active_cancel["event"] = cancel_event

        saved_env = {key: os.environ.get(key) for key in FORWARDED_JOB_ENV_KEYS}
        adopted = False
        ok = False
        cancelled = False
        err_msg = None
        cache_info = {}
        lease_relinquish_failed = False
        lease_relinquish_error = None
        try:
            for key in FORWARDED_JOB_ENV_KEYS:
                if key in job_env and job_env[key] is not None:
                    os.environ[key] = str(job_env[key])
                elif key != CHILD_FLAG:
                    os.environ.pop(key, None)

            if lease_adopter is not None:
                if not lease_adopter(lease):
                    raise RuntimeError("常驻 Qwen Worker 缺少队列发放的 GPU 租约。")
                adopted = True

            os.chdir(work)
            reset_child(work / "benchmark-worker.json", enabled=benchmark_child)

            def progress(stage, percent):
                if cancel_event.is_set() or (work / "cancel.requested").exists():
                    raise RuntimeError("Qwen 作业已取消。")
                with (work / "timings.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps({
                        "stage": stage, "percent": percent, "time": time.time(),
                        "monotonic": time.perf_counter(), "pid": os.getpid(),
                    }) + "\n")
                _emit({"op": "progress", "id": req_id, "stage": str(stage)[:160], "percent": int(percent)})

            result = execute_job(request, progress, state=state)
            if isinstance(result, dict):
                cache_info = result
            ok = True
        except Exception as exc:
            err_msg = str(exc)[:1000]
            cancelled = bool(cancel_event.is_set() or (work / "cancel.requested").exists())
            try:
                atomic_write_json(work / "error.json", {"message": err_msg})
            except OSError:
                pass
        finally:
            try:
                os.chdir(home_cwd)
            except OSError:
                pass
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            with cancel_lock:
                active_cancel["id"] = None
                active_cancel["event"] = None
            if adopted and lease_relinquisher is not None:
                try:
                    relinquished = lease_relinquisher(lease)
                    if not relinquished:
                        lease_relinquish_failed = True
                        lease_relinquish_error = "relinquish_worker_lease returned False"
                except Exception as exc:
                    lease_relinquish_failed = True
                    lease_relinquish_error = f"{type(exc).__name__}: {exc}"[:400]

        last_active = time.monotonic()
        _emit({
            "op": "result",
            "id": req_id,
            "ok": ok,
            "cancelled": cancelled,
            "error": err_msg,
            "pid": os.getpid(),
            "cache": cache_info,
            "resident": _state_summary(),
            "lease_relinquish_failed": lease_relinquish_failed,
            "lease_relinquish_error": lease_relinquish_error,
        })


class _ActiveJobProcess:
    """Adapter for MemorySampler so sampling tracks one job instead of daemon lifetime."""

    def __init__(self, process: subprocess.Popen):
        self._process = process
        self.pid = process.pid
        self._finished = False

    def mark_finished(self) -> None:
        self._finished = True

    def poll(self):
        if self._finished:
            return 0
        return self._process.poll()


class NativeImageDaemonClient:
    """Parent-side supervisor for one persistent offline native image worker."""

    def __init__(self, log_root: Path):
        self.log_root = Path(log_root)
        self._lock = threading.RLock()
        self._proc_lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._process: subprocess.Popen | None = None
        self._command: tuple[str, ...] | None = None
        self._device: str | None = None
        self._events: queue.Queue = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._log_handle = None
        self._last_resident: dict = {}
        self.idle_offload_events: int = 0

    @property
    def pid(self) -> int | None:
        with self._proc_lock:
            proc = self._process
        if proc is not None and proc.poll() is None:
            return proc.pid
        return None

    @property
    def device(self) -> str | None:
        with self._proc_lock:
            proc = self._process
            dev = self._device
        if proc is not None and proc.poll() is None:
            return dev
        return None

    def is_alive(self) -> bool:
        return self.pid is not None

    def _drain_events(self) -> None:
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                return

    def _start_locked(self, command: list[str], device: str | None, env: dict) -> None:
        daemon_cmd = tuple(command) + ("--daemon",)
        with self._proc_lock:
            proc, current_command, current_device = self._process, self._command, self._device
        if (proc is not None and proc.poll() is None
                and current_command == daemon_cmd and current_device == device):
            return
        if proc is not None:
            self._shutdown_locked(deadline=time.monotonic() + 5.0, reason="reconfigure")

        self.log_root.mkdir(parents=True, exist_ok=True)
        log_path = self.log_root / f"daemon-{uuid.uuid4().hex[:12]}.log"
        log_handle = log_path.open("ab")

        child_env = {**env, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
        if device:
            child_env["CUDA_VISIBLE_DEVICES"] = "GPU-" + device[4:]
        child_env.pop("H3_LOCAL_WORKER_GPU_LEASE", None)
        child_env.pop("REFMUSE_QWEN_CONVROT_CACHE_MIB", None)

        self._drain_events()
        proc = subprocess.Popen(
            list(daemon_cmd),
            cwd=self.log_root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log_handle,
            env=child_env,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with self._proc_lock:
            self._process = proc
            self._command = daemon_cmd
            self._device = device
            self._log_handle = log_handle
        events = self._events

        def _stdout_reader():
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    frame = parse_frame(line)
                    if frame is not None:
                        if frame.get("op") == "idle_offloaded":
                            self.idle_offload_events += 1
                            self._last_resident = frame.get("resident") or {}
                        events.put(frame)
                    else:
                        try:
                            log_handle.write(line.encode("utf-8", errors="replace"))
                            log_handle.flush()
                        except OSError:
                            pass
            finally:
                events.put({"op": "eof", "returncode": proc.poll()})

        self._reader_thread = threading.Thread(target=_stdout_reader, name="native-image-daemon-stdout", daemon=True)
        self._reader_thread.start()

        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                event = events.get(timeout=min(0.2, remaining))
            except queue.Empty:
                if proc.poll() is not None:
                    self._cleanup_dead_locked(deadline=deadline)
                    raise RuntimeError(f"常驻 Qwen Worker 启动失败（退出码 {proc.returncode}）。")
                continue
            if event.get("op") == "ready":
                return
            if event.get("op") == "eof":
                timeout = min(2.0, max(0.0, deadline - time.monotonic()))
                code = proc.wait(timeout=timeout) if proc.poll() is None else proc.returncode
                self._cleanup_dead_locked(deadline=deadline)
                raise RuntimeError(f"常驻 Qwen Worker 启动即退出（退出码 {code}）。")

        self._kill_locked(deadline=deadline)
        raise RuntimeError("常驻 Qwen Worker 启动超时。")

    def _send_locked(self, payload: dict) -> None:
        with self._proc_lock:
            proc = self._process
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise RuntimeError("常驻 Qwen Worker 进程不可用。")
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"向常驻 Qwen Worker 写入指令失败：{exc}") from exc

    def _cleanup_dead_locked(self, *, deadline: float | None = None) -> None:
        with self._proc_lock:
            proc = self._process
            reader_thread = self._reader_thread
            log_handle = self._log_handle
            self._process = None
            self._command = None
            self._device = None
            self._reader_thread = None
            self._log_handle = None
        if proc is not None:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if reader_thread is not None and reader_thread.is_alive():
            timeout = 2.0 if deadline is None else min(2.0, max(0.0, deadline - time.monotonic()))
            if timeout > 0:
                reader_thread.join(timeout=timeout)
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass

    def _kill_locked(self, *, timeout: float = 5.0, deadline: float | None = None) -> None:
        if deadline is None:
            deadline = time.monotonic() + timeout
        with self._proc_lock:
            proc = self._process
        if proc is not None:
            _kill_process_tree(proc, timeout=min(timeout, max(0.0, deadline - time.monotonic())))
        self._cleanup_dead_locked(deadline=deadline)

    @staticmethod
    def _reconcile_worker_lease(grant) -> bool:
        if grant is None:
            return True
        manager = getattr(grant, "manager", None)
        reconcile = getattr(manager, "reconcile_worker_release", None)
        if callable(reconcile):
            return bool(reconcile(grant.device, grant.owner, token=grant.token))
        return True

    def _force_kill_and_reconcile_lease(self, grant, *, timeout: float = 5.0) -> bool:
        self._kill_locked(timeout=timeout)
        return self._reconcile_worker_lease(grant)

    def _wait_reply_locked(self, expected_op: str, req_id: str, timeout: float) -> dict | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.02, deadline - time.monotonic())
            try:
                event = self._events.get(timeout=min(0.1, remaining))
            except queue.Empty:
                with self._proc_lock:
                    proc = self._process
                if proc is None or proc.poll() is not None:
                    return None
                continue
            if event.get("op") == expected_op and event.get("id") == req_id:
                return event
            if event.get("op") == "eof":
                return None
        return None

    def ping(self, *, timeout: float = 5.0) -> dict | None:
        with self._lock:
            if not self.is_alive():
                return None
            req_id = uuid.uuid4().hex
            self._send_locked({"op": "ping", "id": req_id})
            reply = self._wait_reply_locked("pong", req_id, timeout)
            if reply is not None:
                self._last_resident = reply.get("resident") or {}
            return reply

    def release(self, *, timeout: float = 5.0) -> bool:
        """Ask the resident worker to offload GPU models without exiting."""
        lock_wait = max(0.05, float(timeout))
        deadline = time.monotonic() + lock_wait
        if not self._lock.acquire(timeout=lock_wait):
            return False
        try:
            if not self.is_alive():
                self._cleanup_dead_locked(deadline=deadline)
                return True
            req_id = uuid.uuid4().hex
            try:
                self._send_locked({"op": "release", "id": req_id})
                reply = self._wait_reply_locked("released", req_id, max(0.0, deadline - time.monotonic()))
            except RuntimeError:
                reply = None
            if reply is not None:
                self._last_resident = reply.get("resident") or {}
                return True
            self._kill_locked(deadline=deadline)
            return False
        finally:
            self._lock.release()

    def _shutdown_locked(self, *, deadline: float, reason: str = "requested") -> None:
        with self._proc_lock:
            proc = self._process
        if proc is None:
            return
        if proc.poll() is None:
            req_id = uuid.uuid4().hex
            try:
                self._send_locked({"op": "shutdown", "id": req_id, "reason": reason})
                self._wait_reply_locked("bye", req_id, min(3.0, max(0.0, deadline - time.monotonic())))
            except RuntimeError:
                pass
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc, timeout=min(5.0, max(0.0, deadline - time.monotonic())))
        self._cleanup_dead_locked(deadline=deadline)

    def shutdown(self, *, timeout: float = 5.0, reason: str = "requested") -> None:
        """Shut down the resident daemon within a bounded timeout even if run_job holds _lock."""
        budget = max(0.05, float(timeout))
        deadline = time.monotonic() + budget
        self._shutdown_event.set()
        lock_wait = min(max(0.05, budget * 0.4), 1.0)
        if self._lock.acquire(timeout=lock_wait):
            try:
                self._shutdown_locked(deadline=deadline, reason=reason)
                return
            finally:
                self._lock.release()

        # Fallback path when run_job is wedged holding self._lock: force-kill the process tree
        # without waiting indefinitely for self._lock, then release handles/state safely.
        with self._proc_lock:
            proc = self._process
        if proc is not None and proc.poll() is None:
            try:
                _kill_process_tree(proc, timeout=max(0.0, deadline - time.monotonic()))
            except RuntimeError:
                try:
                    proc.kill()
                except OSError:
                    pass
        remaining = min(0.25, max(0.0, deadline - time.monotonic()))
        if self._lock.acquire(timeout=remaining):
            try:
                self._cleanup_dead_locked(deadline=deadline)
            finally:
                self._lock.release()
        else:
            self._cleanup_dead_locked(deadline=deadline)

    def run_job(self, command: list[str], folder: Path, request: dict, grant, cancel, report, label: str, env: dict) -> bool:
        if cancel.is_set():
            return False
        with self._lock:
            self._shutdown_event.clear()
            self._start_locked(command, grant.device if grant is not None else None, env)
            req_id = uuid.uuid4().hex
            capture = benchmark_capture()
            job_env = {key: env.get(key) for key in FORWARDED_JOB_ENV_KEYS if key in env}
            if capture:
                job_env[CHILD_FLAG] = "1"
            else:
                job_env.pop(CHILD_FLAG, None)

            payload = {
                "op": "run",
                "id": req_id,
                "work": str(folder),
                "request": request,
                "env": job_env,
                "lease": grant.worker_lease_payload() if grant is not None else None,
                "benchmark_child": bool(capture),
            }

            try:
                self._send_locked(payload)
            except RuntimeError:
                if self._shutdown_event.is_set():
                    return False
                # Respawn once if a stale idle daemon exited right before dispatch.
                self._cleanup_dead_locked()
                self._start_locked(command, grant.device if grant is not None else None, env)
                self._send_locked(payload)

            with self._proc_lock:
                proc = self._process
            if proc is None:
                if self._shutdown_event.is_set():
                    return False
                raise RuntimeError(label + " 常驻 Worker 进程不可用。")
            active_proxy = _ActiveJobProcess(proc)
            monitor = (MemorySampler(grant.device, active_proxy,
                                     worker_pid=lambda: grant.worker_pid(require_live=True))
                       if capture and grant is not None and grant.device else None)
            last = None
            cancel_sent = False
            cancel_deadline = None
            result = None
            try:
                with monitor if monitor else nullcontext():
                    try:
                        while True:
                            if (cancel.is_set() or self._shutdown_event.is_set()) and not cancel_sent:
                                cancel_sent = True
                                try:
                                    (folder / "cancel.requested").touch()
                                except OSError:
                                    pass
                                try:
                                    self._send_locked({"op": "cancel", "id": req_id})
                                except RuntimeError:
                                    pass
                                cancel_deadline = time.monotonic() + (0.25 if self._shutdown_event.is_set() else 2.0)

                            if cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                                self._kill_locked()
                                return False

                            try:
                                event = self._events.get(timeout=0.05)
                            except queue.Empty:
                                if proc.poll() is not None:
                                    code = proc.returncode
                                    self._cleanup_dead_locked(deadline=cancel_deadline)
                                    if cancel.is_set() or self._shutdown_event.is_set():
                                        return False
                                    detail = f"退出码 {code}" + (f"，最后阶段 {last[0]}" if last else "")
                                    raise RuntimeError(label + " 常驻 Worker 意外退出，" + detail)
                                continue

                            op = event.get("op")
                            if op == "progress" and event.get("id") == req_id:
                                stage = (str(event.get("stage", ""))[:160], int(event.get("percent", 0)))
                                if stage != last:
                                    report(*stage)
                                    last = stage
                            elif op == "result" and event.get("id") == req_id:
                                result = event
                                self._last_resident = event.get("resident") or {}
                                break
                            elif op == "eof":
                                code = event.get("returncode")
                                if code is None:
                                    timeout = 2.0
                                    if cancel_deadline is not None:
                                        timeout = min(timeout, max(0.0, cancel_deadline - time.monotonic()))
                                    try:
                                        code = proc.wait(timeout=timeout)
                                    except subprocess.TimeoutExpired:
                                        code = -1
                                self._cleanup_dead_locked(deadline=cancel_deadline)
                                if cancel.is_set() or self._shutdown_event.is_set():
                                    return False
                                detail = f"退出码 {code}" + (f"，最后阶段 {last[0]}" if last else "")
                                raise RuntimeError(label + " 常驻 Worker 通道关闭，" + detail)
                    finally:
                        active_proxy.mark_finished()
            finally:
                if capture and grant is not None:
                    capture.read_child(folder, grant, monitor)

            if result and result.get("lease_relinquish_failed"):
                reconciled = self._force_kill_and_reconcile_lease(grant)
                if not reconciled:
                    err_detail = result.get("lease_relinquish_error") or "GPU 租约交还失败"
                    raise RuntimeError(f"{label} 常驻 Worker 租约交还失败且对账未释放：{err_detail}")

            if cancel.is_set() or self._shutdown_event.is_set() or (result and result.get("cancelled")):
                return False
            if not result or not result.get("ok"):
                err = (result or {}).get("error") or "未知错误"
                detail = (f"最后阶段 {last[0]}：" if last else "") + str(err)[:600]
                raise RuntimeError(label + " 常驻 Worker 中断，" + detail)
            return True
