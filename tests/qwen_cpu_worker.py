"""Replace accelerator primitives only. Run the shipped Qwen worker, adapter and sample call."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workbench_lifecycle import atomic_write_json
import native_krea_turbo as krea


def module(name, **members):
    instance = ModuleType(name)
    instance.__dict__.update(members)
    sys.modules[name] = instance


class CpuGenerator:
    def __init__(self, device):
        assert device == "cpu"

    def manual_seed(self, seed):
        return np.random.default_rng(seed)


class Sampler:
    def __init__(self, *args, **kwargs):
        self.refs = []

    def encode_image(self, pixels):
        self.refs.append(pixels[0, 0].tolist())
        return pixels

    def latent_shape_for(self, w, h):
        self.w, self.h = w, h
        return (1, 4, h // 16, w // 16)

    def sample(self, cond, shape, *, seed, steps, cfg_scale, sampler, sigmas, noise, hooks):
        req = json.loads(Path("request.json").read_bytes())
        trace = dict(pid=os.getpid(), at=time.monotonic(), mock=True, seed=seed, steps=steps, sampler=sampler,
                     cfg=cfg_scale, sigmas=list(map(float, sigmas)), refPixels=self.refs, width=self.w, height=self.h,
                     device=os.environ.get("CUDA_VISIBLE_DEVICES"), references=[r["sha256"] for r in req["pictures"]])
        atomic_write_json(Path("sample-call.json"), trace)
        assert sys.modules["torch"].__name__ == "torch" and trace["device"].startswith("GPU-")
        official = req.get("imageFamily") == krea.MODEL
        expected_steps = 8 if official else 40
        assert steps == expected_steps and seed == 0 and len(sigmas) == expected_steps + 1 and sigmas[-1] == 0 and sampler == "euler"
        if official:
            assert not self.refs and cfg_scale == 1 and (self.w, self.h) == (768, 768)
        if "hold until cancel" in req["prompt"]:
            deadline = time.monotonic() + 14
            while not Path("cancel.requested").exists() and time.monotonic() < deadline:
                time.sleep(.015)
            Path("observed-cancel").touch()
            while not Path("allow-exit").exists() and time.monotonic() < deadline:
                time.sleep(.015)
            raise RuntimeError("controlled Qwen cancellation")
        if "intentional failure" in req["prompt"]:
            raise RuntimeError("controlled Qwen failure")
        if "pause publication" in req["prompt"]:
            deadline = time.monotonic() + 14
            while not Path("allow-output").exists() and time.monotonic() < deadline:
                time.sleep(.015)
            assert Path("allow-output").exists()
        if os.environ.get("REFMUSE_IMAGE_BENCHMARK_CHILD") == "1":
            time.sleep(.06)
        for index in range(steps):
            hooks[0]((index + 1) / steps, index, steps)
        return noise

    def decode(self, noise):
        return [np.full((self.h, self.w, 3), (32, 76, 119), dtype=np.uint8)]


if __name__ == "__main__":
    module("torch", arange=np.arange, tensor=np.array, inference_mode=contextlib.nullcontext,
           float32=np.float32, Generator=CpuGenerator, randn=lambda shape, generator, dtype: generator.standard_normal(shape, dtype=dtype),
           __version__="fixture-torch", version=SimpleNamespace(cuda="fixture-cuda"),
           cuda=SimpleNamespace(mem_get_info=lambda: (8 * 2**30, 8 * 2**30), empty_cache=lambda: None,
                                is_initialized=lambda: True, max_memory_allocated=lambda: 1100,
                                max_memory_reserved=lambda: 1300))
    module("safetensors.torch", load_file=lambda p: {})
    class FakeLoadedModel:
        def __init__(self, *, kind="diffusion_model", **extra):
            self.module = object()
            self.compute_dtype = "fixture-bf16"
            self.device = "cuda" if kind == "diffusion_model" else "cpu"
            for k, v in extra.items():
                setattr(self, k, v)

        def offload(self):
            self.device = "cpu"

    class Loader:
        def __init__(self, **kw): pass
        def load(self, source, kind):
            if kind == "diffusion_model" and Path(source).name == Path(krea.FILES["dit"][0]).name:
                return FakeLoadedModel(kind=kind, spec=SimpleNamespace(family="krea2"), quant_format="fp8_scaled")
            return FakeLoadedModel(kind=kind)
    module("src.platform.runtime.native.engine", NativeGenerator=Sampler, NativeEngineLoader=Loader, Conditioning=SimpleNamespace)
    module("src.platform.runtime.native.kernels.operations", fp8_ops=object())
    module("src.platform.runtime.native.lora", apply_loras=lambda *args, **kw: (1, 0))
    module("src.platform.runtime.native.memory.device_plan", make_device_plan=lambda **kw: None)
    module("src.platform.runtime.native.memory.text_encoder", configure_text_encoder_placement=lambda *args, **kw: None)
    module("src.platform.runtime.native.sampling.hooks", ProgressHook=lambda fn: fn)
    module("src.platform.runtime.native.text_encoders.loader", load_text_encoder=lambda *args, **kw: object())
    module("src.pipelines.pipes.model_loader.qwen_image21.qwen_image21_clip",
           QwenImage21ClipTextEncoder=lambda *args, **kw: SimpleNamespace(encode_prompt=lambda *a, **k: SimpleNamespace(embeds={})))
    request = json.loads(Path("request.json").read_bytes()) if Path("request.json").is_file() else {}
    if request.get("imageFamily") == krea.MODEL:
        def fixture_bytes(role):
            return ("CPU-only Krea fixture " + role).encode()
        krea.FILES = {role: (name, len(fixture_bytes(role)), hashlib.sha256(fixture_bytes(role)).hexdigest())
                      for role, (name, _, _) in krea.FILES.items()}

        def build_sigmas(steps, *, fixed_mu):
            assert steps == 8 and fixed_mu == 1.15
            return np.array([1.0, 0.956723690032959, 0.9045307636260986, 0.8403487801551819,
                             0.7595109343528748, 0.654566764831543, 0.5128441452980042,
                             0.31090107560157776, 0.0], dtype=np.float32)

        def load_text(path, *, device, vision):
            assert Path(path).name == Path(krea.FILES["encoder"][0]).name and device == "cpu" and not vision
            return object()

        module("src.platform.runtime.native.sampling.flow_schedule", build_sigmas=build_sigmas)
        module("src.platform.runtime.native.text_encoders.loader", load_text_encoder=load_text)
        module("src.pipelines.pipes.model_loader.krea2.krea2_clip",
               Krea2ClipTextEncoder=lambda *args, **kw: SimpleNamespace(
                   encode_prompt=lambda *args, **kw: SimpleNamespace(embeds={})))

    import native_h3_worker
    try:
        native_h3_worker.main()
    except Exception as exc:
        atomic_write_json(Path("error.json"), {"message": str(exc)})
        raise
