"""The existing PotionUI Qwen 2.1 standard sampling implementation."""
from contextlib import nullcontext
import gc
import hashlib
import inspect
import math
import os
from pathlib import Path

from image_benchmark_capture import CHILD_FLAG, child_phase, child_torch, emit_child, stat_key
from native_int8_convrot import (
    Int8ConvRotFastPath,
    clear_caches as clear_convrot_caches,
    int8_convrot_fast_enabled,
    int8_convrot_triton_enabled,
)
from native_qwen_acceleration import (
    configure_attention_backend,
    configure_fused_elementwise,
    observe_step_cache_stats,
    prepare_step_cache_for_generator,
    resolve_speed_mode,
)
from native_qwen_convrot_cache import GIB, ConvRotStepProbe, experiment_budget
from native_qwen_recipe import NATIVE_PROFILE, REALISM, STANDARD, VAE, reference_size
from native_qwen_reference_cache import ReferenceCache, cache_key

KEEP_DIT_ON_DECODE_ENV = "REFMUSE_QWEN_KEEP_DIT_ON_DECODE"
CACHE_ENCODER_ENV = "REFMUSE_QWEN_CACHE_ENCODER"
DECODE_SAFETY_MARGIN_GIB = 1.5


def simple_sigmas(torch, steps, mu):
    grid = torch.arange(1, 10001, dtype=torch.float32) / 10000
    shift = math.exp(mu)
    shifted = shift / (shift + (1 / grid - 1))
    return [float(shifted[-1 - int(i * (10000 / steps))]) for i in range(steps)] + [0.]


def _safe_file_fingerprint(path: Path):
    resolved = path.resolve(strict=True)
    return (str(resolved), stat_key(resolved))


def _offload_component(component) -> bool:
    if component is None:
        return False
    offload = getattr(component, "offload", None)
    if callable(offload):
        offload()
        return True
    module = getattr(component, "module", None)
    if module is not None and hasattr(module, "to"):
        module.to("cpu")
        return True
    return False


def _is_component_on_cuda(component) -> bool:
    if component is None:
        return False
    dev = getattr(component, "device", None)
    if dev is not None and str(dev).startswith("cuda"):
        return True
    if bool(getattr(component, "is_streaming", False)):
        return True
    module = getattr(component, "module", None)
    if module is not None and hasattr(module, "parameters"):
        try:
            first = next(module.parameters())
            return str(first.device).startswith("cuda")
        except (StopIteration, AttributeError):
            pass
    return False


def _should_cache_encoder(env=None) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get(CACHE_ENCODER_ENV, "auto")).strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    try:
        import psutil
        # Keep the ~9.35 GB Qwen3-VL encoder resident in host RAM when sufficient RAM exists.
        return psutil.virtual_memory().total >= 24 * GIB
    except Exception:
        return True


