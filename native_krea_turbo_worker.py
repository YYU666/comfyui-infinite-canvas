"""Official Krea 2 Turbo FP8 generation inside the existing leased image Worker."""

import gc
import hashlib
import struct
from pathlib import Path

import native_krea_turbo as krea
from image_benchmark_capture import child_phase, child_torch


def generate(request, progress):
    import torch
    from PIL import Image
    from src.pipelines.pipes.model_loader.krea2.krea2_clip import Krea2ClipTextEncoder
    from src.platform.runtime.native.engine import Conditioning, NativeEngineLoader, NativeGenerator
    from src.platform.runtime.native.memory.device_plan import make_device_plan
    from src.platform.runtime.native.memory.text_encoder import configure_text_encoder_placement
    from src.platform.runtime.native.sampling.flow_schedule import build_sigmas
    from src.platform.runtime.native.sampling.hooks import ProgressHook
    from src.platform.runtime.native.text_encoders.loader import load_text_encoder

    assets = request["modelAssets"]
    krea.verify_worker_assets(assets)
    if (request["steps"], request["width"], request["height"]) != (krea.STEPS, krea.WIDTH, krea.HEIGHT):
        raise ValueError("官方 Krea Worker 收到不匹配的采样配方。")
    sigmas = build_sigmas(krea.STEPS, fixed_mu=krea.MU)
    schedule_hash = hashlib.sha256(struct.pack("<9f", *sigmas.tolist())).hexdigest()
    if schedule_hash != krea.SIGMAS_SHA256:
        raise ValueError("官方 Krea Turbo 调度序列与固定配方不符。")

    budget = max(1, torch.cuda.mem_get_info()[0] / 2**30 - 4)
    configure_text_encoder_placement("auto", vram_budget_gb=budget)
    with torch.inference_mode():
        progress("官方 Krea Turbo 编码提示词", 8)
        with child_phase("model_load_ms"):
            encoder = load_text_encoder(Path(assets["encoder"]["path"]), device="cpu", vision=False)
        clip = Krea2ClipTextEncoder(encoder, device="cuda")
        with child_phase("vision_text_ms", synchronize=torch):
            cond = clip.encode_prompt(request["prompt"], "", do_classifier_free_guidance=False).embeds
        del encoder, clip
        gc.collect()
        torch.cuda.empty_cache()

        progress("官方 Krea Turbo 加载扩散权重与 VAE", 19)
        with child_phase("model_load_ms"):
            loader = NativeEngineLoader(device="cuda", vram_gb=budget, fp8_quantize="off")
            dit = loader.load(Path(assets["dit"]["path"]), "diffusion_model")
            if dit.spec.family != "krea2" or dit.quant_format != "fp8_scaled":
                raise ValueError("PotionUI 未识别官方 Krea Turbo FP8 原生模型。")
            vae = loader.load(Path(assets["vae"]["path"]), "vae")
        child_torch(torch, compute_dtype=getattr(dit, "compute_dtype", None),
                    vae_dtype=getattr(vae, "compute_dtype", None))
        gen = NativeGenerator(dit, None, vae, make_device_plan(preferred="cuda"), vram_gb=budget)
        shape = gen.latent_shape_for(request["width"], request["height"])
        noise = torch.randn(shape, generator=torch.Generator("cpu").manual_seed(request["seed"]), dtype=torch.float32)

        def report(fraction, index, total):
            progress(f"官方 Krea Turbo 采样 {index + 1}/{total}", round(28 + 62 * fraction))

        with child_phase("sample_ms", synchronize=torch):
            out = gen.sample(Conditioning(cond=cond), shape, seed=request["seed"], steps=krea.STEPS,
                             cfg_scale=krea.CFG, sampler="euler", sigmas=sigmas, noise=noise,
                             hooks=[ProgressHook(report)])
        progress("官方 Krea Turbo 解码图片", 92)
        dit.offload()
        with child_phase("decode_ms", synchronize=torch):
            image = Image.fromarray(gen.decode(out)[0])
    krea.verify_worker_assets(assets)
    return image
