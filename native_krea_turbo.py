"""Opt-in contract for the verified official Krea 2 Turbo FP8 text-to-image pack."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

MODEL = "krea2OfficialTurbo"
KEY = "nativeKrea2Turbo"
RECIPE = "krea2-official-turbo-fp8-txt2img-v1"
REVISION = "c2c9e88954a4e5fd37d107382c78e53f71d2113c"
WIDTH = HEIGHT = 768
STEPS = 8
MU = 1.15
CFG = 1
SCHEDULE = "flow-fixed-mu-1.15"
SIGMAS_SHA256 = "61a2d8c79ffdd7907efb07c24b13e4c310fb5d449bd87eee0c8ef9842eaa6a9f"
FILES = {
    "dit": ("diffusion_models/krea2_turbo_fp8_scaled.safetensors", 13141730784,
            "eb4dd8c612cfd10f64f25b057e6e6bbcb5737c94a7372177e456dbf7579502f1"),
    "encoder": ("text_encoders/qwen3vl_4b_fp8_scaled.safetensors", 5242467968,
                "54bd5144df0bbc25dd6ccadfcb826b521445a1b06ae5a42570bdd2974ca87094"),
    "vae": ("vae/qwen_image_vae.safetensors", 253806246,
            "a70580f0213e67967ee9c95f05bb400e8fb08307e017a924bf3441223e023d1f"),
}


def read_workflow(workflow):
    if not isinstance(workflow, dict) or set(workflow) != {KEY}:
        raise ValueError("独立 Krea 2 Turbo 需要官方模型专用配方。")
    value = workflow[KEY]
    if not isinstance(value, dict) or set(value) != {"recipe", "prompt", "seed"} or value["recipe"] != RECIPE:
        raise ValueError("独立 Krea 2 Turbo 仅支持官方 FP8 文生图固定配方。")
    prompt, seed = value["prompt"], value["seed"]
    if not isinstance(prompt, str) or not prompt or prompt != prompt.strip() or len(prompt) > 100000:
        raise ValueError("独立 Krea 2 Turbo 提示词无效。")
    if type(seed) is not int or not 0 <= seed < 2**53:
        raise ValueError("独立 Krea 2 Turbo 需要非负整数种子。")
    return dict(imageFamily=MODEL, prompt=prompt, seed=seed, width=WIDTH, height=HEIGHT, steps=STEPS,
                referenceAssets=[])


def validate_saved_node(job, canvas, data, options):
    request = job.get("requestId")
    marker = dict(id=request, model=MODEL, prompt=options["prompt"], seed=options["seed"])
    if (not re.fullmatch(r"[0-9a-f]{32}", str(request)) or data.get("nativeQwenRun") != marker
            or data.get("mode") != "image" or data.get("imageModel") != MODEL or data.get("shotId")
            or data.get("ratio") != "1:1" or (data.get("imageLora") or "none") != "none"
            or (not data.get("randomSeed") and data.get("seed", 42) != options["seed"])
            or str(data.get("prompt", "")).strip() != options["prompt"]):
        raise ValueError("已保存的官方 Krea 模型、提示词、种子或画幅与本次请求不符。")
    if any(edge.get("target") == job["nodeId"] and edge.get("targetHandle") != "prompt"
           for edge in canvas.get("edges", [])):
        raise ValueError("独立 Krea 2 Turbo 首验仅支持无参考文生图。")


def stamp(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def verify_engine(engine, python):
    if not engine or not engine.is_dir() or not python or not python.is_file():
        raise ValueError("官方 Krea 缺少独立 Python 或 PotionUI 引擎配置。")
    args = ["git", "--no-optional-locks", "-C", str(engine)]
    try:
        head = subprocess.check_output(args + ["rev-parse", "HEAD"], timeout=8).decode().strip()
        dirty = subprocess.check_output(args + ["status", "--porcelain", "--untracked-files=no"], timeout=8).strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError("无法核对官方 Krea 锁定的 PotionUI 源码。") from None
    if head != REVISION or dirty:
        raise ValueError("官方 Krea 需要锁定且跟踪源码干净的 PotionUI 版本。")


def verify_worker_dependencies(engine, python):
    probe = """
import importlib.util
import sys
def offline(event, args):
    if event == "socket.connect":
        raise RuntimeError("offline probe")
sys.addaudithook(offline)
sys.path.insert(0, sys.argv[1])
try:
    if any(importlib.util.find_spec(module) is not None for module in
           ("comfy", "comfy_extras", "comfy_execution", "folder_paths", "nodes")):
        print("incompatible=comfy")
        raise SystemExit(4)
    import psutil, torch
    from PIL import Image
    from src.pipelines.pipes.model_loader.krea2.krea2_clip import Krea2ClipTextEncoder
    from src.platform.runtime.native.engine import NativeEngineLoader
    from src.platform.runtime.native.text_encoders.loader import load_text_encoder
    if torch.cuda.is_initialized():
        raise RuntimeError("CUDA initialized during import")
