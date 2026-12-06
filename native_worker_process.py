"""Supervise one leased local model process until exit or acknowledged cancellation."""
from contextlib import nullcontext
import json
import os
import subprocess

import psutil

from image_benchmark_capture import CHILD_FLAG, MemorySampler, current as benchmark_capture


def stop_worker(process, folder):
    # Let a stage boundary acknowledge the request; an acknowledgement alone
    # is never a reason to hand off the GPU.
    try:
        (folder / "cancel.requested").touch()
    except OSError:
        # A disk failure cannot leave the process (and its device) running.
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            children = psutil.Process(process.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            children = []
        # The model uses one GPU process. Stop its CPU helpers before
        # terminating the process whose identity holds the device lease.
        try:
            for child in reversed(children):
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
            _, remaining = psutil.wait_procs(children, timeout=5)
            if remaining:
                raise RuntimeError("本地 Worker 的辅助进程未在期限内退出。")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


def run_worker(command, folder, grant, cancel, report, label, env):
    env = grant.worker_environment({**env, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"})
    if cancel.is_set():
        return False
    capture = benchmark_capture()
    if capture:
        env[CHILD_FLAG] = "1"
    else:
        env.pop(CHILD_FLAG, None)
    with (folder / "worker.log").open("wb") as log:
        process = subprocess.Popen(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        last = None
        monitor = (MemorySampler(grant.device, process, worker_pid=lambda: grant.worker_pid(require_live=True))
                   if capture and grant.device else None)
        try:
            with monitor if monitor else nullcontext():
                try:
                    while process.poll() is None:
                        if cancel.wait(.1):
                            return False
                        try:
                            progress = json.loads((folder / "progress.json").read_bytes())
                            stage = (str(progress["stage"])[:160], int(progress["progress"]))
                        except (OSError, KeyError, TypeError, ValueError):
                            continue
                        if stage != last:
                            report(*stage)
                            last = stage
                finally:
                    if process.poll() is None:
                        stop_worker(process, folder)
        finally:
            if capture:
                capture.read_child(folder, grant, monitor)
    if cancel.is_set():
        return False
    if process.returncode:
        detail = f"退出码 {process.returncode}" + (f"，最后阶段 {last[0]}" if last else "")
        try:
            detail += "：" + str(json.loads((folder / "error.json").read_bytes())["message"])[:600]
        except (OSError, KeyError, TypeError, ValueError):
            pass
        raise RuntimeError(label + " Worker 中断，" + detail)
    return True