class PersistentQwenState:
    """In-process cached Qwen 2.1 components for the persistent offline image worker."""

    def __init__(self):
        self.encoder = None
        self.encoder_key = None
        self.clip = None
        self.dit = None
        self.dit_key = None
        self.lora_key = None
        self.vae = None
        self.vae_key = None
        self.gpu_resident = False
        self.last_cache_hits = {}
        self.offload_count = 0

    def is_gpu_resident(self) -> bool:
        return bool(
            self.gpu_resident
            or _is_component_on_cuda(self.dit)
            or _is_component_on_cuda(self.vae)
            or _is_component_on_cuda(self.encoder)
        )

    def summary(self) -> dict:
        return {
            "gpu_resident": self.is_gpu_resident(),
            "encoder_cached": self.encoder is not None,
            "dit_cached": self.dit is not None,
            "vae_cached": self.vae is not None,
            "lora_key": self.lora_key is not None,
            "offload_count": self.offload_count,
        }

    def offload_gpu(self) -> bool:
        """Move any cached GPU models to CPU and empty CUDA cache without dropping CPU weights."""
        had_any = self.is_gpu_resident()
        for comp in (self.dit, self.vae, self.encoder):
            try:
                _offload_component(comp)
            except Exception:
                pass
        self.gpu_resident = False
        clear_convrot_caches()
        gc.collect()
        try:
            import sys
            torch = sys.modules.get("torch")
            if torch is not None and hasattr(torch, "cuda") and hasattr(torch.cuda, "empty_cache"):
                torch.cuda.empty_cache()
        except Exception:
            pass
        if had_any:
            self.offload_count += 1
        return had_any

    def clear_all(self) -> None:
        self.offload_gpu()
        for comp in (self.dit, self.vae, self.encoder):
            unload = getattr(comp, "unload", None)
            if callable(unload):
                try:
                    unload()
                except Exception:
                    pass
        self.encoder = None
        self.encoder_key = None
        self.clip = None
        self.dit = None
        self.dit_key = None
        self.lora_key = None
        self.vae = None
        self.vae_key = None
        clear_convrot_caches()
        gc.collect()
        try:
            import sys
            torch = sys.modules.get("torch")
            if torch is not None and hasattr(torch, "cuda") and hasattr(torch.cuda, "empty_cache"):
                torch.cuda.empty_cache()
        except Exception:
            pass


def can_keep_dit_for_decode(
    gen,
    latents,
    torch_mod,
    *,
    safety_margin_gib: float = DECODE_SAFETY_MARGIN_GIB,
    env=None,
) -> bool:
    """Return True when live free VRAM can decode untiled without offloading the DiT."""
    source = os.environ if env is None else env
    override = str(source.get(KEEP_DIT_ON_DECODE_ENV, "")).strip().lower()
    if override in {"0", "false", "no", "off"}:
        return False
    device = getattr(getattr(gen, "device_plan", None), "vae_device", "cuda")
    try:
        free_bytes, _total_bytes = torch_mod.cuda.mem_get_info()
        free_gb = float(free_bytes) / GIB
    except Exception:
        return False

    fits_fn = getattr(gen, "_causal3d_decode_fits", None)
    if callable(fits_fn):
        try:
            if not bool(fits_fn(latents, device)):
                return False
        except Exception:
            return False

    need_fn = getattr(gen, "_decode_need_gb", None)
    need_gb = None
    if callable(need_fn):
        try:
            need_gb = float(need_fn(latents))
        except Exception:
            need_gb = None
    if need_gb is None:
        try:
            shape = latents.shape
            h, w = int(shape[-2]), int(shape[-1])
            frames = int(shape[2]) if len(shape) == 5 else 1
            spike_gb = (h * w * frames * 1.2) / 1024.0 + 1.0
            vae_gb = float(getattr(getattr(gen, "vae", None), "estimated_vram_gb", 0.0) or 0.7)
            need_gb = spike_gb + vae_gb
        except Exception:
            return False

    return free_gb >= (need_gb + float(safety_margin_gib))


def lookup_cached_reference(
    gen,
    ref_cache,
    identity,
    references,
    index: int,
    image_size: tuple[int, int],
    *,
    dtype,
    device,
    force_tiled: bool = False,
):
    """Pre-check ReferenceCache before gen.encode_image() to skip VAE upload/preprocess on hit."""
    if force_tiled or ref_cache is None or dtype is None:
        return None
    is_causal3d = getattr(gen, "_is_causal3d_vae", None)
    if callable(is_causal3d):
        try:
            if not bool(is_causal3d()):
                return None
        except Exception:
            return None
    try:
        shape = gen.latent_shape_for(image_size[0], image_size[1])
    except Exception:
        return None
    key = cache_key(identity, references, index)
    latent = ref_cache.lookup(key, shape, dtype)
    if latent is None:
        return None
    return latent.to(device=device)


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


def _load_fp8_linear_type():
    try:
        from src.platform.runtime.native.kernels.fp8_linear import Fp8ScaledLinear
        return Fp8ScaledLinear
    except Exception:
        return None


