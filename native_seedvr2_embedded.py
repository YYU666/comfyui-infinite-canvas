"""Pinned PotionUI v0.3.0 implementation for the SeedVR2 3B image recipe."""
from dataclasses import dataclass
import hashlib
import importlib.util
from pathlib import Path
import sys
from types import FunctionType

from native_seedvr2_image import (DIT, MODEL, RECIPE, VAE, file_sha256, inference_pixels,
                                  png_size, read_pixels, read_workflow, restore_alpha, source_digest, target_size)

DIT_SHA = "c3dec8bcc5916843a8a858572970597462e1f2dc598d6dfd818f6cd40f53a157"
VAE_SHA = "20678548f420d98d26f11442d3528f8b8c94e57ee046ef93dbb7633da8612ca1"
STANDALONE_POSITIVE = (595100, "fa07a14844314772266b66c3b95deb0027696d8fe7065721263db5176f45d799")
# Comfy-Org SeedVR2 release 10f035adc869a5b3ffc466360b869641511c0610.
# These are raw little-endian BF16 tensor digests, not hashes of torch archives.
CONDITIONING = {
    "positive_conditioning": ((58, 5120), 593920, "92ff754e036702f20f1782b0f5327c3d120aac6370ddc2ef0cdfdb06988f70ab"),
    "negative_conditioning": ((64, 5120), 655360, "f7279b7df52f3eb2e290019528c9794a5d02999c804f02f44a2e2a0d029c5410"),
}
PROBE = {"recipe": RECIPE, "model": MODEL, "ditSha256": DIT_SHA, "vaeSha256": VAE_SHA,
         "positiveSha256": CONDITIONING["positive_conditioning"][2]}
ENGINE_FILES = {
    "src/platform/runtime/native/engine.py": "b66614d436a7742263a9f2e19b9c2eb9f16dfb80504dc6a9de66341dd51cf6d5",
    "src/pipelines/pipes/generator/seedvr2/main.py": "2a546807997d9aa0186d5e99f18d1f6e06a0fefd6b7cf5617c6ac507ec53d01e",
    "src/pipelines/pipes/generator/seedvr2/resize.py": "d20e560380ee1d4d81fb4d0fcc4b286b9f3df9d28c1c6fa0113001c88ca656d0",
}


@dataclass(frozen=True)
class VerifiedFile:
    path: Path
    stamp: tuple

    def require_unchanged(self):
        if _file_stamp(self.path) != self.stamp:
            raise ValueError(f"二采文件在验证后已改变：{self.path.name}")


@dataclass(frozen=True)
class EmbeddedModels:
    dit: VerifiedFile
    vae: VerifiedFile


def _file_stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _verify_file(path, size, digest):
    if not path.is_file():
        raise ValueError(f"缺少固定二采文件：{path.name}")
    path = path.resolve(strict=True)
    proof = VerifiedFile(path, _file_stamp(path))
    if proof.stamp[2] != size or file_sha256(path) != digest:
        raise ValueError(f"固定二采文件大小或 SHA-256 不符：{path.name}")
    proof.require_unchanged()
    return proof


def _require_exact_condition_keys(keys):
    for key in keys:
        if key not in CONDITIONING and key.rsplit(".", 1)[-1] in CONDITIONING:
            raise ValueError(f"二采权重有重复或非规范条件键：{key}")
    if not CONDITIONING.keys() <= set(keys):
        raise ValueError("二采权重缺少官方正向或负向条件张量。")


def _validated_condition(name, tensor):
    import torch

    shape, size, digest = CONDITIONING[name]
    if (not isinstance(tensor, torch.Tensor) or tensor.device.type != "cpu" or tensor.dtype != torch.bfloat16
            or tuple(tensor.shape) != shape or not tensor.is_contiguous()):
        raise ValueError(f"二采条件张量的数据类型或形状不符：{name}")
    raw = tensor.view(torch.uint8).numpy().tobytes()
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"二采条件张量的字节或 SHA-256 不符：{name}")
    return tensor


