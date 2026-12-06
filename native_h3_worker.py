"""Cold-start subset of the existing offline image worker."""
import faulthandler
import importlib.util
import hashlib
import json
import os
import sys
import threading
import time

from pathlib import Path


def progress(stage, percent):
    from workbench_lifecycle import atomic_write_json
    if Path("cancel.requested").exists():
        raise RuntimeError("Qwen 作业已取消。")
    with Path("timings.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"stage": stage, "percent": percent, "time": time.time(),
                              "monotonic": time.perf_counter(), "pid": os.getpid()}) + "\n")
    try:
        snapshot = {"stage": stage, "progress": percent}
        atomic_write_json(Path("progress.json"), snapshot)
    except PermissionError:
        # A Windows reader can outlive the rename retry window. The next update
        # will refresh the snapshot; the stage is already in the durable log.
        pass


def save_result(request, image, progress_fn=progress):
    if image.size != (request["width"], request["height"]):
        raise ValueError("解码尺寸与节点参数不一致。")
    image.save(request["output"], format="PNG")
    # This receipt survives a host exit between rendering and project registration.
    from workbench_lifecycle import atomic_write_json
    with Path(request["output"]).open("rb") as saved:
        digest = hashlib.file_digest(saved, "sha256").hexdigest()
    atomic_write_json(Path("artifact.json"), dict(owner=request["owner"], attempt=request.get("attempt", 1),
                                                  width=image.width, height=image.height, sha256=digest,
                                                  recipe=request.get("receiptRecipe")))
    progress_fn("结果已写入临时文件", 99)


def main():
    faulthandler.enable()
    daemon = "--daemon" in sys.argv[3:]
    import psutil
    host = psutil.Process(int(sys.argv[2]))

    def stop_with_host():
        host.wait()
        os._exit(1)

    threading.Thread(target=stop_with_host, daemon=True).start()
    sys.path.insert(0, str(Path(__file__).parent))
    from gpu_lease import adopt_worker_lease, adopt_worker_lease_payload, relinquish_worker_lease

    if not daemon and not adopt_worker_lease():
        raise RuntimeError("Qwen Worker 缺少队列发放的 GPU 租约。")

    def require_local_runtime(event, args):
        if event == "socket.connect":
            raise RuntimeError("独立生图进程仅使用本地模型文件。")
        if event == "import" and args[0].split(".", 1)[0] in {"comfy", "comfy_extras", "comfy_execution", "folder_paths", "nodes"}:
            raise ImportError("独立生图进程不能加载 ComfyUI。")

    sys.addaudithook(require_local_runtime)
    sys.path.insert(0, str(Path(sys.argv[1]).resolve(strict=True)))
    for name in ("comfy", "comfy_extras", "comfy_execution", "folder_paths", "nodes"):
        if importlib.util.find_spec(name) is not None:
            raise RuntimeError("独立 Qwen 环境不能含 ComfyUI 模块。")

    from image_benchmark_capture import child_phase, child_torch, emit_child
    from native_krea_turbo import MODEL

    if daemon:
        from native_image_daemon import run_daemon_loop
        from native_variant_worker import PersistentQwenState, generate_variant

        state = PersistentQwenState()

        def execute_job(request, progress_fn, *, state=state):
            torch = sys.modules.get("torch")
            if torch is not None:
                try:
                    if torch.cuda.is_initialized():
                        torch.cuda.reset_peak_memory_stats()
                except (AttributeError, AssertionError, RuntimeError):
                    pass
            emit_child(persistent_worker=True)
            try:
                if request.get("imageFamily") == MODEL:
                    state.clear_all()
                    from native_krea_turbo_worker import generate as generate_krea
                    with child_phase("generation_ms"):
                        image = generate_krea(request, progress_fn)
                else:
                    with child_phase("generation_ms"):
                        image = generate_variant(request, progress_fn, state=state)
                with child_phase("save_verify_ms"):
                    save_result(request, image, progress_fn=progress_fn)
            finally:
                torch = sys.modules.get("torch")
                if torch is not None:
                    child_torch(torch)
            return dict(state.last_cache_hits)

        run_daemon_loop(
            execute_job,
            state=state,
            lease_adopter=adopt_worker_lease_payload,
            lease_relinquisher=relinquish_worker_lease,
        )
        return

    request = json.loads(Path("request.json").read_bytes())
    if request.get("imageFamily") == MODEL:
        from native_krea_turbo_worker import generate as generate_variant
    else:
        from native_variant_worker import generate_variant
    try:
        with child_phase("generation_ms"):
            image = generate_variant(request, progress)
        with child_phase("save_verify_ms"):
            save_result(request, image)
    finally:
        torch = sys.modules.get("torch")
        if torch is not None:
            child_torch(torch)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        from workbench_lifecycle import atomic_write_json
        atomic_write_json(Path("error.json"), {"message": str(exc)[:1000]})
        raise