except ImportError as error:
    print("missing=" + (error.name or "unknown"))
    raise SystemExit(3)
"""
    try:
        env = {**os.environ, "CUDA_VISIBLE_DEVICES": "-1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
        result = subprocess.run([str(python), "-I", "-B", "-c", probe, str(engine)], cwd=engine,
                                env=env, timeout=30, capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("无法运行官方 Krea 独立 Worker 依赖预检。") from None
    if result.returncode:
        if result.returncode == 4 and "incompatible=comfy" in result.stdout.splitlines():
            raise ValueError("官方 Krea Worker 的独立 Python 环境中存在 ComfyUI 模块。")
        missing = re.search(r"^missing=([\w.]+)$", result.stdout, re.MULTILINE)
        raise ValueError("官方 Krea Worker 缺少依赖：" + missing[1] if missing else
                         "官方 Krea Worker 依赖无法加载，请核对独立 Python 环境。")


class Admission:
    def __init__(self, models, proof, engine, python):
        self.root = Path(models or ".")
        self.proof = Path(proof or ".")
        self.engine, self.python = engine, python
        self.engine_error = None
        try:
            verify_engine(engine, python)
            verify_worker_dependencies(engine, python)
        except ValueError as error:
            self.engine_error = str(error)

    def requested(self):
        if self.engine_error:
            raise ValueError(self.engine_error)
        if not self.root.is_absolute() or not self.proof.is_absolute():
            raise ValueError("请设置官方 Krea 模型与 SHA-256 校验回执的绝对路径。")
        missing = [Path(name).name for name, _, _ in FILES.values() if not (self.root / name).is_file()]
        if missing:
            raise ValueError("缺少官方 Krea 权重：" + "、".join(missing))
        try:
            proof = json.loads(self.proof.read_bytes())
            if (set(proof) != {"version", "engine", "files"} or type(proof["version"]) is not int
                    or proof["version"] != 1 or proof["engine"] != REVISION or set(proof["files"]) != set(FILES)):
                raise ValueError
        except (OSError, TypeError, ValueError):
            raise ValueError("官方 Krea 缺少完整的三件权重 SHA-256 校验回执。") from None
        assets = {}
        for role, (name, size, digest) in FILES.items():
            path = self.root / name
            try:
                current = stamp(path)
                with path.open("rb") as stream:
                    stream.read(8)
                record = proof["files"][role]
                verified = (current[2] == size and record["file"] == path.name
                            and record["sha256"] == digest and record["stamp"] == current)
            except PermissionError:
                raise ValueError(f"无权读取官方 Krea 权重：{path.name}") from None
            except (OSError, KeyError, TypeError):
                verified = False
            if not verified:
                raise ValueError(f"官方 Krea 权重与已验证 SHA-256 或文件身份不符：{path.name}")
            assets[role] = dict(path=str(path), stamp=current, sha256=digest)
        return assets

    def capability(self):
        try:
            self.requested()
        except ValueError as error:
            return dict(enabled=True, ready=False, reason=str(error))
        return dict(enabled=True, ready=True, reason=None)


def verify_worker_assets(assets):
    if set(assets) != set(FILES):
        raise ValueError("官方 Krea Worker 的底模、编码器或 VAE 缺失。")
    for role, (name, size, digest) in FILES.items():
        asset = assets[role]
        path = Path(asset["path"])
        current = stamp(path)
        if (not path.is_absolute() or path.name != Path(name).name or current[2] != size
                or current != asset["stamp"] or asset["sha256"] != digest):
            raise ValueError(f"官方 Krea 权重在提交后发生变化：{path.name}")


def write_weight_proof(root, output):
    from workbench_lifecycle import atomic_write_json

    files = {}
    for role, (name, size, expected) in FILES.items():
        path = root / name
        before = stamp(path)
        if before[2] != size:
            raise ValueError(f"官方 Krea 权重字节数不符：{path.name}")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != expected or stamp(path) != before:
            raise ValueError(f"官方 Krea 权重的 SHA-256 不符或校验期间发生变化：{path.name}")
        files[role] = {"file": path.name, "sha256": digest, "stamp": before}
    atomic_write_json(output, {"version": 1, "engine": REVISION, "files": files})


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Verify already installed official Krea 2 Turbo weights.")
    parser.add_argument("--models", required=True, type=Path)
    parser.add_argument("--proof", required=True, type=Path)
    args = parser.parse_args()
    if args.proof.exists():
        parser.error("Select a new proof file.")
    try:
        write_weight_proof(args.models.resolve(strict=True), args.proof.resolve())
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