def generate_variant(request, progress, *, state: PersistentQwenState | None = None):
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

    te_budget = max(1, torch.cuda.mem_get_info()[0] / 2**30 - 4)
    configure_text_encoder_placement("auto", vram_budget_gb=te_budget)
    root = Path(request["models"])
    encoder_path = Path(request["encoder"])
    dit_path = root / "diffusion_models" / STANDARD
    vae_path = root / "vae" / VAE
    lora_strength = request["loraStrength"]
    lora_path = (root / "loras" / REALISM) if lora_strength else None

    cache_hits = {"encoder": False, "dit": False, "vae": False}
    use_int8_fast = int8_convrot_fast_enabled(os.environ)
    use_int8_triton = int8_convrot_triton_enabled(os.environ)
    fast_path = Int8ConvRotFastPath(torch, use_triton=use_int8_triton) if use_int8_fast else None
    linear_type = _load_fp8_linear_type() if use_int8_fast else None

    progress("Qwen 正在编码提示词与参考图", 8)
    with torch.inference_mode():
        encoder_key = _safe_file_fingerprint(encoder_path) if state is not None else None
        if state is not None and state.encoder is not None and state.encoder_key == encoder_key:
            encoder = state.encoder
            clip = state.clip if state.clip is not None else QwenImage21ClipTextEncoder(encoder, device="cuda")
            state.clip = clip
            cache_hits["encoder"] = True
        else:
            if state is not None and state.encoder is not None:
                _offload_component(state.encoder)
                state.encoder = None
                state.clip = None
                state.encoder_key = None
                gc.collect()
            with child_phase("model_load_ms"):
                encoder = load_text_encoder(encoder_path, operations=fp8_ops, device="cpu", vision=True)
            clip = QwenImage21ClipTextEncoder(encoder, device="cuda")
            if state is not None and _should_cache_encoder(os.environ):
                state.encoder = encoder
                state.clip = clip
                state.encoder_key = encoder_key

        rgb = [Image.alpha_composite(Image.new("RGBA", im.size, "white"), im).convert("RGB") for im in images]
        encoder_module = getattr(encoder, "module", None)
        encoder_ctx = (
            fast_path.install(encoder_module, linear_type=linear_type)
            if (fast_path is not None and encoder_module is not None)
            else nullcontext()
        )
        try:
            with child_phase("vision_text_ms", synchronize=torch), encoder_ctx:
                try:
                    cond = clip.encode_prompt(request["prompt"], "", images=rgb, do_classifier_free_guidance=False).embeds
                except Exception as exc:
                    oom_type = getattr(torch, "OutOfMemoryError", None)
                    is_oom = (oom_type is not None and isinstance(exc, oom_type)) or "out of memory" in str(exc).lower()
                    if state is not None and state.dit is not None and is_oom:
                        _offload_component(state.dit)
                        state.gpu_resident = False
                        _offload_component(state.vae)
                        gc.collect()
                        torch.cuda.empty_cache()
                        retry_budget = max(1, torch.cuda.mem_get_info()[0] / 2**30 - 4)
                        configure_text_encoder_placement("auto", vram_budget_gb=retry_budget)
                        cond = clip.encode_prompt(request["prompt"], "", images=rgb, do_classifier_free_guidance=False).embeds
                    else:
                        raise
        finally:
            try:
                _offload_component(encoder)
            except Exception:
                pass
            if state is not None and state.encoder is encoder:
                del images
            else:
                del encoder, clip, images
            gc.collect()
            torch.cuda.empty_cache()

        dit_key = _safe_file_fingerprint(dit_path) if state is not None else None
        lora_key = (
            (_safe_file_fingerprint(lora_path), float(lora_strength))
            if (state is not None and lora_path is not None)
            else None
        )
        vae_key = _safe_file_fingerprint(vae_path) if state is not None else None

        dit_reused = bool(
            state is not None
            and state.dit is not None
            and state.dit_key == dit_key
            and state.lora_key == lora_key
        )
        if not dit_reused and state is not None and state.dit is not None:
            # Release the previous resident DiT BEFORE measuring free VRAM for the new budget.
            _offload_component(state.dit)
            state.dit = None
            state.dit_key = None
            state.lora_key = None
            gc.collect()
            torch.cuda.empty_cache()

        free_after_te_gb = torch.cuda.mem_get_info()[0] / 2**30
        dit_resident_gb = (
            float(getattr(state.dit, "estimated_vram_gb", 0.0) or 0.0)
            if (dit_reused and _is_component_on_cuda(state.dit))
            else 0.0
        )
        budget = max(1, free_after_te_gb + dit_resident_gb - 4)

        progress("Qwen 加载扩散权重与 VAE", 19)
        loader = None
        if dit_reused:
            dit = state.dit
            cache_hits["dit"] = True
        else:
            with child_phase("model_load_ms"):
                loader = NativeEngineLoader(device="cuda", vram_gb=budget, fp8_quantize="off")
                dit = loader.load(dit_path, "diffusion_model")
                if lora_strength:
                    state_dict = load_file(str(lora_path))
                    count, rejected = apply_loras(dit.module, [(state_dict, lora_strength)], runtime_only=True)
                    if not count or rejected:
                        raise ValueError(f"Qwen LoRA 匹配不完整：已作用 {count} 层，未匹配 {len(rejected)} 项。")
                    progress(f"LoRA 已作用于 {count} 个权重", 23)
                    del state_dict
            if state is not None:
                state.dit = dit
                state.dit_key = dit_key
                state.lora_key = lora_key

        vae_reused = bool(state is not None and state.vae is not None and state.vae_key == vae_key)
        if vae_reused:
            vae = state.vae
            cache_hits["vae"] = True
        else:
            if state is not None and state.vae is not None:
                _offload_component(state.vae)
                state.vae = None
                state.vae_key = None
                gc.collect()
            with child_phase("model_load_ms"):
                if loader is None:
                    loader = NativeEngineLoader(device="cuda", vram_gb=budget, fp8_quantize="off")
                vae = loader.load(vae_path, "vae")
            if state is not None:
                state.vae = vae
                state.vae_key = vae_key

        if state is not None:
            state.last_cache_hits = dict(cache_hits)
            emit_child(cache_hits=dict(cache_hits))

        child_torch(torch, compute_dtype=getattr(dit, "compute_dtype", None),
                    vae_dtype=getattr(vae, "compute_dtype", None))

        generator = NativeGenerator
        cache = request.get("referenceCache")
        observations = ["unknown"] * len(rgb)
        ref_cache_obj = None
        ref_identity = None
        ref_records = None
        if cache and stat_key(vae_path) == tuple(cache["vaeStamp"]):
            locations = (inspect.getfile(NativeGenerator), inspect.getfile(type(vae.module)))
            ref_identity = {
                "vae": cache["vaeSha256"],
                "dtype": str(vae.compute_dtype),
                "device": os.environ.get("CUDA_VISIBLE_DEVICES"),
                "torch": str(torch.__version__),
                "cuda": torch.version.cuda,
                "pillow": pillow_version,
                "engine": [hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in locations],
            }
            ref_records = [
                (record["sha256"], image.size, hashlib.sha256(image.tobytes()).hexdigest())
                for record, image in zip(request["pictures"], rgb, strict=True)
            ]
            ref_cache_obj = ReferenceCache(cache["root"])
            generator = reference_generator(NativeGenerator, ref_cache_obj, ref_identity, ref_records, observations)

        device_plan = make_device_plan(preferred="cuda")
        gen = generator(dit, None, vae, device_plan, vram_gb=budget)
        vae_device = getattr(device_plan, "vae_device", "cuda")
        vae_dtype = getattr(vae, "compute_dtype", None)
        force_tiled = bool(request.get("forceTiledVae"))

        latents = []
        for i, image in enumerate(rgb, 1):
            progress(f"Qwen 编码参考图 {i}/{len(rgb)}", 25)
            idx = i - 1
            if generator is not NativeGenerator:
                gen.reference_index = idx
            with child_phase("reference_vae_ms", synchronize=torch):
                cached_latent = None
                if ref_cache_obj is not None:
                    cached_latent = lookup_cached_reference(
                        gen,
                        ref_cache_obj,
                        ref_identity,
                        ref_records,
                        idx,
                        image.size,
                        dtype=vae_dtype,
                        device=vae_device,
                        force_tiled=force_tiled,
                    )
                if cached_latent is not None:
                    observations[idx] = "whole-hit"
                    latents.append(cached_latent)
                else:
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

        dit_fast_ctx = (
            fast_path.install(dit.module, linear_type=linear_type)
            if (fast_path is not None and hasattr(dit, "module"))
            else nullcontext()
        )
        requested_speed, requested_fbcache, initial_speed_fallback = resolve_speed_mode(request, os.environ)
        step_cache_options, speed_telemetry = prepare_step_cache_for_generator(
            gen, dit, requested_speed, requested_fbcache, initial_fallback=initial_speed_fallback,
        )

        sampled = False
        attn_telemetry = None
        fused_telemetry = None
        try:
            with (
                configure_attention_backend(os.environ) as attn_info,
                configure_fused_elementwise(os.environ) as fused_info,
                observe_step_cache_stats(dit, speed_telemetry),
                child_phase("sample_ms", synchronize=torch),
                operands,
                dit_fast_ctx,
            ):
                attn_telemetry = attn_info
                fused_telemetry = fused_info
                sample_kwargs = dict(
                    seed=request["seed"],
                    steps=steps,
                    cfg_scale=1,
                    sampler="euler",
                    sigmas=torch.tensor(sigmas),
                    noise=noise,
                    hooks=hooks,
                )
                if step_cache_options is not None:
                    try:
                        out = gen.sample(
                            Conditioning(cond=cond),
                            shape,
                            step_cache_options=step_cache_options,
                            **sample_kwargs,
                        )
                    except TypeError as exc:
                        if "step_cache" not in str(exc):
                            raise
                        speed_telemetry.update(
                            speed_mode_active="standard",
                            fbcache_enabled=False,
                            fbcache_options=None,
                            fbcache_fallback_reason=f"runtime_type_error:{str(exc)[:120]}",
                        )
                        out = gen.sample(Conditioning(cond=cond), shape, **sample_kwargs)
                else:
                    out = gen.sample(Conditioning(cond=cond), shape, **sample_kwargs)
            sampled = True
        finally:
            if probe is not None:
                emit_child(convrot_operand_cache=probe.receipt(sampled))
            if fast_path is not None:
                emit_child(int8_convrot=fast_path.receipt())
            if attn_telemetry is not None:
                emit_child(attention_backend=attn_telemetry)
            if fused_telemetry is not None:
                emit_child(fused_elementwise=fused_telemetry)
            emit_child(speed_mode=speed_telemetry)

        progress("Qwen 解码图片", 92)
        del cond, latents, noise
        if hasattr(torch, "cuda") and hasattr(torch.cuda, "empty_cache"):
            torch.cuda.empty_cache()
        skip_offload = can_keep_dit_for_decode(gen, out, torch)
        if not skip_offload:
            dit.offload()
            if hasattr(torch, "cuda") and hasattr(torch.cuda, "empty_cache"):
                torch.cuda.empty_cache()
        emit_child(dit_offload_skipped=skip_offload)
        with child_phase("decode_ms", synchronize=torch):
            result_img = Image.fromarray(gen.decode(out)[0])
        del out

        if state is not None:
            # Keep DiT resident when decode skipped offload; offload VAE so next run's TE has headroom.
            _offload_component(vae)
            # Reflect actual device residency (handles decode()-internal OOM offload fallback).
            state.gpu_resident = _is_component_on_cuda(dit)
        if hasattr(torch, "cuda") and hasattr(torch.cuda, "empty_cache"):
            torch.cuda.empty_cache()
        return result_img
