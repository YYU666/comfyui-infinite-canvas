"""The existing PotionUI Qwen 2.1 standard sampling implementation."""
from contextlib import nullcontext
import gc
import hashlib
import inspect
import math
import os
from pathlib import Path

from image_benchmark_capture import CHILD_FLAG, child_phase, child_torch, emit_child, stat_key
from native_qwen_convrot_cache import GIB, ConvRotStepProbe, experiment_budget
from native_qwen_recipe import NATIVE_PROFILE, REALISM, STANDARD, VAE, reference_size
from native_qwen_reference_cache import ReferenceCache, cache_key


def simple_sigmas(torch, steps, mu):
    grid = torch.arange(1, 10001, dtype=torch.float32) / 10000
    shift = math.exp(mu)
    shifted = shift / (shift + (1 / grid - 1))
    return [float(shifted[-1 - int(i * (10000 / steps))]) for i in range(steps)] + [0.]


def reference_generator(base, cache, identity, references, observations):
    class WholeReferenceGenerator(base):
        reference_index = None

        def _encode_causal3d(self, module, pixels, device, tile=None):
            if tile is not None or self.reference_index is None:
                latent = super()._encode_causal3d(module, pixels, device, tile)
                if self.reference_index is not None:
                    observations[self.reference_index] = "tiled"
                return latent
            key = cache_key(identity, references, self.reference_index)
            shape = self.latent_shape_for(pixels.shape[-1], pixels.shape[-2])
            latent = cache.lookup(key, shape, pixels.dtype)
            if latent is not None:
                latent = latent.to(device=device)
                observations[self.reference_index] = "whole-hit"
                return latent
            latent = super()._encode_causal3d(module, pixels, device, tile)
            observations[self.reference_index] = "whole-miss"
            if latent.shape == shape and latent.dtype == pixels.dtype:
                cache.save(key, latent)
            return latent

    return WholeReferenceGenerator


