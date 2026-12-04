"""Fixed Pixal3D worker entry. CUDA is owned by this process through the unified lease."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys

from gpu_lease import adopt_worker_lease


def progress(directory, stage, percent, _details=None):
    if (directory / "cancel.requested").is_file():
        raise InterruptedError("Pixal3D 在阶段边界取消。")
    print(json.dumps({"stage": stage, "progress": percent / 100}), flush=True)


def offline(event, args):
    if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo") or event == "import" and args[0].split(".")[0] in (
        "comfy", "comfy_extras", "comfy_execution", "folder_paths",
    ):
        raise RuntimeError("独立 Pixal3D 只使用本地源码和权重。")


def run(request_path, out, *, generate=None):
    directory = request_path.resolve().parent
    if os.environ.get("REFMUSE_PIXAL_UNIFIED") != "1":
        raise ValueError("仅允许从统一队列启动 Pixal3D。")
    device = adopt_worker_lease()
    if not device or os.environ.get("CUDA_VISIBLE_DEVICES", "").lower() != device.lower():
        raise ValueError("Pixal3D 需要统一队列指定的物理 GPU。")
    sys.addaudithook(offline)
    progress(directory, "核对 Pixal3D 快照", 5)
    if request_path.stat().st_size > 65536:
        raise ValueError("Pixal3D 请求快照过大。")
    request = json.loads(request_path.read_bytes())
    from native3d_pixal_unified import ADAPTER, OPERATION, parameters
    if request.get("adapterId") != ADAPTER or request.get("operation") != OPERATION:
        raise ValueError("Pixal3D 作业适配器不匹配。")
    params = parameters(request["parameters"])
    os.environ.update(HF_HOME=request["common"]["hfHome"], ATTN_BACKEND="sdpa",
                      SPARSE_ATTN_BACKEND="sdpa", SPARSE_CONV_BACKEND="flex_gemm")
    if generate is None:
        from native3d_pixal_mv import generate
    model = out / "model.glb"
    proof = generate(directory / "views", model, request["common"], request["setup"], params,
                     lambda *event: progress(directory, *event))
    progress(directory, "校验并归档 Pixal3D 产物", 94)
    shutil.copyfile(model, out / "proxy.glb")
    source = request["source"]
    result = dict(
        files=[dict(name=name, role=role, mime="model/gltf-binary")
               for name, role in (("model.glb", "model"), ("proxy.glb", "proxy"))],
        metadata=dict(operation=OPERATION, adapterId=ADAPTER, sourceSha256=source["sha256"],
                      configId=source["configId"], generation=proof),
        quality=dict(status="needs_review", triangles=proof["triangles"]),
        warnings=["检查生成几何与材质后再进入资产加工。"],
    )
    (out / "result.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        run(args.request, args.output)
    except Exception as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=True), file=sys.stderr)
        raise
