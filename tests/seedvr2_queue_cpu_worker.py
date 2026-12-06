"""Test-only substitutions before the real SeedVR2 probe and Worker entry."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import time

os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image, ImageDraw
from gpu_lease import adopt_worker_lease
from native_seedvr2_image import DIT, VAE, file_sha256, png_size, restore_alpha, target_size
import native_seedvr2_queue_worker as entry
from workbench_lifecycle import atomic_write_json


def fixture_admission(models):
    for folder, (name, _size), exact in (("diffusion_models", DIT, b"fixture-3b"),
                                        ("vae", VAE, b"fixture-vae")):
        if (models / folder / name).read_bytes() != exact:
            raise ValueError("CPU 夹具模型 SHA-256 不符。")


def fixture_render(recipe, source, models, engine, cancelled, source_sha256):
    if not adopt_worker_lease():
        raise RuntimeError("CPU 夹具未收到模拟设备租约。")
    fixture_admission(models)
    if file_sha256(Path(source)) != source_sha256:
        raise ValueError("CPU 夹具的源图 SHA-256 不符。")
    atomic_write_json(Path("cpu_fixture.json"), {"nativeWorker": True, "cpuSubstitution": True,
                                                "modelLoad": False, "cuda": False,
                                                "pid": os.getpid(), "seed": recipe["seed"]})
    if recipe["seed"] == 2:
        raise RuntimeError("CPU 夹具模拟原生加载失败，未进入整模。")
    if recipe["seed"] == 3:
        deadline = time.monotonic() + 8
        while not cancelled() and time.monotonic() < deadline:
            time.sleep(.05)
        if not cancelled():
            raise RuntimeError("CPU 夹具未收到后台取消。")
        return None
    if recipe["seed"] == 4:
        entry.file_sha256 = lambda path: "0" * 64
    shape = target_size(png_size(Path(source), "CPU 夹具来源"), recipe["scale"])
    with Image.open(source) as original:
        if original.mode == "RGBA":
            fixture = original.copy()
            x, y = fixture.width // 2, round(fixture.height * .35)
            ImageDraw.Draw(fixture).rectangle((x - 5, y - 5, x + 5, y + 5), fill=(103, 231, 253, 255))
            return restore_alpha(original, fixture.resize(tuple(shape), Image.Resampling.NEAREST))
    return Image.new("RGB", tuple(shape), "#146a83")


sys.modules["torch"] = SimpleNamespace(version=SimpleNamespace(cuda="cpu-fixture"))
entry.verify_engine_sources = lambda engine: engine
entry.admit_models = fixture_admission
entry.run_image_in_leased_worker = fixture_render
entry.cli()
