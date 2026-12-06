"""One-shot Worker and CPU admission probe for the independent SeedVR2 lane."""
import hashlib
import json
import os
from pathlib import Path
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_seedvr2_embedded import (PROBE, _pin_worker_environment, admit_models,
                                    run_image_in_leased_worker, verify_engine_sources)
from native_seedvr2_image import file_sha256, read_workflow
from workbench_lifecycle import atomic_write_json


def probe(engine, models):
    root = verify_engine_sources(engine)
    admit_models(models)
    _pin_worker_environment(root)
    from src.pipelines.pipes.generator.seedvr2.main import GeneratorSeedVR2Pipe
    import torch
    if not torch.version.cuda:
        raise ValueError("SeedVR2 Worker 需要支持 CUDA 的 PyTorch。")
    if not callable(GeneratorSeedVR2Pipe.process):
        raise ValueError("独立 SeedVR2 图片处理器与已批准版本不符。")
    atomic_write_json(Path("admission.json"), PROBE)


def run(engine, models, digest):
    encoded = Path("request.json").read_bytes()
    if hashlib.sha256(encoded).hexdigest() != digest:
        raise ValueError("SeedVR2 Worker 请求已变化。")
    request = json.loads(encoded)
    recipe = read_workflow(request["workflow"])
    cancelled = Path("cancel.requested").exists
    atomic_write_json(Path("progress.json"), {"stage": "独立 SeedVR2 · 核对来源与 3B 权重", "progress": 10})
    result = run_image_in_leased_worker(recipe, request["source"], models, engine, cancelled, request["sourceSha256"])
    if result is None or cancelled():
        return
    output = Path("result.png")
    partial = Path("result.partial")
    result.save(partial, format="PNG")
    if cancelled():
        partial.unlink(missing_ok=True)
        return
    os.replace(partial, output)
    atomic_write_json(Path("artifact.json"), {"owner": request["owner"], "recipe": recipe,
                                            "size": list(result.size), "sha256": file_sha256(output),
                                            "admission": PROBE})


def main(args):
    mode, engine, models, parent, *extra = args
    if mode not in {"probe", "run"} or len(extra) != int(mode == "run"):
        raise ValueError("未知 SeedVR2 Worker 操作。")
    import psutil

    host = psutil.Process(int(parent))

    def stop_with_host():
        host.wait()
        os._exit(1)

    threading.Thread(target=stop_with_host, daemon=True).start()
    (probe if mode == "probe" else run)(Path(engine), Path(models), *extra)


def cli():
    try:
        main(sys.argv[1:])
    except Exception as exc:
        atomic_write_json(Path("error.json"), {"message": str(exc)[:800]})
        raise


if __name__ == "__main__":
    cli()
