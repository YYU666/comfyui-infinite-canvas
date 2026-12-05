"""The existing PotionUI Qwen 2.1 standard sampling implementation."""
import gc
import hashlib
import math
from pathlib import Path

from image_benchmark_capture import child_phase, child_torch
from native_qwen_recipe import REALISM, STANDARD, VAE, reference_size


def simple_sigmas(torch, steps, mu):
    grid = torch.arange(1, 10001, dtype=torch.float32) / 10000
    shift = math.exp(mu)
    shifted = shift / (shift + (1 / grid - 1))
    return [float(shifted[-1 - int(i * (10000 / steps))]) for i in range(steps)] + [0.]


def generate_variant(request, progress):
    import numpy as np
    import torch
    from PIL import Image, ImageOps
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
        gen = NativeGenerator(dit, None, vae, make_device_plan(preferred="cuda"), vram_gb=budget)
        latents = []
        for i, image in enumerate(rgb, 1):
            progress(f"Qwen 编码参考图 {i}/{len(rgb)}", 25)
            latents.append(gen.encode_image(np.array(image)))
        del rgb
        if latents:
            cond = dict(cond, ref_latents=latents)
        steps = request["steps"]
        sigmas = simple_sigmas(torch, steps, 0.69)
        shape = gen.latent_shape_for(request["width"], request["height"])
        noise = torch.randn(shape, generator=torch.Generator("cpu").manual_seed(request["seed"]), dtype=torch.float32)
        def report(fraction, index, total):
            progress(f"Qwen 采样 {index+1}/{total}", round(28+62*fraction))
        with child_phase("sample_ms", synchronize=torch):
            out = gen.sample(Conditioning(cond=cond), shape, seed=request["seed"], steps=steps,
                             cfg_scale=1, sampler="euler", sigmas=torch.tensor(sigmas), noise=noise, hooks=[ProgressHook(report)])
        progress(f"Qwen 解码图片", 92)
        dit.offload()
        return Image.fromarray(gen.decode(out)[0])