def generate_variant(request, progress):
    import numpy as np
    import torch
    from PIL import Image, ImageOps, __version__ as pillow_version
    from safetensors.torch import load_file
    from src.platform.runtime.native.engine import Conditioning, NativeEngineLoader, NativeGenerator
    from src.platform.runtime.native.kernels.operations import fp8_ops
    from src.platform.runtime.native.lora import apply_loras
    from src.platform.runtime.native.memory.device_plan import make_device_plan
    from src.platform.runtime.native.memory.text_encoder import configure_text_encoder_placement
    from src.platform.runtime.native.sampling.hooks import ProgressHook
    from src.platform.runtime.native.text_encoders.loader import load_text_encoder
    from src.pipelines.pipes.model_loader.qwen_image21.qwen_image21_clip import QwenImage21ClipTextEncoder

    with child_phase("preprocess_ms"):
        images = []
        for record in request.get("pictures", []):
            with Path(record["path"]).open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != record["sha256"]:
                    raise ValueError("提交后参考图已改变。")
                f.seek(0)
                with Image.open(f) as raw:
                    rgba = ImageOps.exif_transpose(raw).convert("RGBA")
                    images.append(rgba.resize(reference_size(*rgba.size, request["resolution"]), Image.Resampling.LANCZOS))
    budget = max(1, torch.cuda.mem_get_info()[0] / 2**30 - 4)
    configure_text_encoder_placement("auto", vram_budget_gb=budget)
    root = Path(request["models"])
    progress("Qwen 正在编码提示词与参考图", 8)
    with torch.inference_mode():
        with child_phase("model_load_ms"):
            encoder = load_text_encoder(Path(request["encoder"]), operations=fp8_ops, device="cpu", vision=True)
        clip = QwenImage21ClipTextEncoder(encoder, device="cuda")
        rgb = [Image.alpha_composite(Image.new("RGBA", im.size, "white"), im).convert("RGB") for im in images]
        with child_phase("vision_text_ms", synchronize=torch):
            cond = clip.encode_prompt(request["prompt"], "", images=rgb, do_classifier_free_guidance=False).embeds
        del encoder, clip, images
        gc.collect()
        torch.cuda.empty_cache()
        progress("Qwen 加载扩散权重与 VAE", 19)
        with child_phase("model_load_ms"):
            loader = NativeEngineLoader(device="cuda", vram_gb=budget, fp8_quantize="off")
            dit = loader.load(root / "diffusion_models" / STANDARD, "diffusion_model")
            if request["loraStrength"]:
                state = load_file(str(root / "loras" / REALISM))
                count, rejected = apply_loras(dit.module, [(state, request["loraStrength"])], runtime_only=True)
                if not count or rejected:
                    raise ValueError(f"Qwen LoRA 匹配不完整：已作用 {count} 层，未匹配 {len(rejected)} 项。")
                progress(f"LoRA 已作用于 {count} 个权重", 23)
                del state
            vae = loader.load(root / "vae" / VAE, "vae")
        child_torch(torch, compute_dtype=getattr(dit, "compute_dtype", None),
                    vae_dtype=getattr(vae, "compute_dtype", None))
        generator = NativeGenerator
        cache = request.get("referenceCache")
        observations = ["unknown"] * len(rgb)
        if cache and stat_key(root / "vae" / VAE) == tuple(cache["vaeStamp"]):
            locations = (inspect.getfile(NativeGenerator), inspect.getfile(type(vae.module)))
            identity = {"vae": cache["vaeSha256"], "dtype": str(vae.compute_dtype),
                        "device": os.environ.get("CUDA_VISIBLE_DEVICES"),
                        "torch": str(torch.__version__), "cuda": torch.version.cuda, "pillow": pillow_version,
                        "engine": [hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in locations]}
            references = [(record["sha256"], image.size, hashlib.sha256(image.tobytes()).hexdigest())
                          for record, image in zip(request["pictures"], rgb, strict=True)]
            generator = reference_generator(NativeGenerator, ReferenceCache(cache["root"]), identity, references, observations)
        gen = generator(dit, None, vae, make_device_plan(preferred="cuda"), vram_gb=budget)
        latents = []
        for i, image in enumerate(rgb, 1):
            progress(f"Qwen 编码参考图 {i}/{len(rgb)}", 25)
            if generator is not NativeGenerator:
                gen.reference_index = i - 1
            with child_phase("reference_vae_ms", synchronize=torch):
                latents.append(gen.encode_image(np.array(image)))
        if cache:
            emit_child(reference_paths=observations)
        del rgb
        if latents:
            cond = dict(cond, ref_latents=latents)
        steps = request["steps"]
        sigmas = simple_sigmas(torch, steps, 0.69)
        shape = gen.latent_shape_for(request["width"], request["height"])
        noise = torch.randn(shape, generator=torch.Generator("cpu").manual_seed(request["seed"]), dtype=torch.float32)
        def report(fraction, index, total):
            progress(f"Qwen 采样 {index+1}/{total}", round(28+62*fraction))
            if probe is not None and index + 1 < total:
                probe.resume_step()

        hooks = [ProgressHook(report)]
        probe = None
        operands = nullcontext()
        limit = experiment_budget(request, os.environ, NATIVE_PROFILE, CHILD_FLAG)
        if limit is not None:
            from src.platform.runtime.native.kernels.fp8_linear import Fp8ScaledLinear

            reserve = gen._run_cache_reserve_gb(shape, cond, None, 1)
            reserve = gen._sampling_headroom_gb(shape, cond.get("ref_latents"), reserve)
            device = torch.device("cuda", torch.cuda.current_device())
            probe = ConvRotStepProbe(torch, dit, device, limit, math.ceil(max(4, reserve) * GIB),
                                     lambda: torch.cuda.mem_get_info(device)[0],
                                     event=lambda: torch.cuda.Event(enable_timing=True))
            operands = probe.install(Fp8ScaledLinear)
            hooks.append(probe)
        sampled = False
        try:
            with child_phase("sample_ms", synchronize=torch), operands:
                out = gen.sample(Conditioning(cond=cond), shape, seed=request["seed"], steps=steps,
                                 cfg_scale=1, sampler="euler", sigmas=torch.tensor(sigmas), noise=noise, hooks=hooks)
            sampled = True
        finally:
            if probe is not None:
                emit_child(convrot_operand_cache=probe.receipt(sampled))
        progress(f"Qwen 解码图片", 92)
        dit.offload()
        with child_phase("decode_ms", synchronize=torch):
            return Image.fromarray(gen.decode(out)[0])