def _read_conditions(path):
    from safetensors import safe_open

    with safe_open(str(path), framework="pt", device="cpu") as file:
        _require_exact_condition_keys(file.keys())
        for name, (shape, _, _) in CONDITIONING.items():
            info = file.get_slice(name)
            if tuple(info.get_shape()) != shape or info.get_dtype() != "BF16":
                raise ValueError(f"二采条件张量的数据类型或形状不符：{name}")
        positive = _validated_condition("positive_conditioning", file.get_tensor("positive_conditioning"))
        _validated_condition("negative_conditioning", file.get_tensor("negative_conditioning"))
    return positive


def _check_external_conflicts(root):
    # A legacy installation may also have the exact official archive. It is
    # verified only as bytes and never used as input to this embedded recipe.
    for filename in ("seedvr2_pos_emb.pt", "pos_emb.pt"):
        path = root / "text_encoders" / filename
        if path.exists() or path.is_symlink():
            try:
                _verify_file(path, *STANDALONE_POSITIVE)
            except ValueError as exc:
                raise ValueError(f"外置正向条件与内嵌配方来源冲突：{filename}") from exc


def admit_models(root):
    """Full identity check plus two bounded safetensors reads. No model load."""
    root = Path(root)
    if not root.is_absolute():
        raise ValueError("独立 SeedVR2 需要绝对模型目录。")
    _check_external_conflicts(root)
    dit = _verify_file(root / "diffusion_models" / DIT[0], DIT[1], DIT_SHA)
    vae = _verify_file(root / "vae" / VAE[0], VAE[1], VAE_SHA)
    _read_conditions(dit.path)
    dit.require_unchanged()
    vae.require_unchanged()
    return EmbeddedModels(dit, vae)


def verify_engine_sources(engine_root):
    root = Path(engine_root).resolve(strict=True)
    for relative, digest in ENGINE_FILES.items():
        path = root / relative
        if hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != digest:
            raise ValueError("独立 SeedVR2 需要已审的 PotionUI v0.3.0 原生实现。")
    return root


def _read_dit_without_conditions(read_dit, verified, path, *, device):
    if device != "cpu" or Path(path).resolve(strict=True) != verified.path:
        raise ValueError("二采 DiT 加载与已验证的本地文件不符。")
    verified.require_unchanged()
    state, metadata = read_dit(path, device=device)
    verified.require_unchanged()
    _require_exact_condition_keys(state)
    for name in CONDITIONING:
        _validated_condition(name, state[name])
    # One-step image APT takes the positive separately and performs no CFG.
    # Leave every other key to PotionUI's original strict integrity check.
    for name in CONDITIONING:
        del state[name]
    return state, metadata


def _load_filtered_dit(engine, loader, verified):
    original = engine.NativeEngineLoader._load_dit
    upstream_read = engine.load_torch_file_stripped

    def read(path, *, device="cpu"):
        return _read_dit_without_conditions(upstream_read, verified, path, device=device)

    # v0.3.0 exposes no state-dict transform. Bind this one checked entry to a
    # private set of globals, leaving PotionUI's module, class and other loaders
    # intact. Everything after file ingest runs the original function.
    scope = {**original.__globals__, "load_torch_file_stripped": read}
    isolated = FunctionType(original.__code__, scope, original.__name__,
                            original.__defaults__, original.__closure__)
    isolated.__kwdefaults__ = original.__kwdefaults__
    return isolated(loader, verified.path, compute_dtype="bfloat16")


def _pin_worker_environment(root):
    blocked = {"comfy", "comfy_extras", "comfy_execution", "folder_paths", "nodes"}
    sys.path.insert(0, str(root))
    if any(importlib.util.find_spec(name) is not None for name in blocked):
        raise RuntimeError("独立 SeedVR2 Worker 不能包含 ComfyUI 模块。")
    package = importlib.util.find_spec("src")
    expected = root / "src"
    locations = list(package.submodule_search_locations or ()) if package else []
    if (not locations or Path(locations[0]).resolve() != expected
            or package.origin and Path(package.origin).resolve() != expected / "__init__.py"
            or any(name.startswith("src.") for name in sys.modules)):
        raise RuntimeError("独立 SeedVR2 Worker 导入路径与已核实的 PotionUI 安装不符。")

    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise RuntimeError("独立 SeedVR2 Worker 仅使用本地模型。")
        if event == "import" and args[0].split(".", 1)[0] in blocked:
            raise ImportError("独立 SeedVR2 Worker 不能导入 ComfyUI。")

    # This entry is called only in a dedicated child. Audit hooks live for the
    # lifetime of that process, including PotionUI's lazy imports.
    sys.addaudithook(offline)
    # PotionUI v0.3.0 uses a namespace package. Prevent unrelated 'src'
    # namespaces on sys.path from contributing any of its submodules.
    module = importlib.import_module("src")
    module.__path__ = [str(expected)]
    module.__spec__.submodule_search_locations = module.__path__


def _render_image(root, models, source, recipe, is_cancelled):
    from src.platform.runtime.native import engine
    from src.pipelines.contracts import PipeInput
    from src.pipelines.pipes.generator.seedvr2 import main as image_pipe
    from src.pipelines.pipes.model_loader.seedvr2.bundle import SeedVR2ModelBundle

    for module, relative in ((engine, "src/platform/runtime/native/engine.py"),
                             (image_pipe, "src/pipelines/pipes/generator/seedvr2/main.py")):
        if Path(module.__file__).resolve() != root / relative:
            raise ValueError("SeedVR2 导入了不同的 PotionUI 安装。")

    models.dit.require_unchanged()
    positive = _read_conditions(models.dit.path)
    models.dit.require_unchanged()
    loader = engine.NativeEngineLoader(device="cuda", fp8_quantize="off")
    dit = _load_filtered_dit(engine, loader, models.dit)
    models.vae.require_unchanged()
    vae = loader.load(models.vae.path, "vae")
    models.vae.require_unchanged()
    bundle = SeedVR2ModelBundle(dit=dit, vae=vae, prompt_embedding=positive)
    pipe = image_pipe.GeneratorSeedVR2Pipe(config={
        "device": "cuda", "scale": recipe["scale"], "seed": recipe["seed"],
        "target_short_side": 0, "color_correction": "wavelet",
        "latent_noise_scale": 0.0, "input_noise_scale": 0.0,
    })
    def record_forward(_module, args, output):
        if args[0].is_cuda and output.is_cuda:
            print(f"SeedVR2 DiT CUDA forward complete: latent={tuple(output.shape)}", flush=True)

    with dit.module.register_forward_hook(record_forward):
        result = pipe.process(PipeInput({"image": [source], "model": bundle}), lambda _event: None, is_cancelled)
    return result.output["image"]


def run_image_in_leased_worker(request, input_png, models_root, engine_root, is_cancelled, source_sha256=None):
    """Render in a dedicated Worker after adopting the queue-issued GPU lease."""
    from gpu_lease import adopt_worker_lease

    recipe = read_workflow(request)
    if is_cancelled():
        return None
    if not adopt_worker_lease():
        raise RuntimeError("独立 SeedVR2 需要统一队列的 GPU 租约。")
    root = verify_engine_sources(engine_root)
    input_png = Path(input_png)
    with input_png.open("rb") as source:
        stamp = _file_stamp(input_png)
        if hashlib.file_digest(source, "sha256").hexdigest() != source_digest(recipe, source_sha256):
            raise ValueError("二采来源内容与已提交摘要不符。")
        expected = tuple(target_size(png_size(input_png, "二采来源"), recipe["scale"]))
        pixels = read_pixels(source)
        if _file_stamp(input_png) != stamp:
            raise ValueError("二采来源在验证后已改变。")
    models = admit_models(models_root)
    if is_cancelled():
        return None
    _pin_worker_environment(root)
    result = _render_image(root, models, inference_pixels(pixels), recipe, is_cancelled)
    if is_cancelled():
        return None
    if len(result) != 1 or result[0].size != expected:
        raise ValueError("原生 SeedVR2 成品数量或尺寸与已提交配方不符。")
    return restore_alpha(pixels, result[0])
