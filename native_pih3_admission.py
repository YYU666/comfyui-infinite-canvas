"""Admission for the pi-H3 1.5 native VAE four-step release layout."""
import json
import os
from pathlib import Path
import re

from native_h3_pika import asset_binding, verified_digest

RECIPE = "pi-h3-1.5-fl2va-first-480p-4step-v1"
ADAPTER = "pi_h3_1_5_4step_adapter"
ADAPTER_BYTES = 503383808
ADAPTER_SHA256 = "5cef4a7638cca4d8f0d2c26cc33ae02c3180ff7645d30d4bbb80b077ec4e0e65"
# Released Diffusers-layout component payloads, excluding JSON and the AdaLN sidecar.
SHARDS = {
    "transformer": ("diffusion_pytorch_model", 14, 40235439376),
    "text_encoder": ("model", 12, 52481511880),
    "vae": ("diffusion_pytorch_model", 3, 10415558888),
}


def plan(request):
    if (set(request) != {"nativeVideoRecipe", "prompt", "seed", "ratio", "inputs"}
            or request["ratio"] not in ("16:9", "9:16") or not isinstance(request["inputs"], dict)
            or set(request["inputs"]) != {"image"}):
        raise ValueError("pi-H3 1.5 四步需要一张已保存首帧和 480P 画幅。")
    return dict(recipeId=RECIPE, mode="frames", ratio=request["ratio"], prompt=request["prompt"], seed=request["seed"],
                steps=4, inputs={"image": asset_binding(request["inputs"]["image"], "image")})


def _size(path):
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _require(path, expected=None):
    size = _size(path)
    return [] if size and (expected is None or size == expected) else [
        str(path) if expected is None else f"{path}（实际 {size} 字节，需要 {expected} 字节）"]


def missing(python, models, *, verify=False):
    base = Path(os.environ.get("REFMUSE_PI_H3_BASE") or models / "MiniMax-H3-Pruned")
    adapter = Path(os.environ.get("REFMUSE_PI_H3_ADAPTER") or models / ADAPTER)
    if not base.is_absolute() or not adapter.is_absolute():
        return ["REFMUSE_PI_H3_BASE、REFMUSE_PI_H3_ADAPTER 需要绝对路径"]
    problems = _require(python)
    for component, (prefix, count, expected) in SHARDS.items():
        folder = base / component
        index_path = folder / f"{prefix}.safetensors.index.json"
        problems.extend(_require(folder / "config.json"))
        if not _size(index_path):
            problems.append(str(index_path))
            continue
        try:
            if _size(index_path) > 8 * 1024 * 1024:
                raise ValueError()
            shards = set(json.loads(index_path.read_bytes())["weight_map"].values())
            if len(shards) != count or not all(re.fullmatch(rf"{prefix}-\d{{5}}-of-{count:05d}\.safetensors", s) for s in shards):
                raise ValueError()
        except (OSError, KeyError, AttributeError, TypeError, ValueError):
            problems.append(f"{index_path}（分片索引无效）")
            continue
        paths = [folder / shard for shard in sorted(shards)]
        problems.extend(str(path) for path in paths if not _size(path))
        total = sum(map(_size, paths))
        if total != expected:
            problems.append(f"{folder}（实际 {total} 字节，需要 {expected} 字节）")
    for name in ("audio_vae/config.json", "tokenizer/tokenizer.json", "processor/preprocessor_config.json"):
        problems.extend(_require(base / name))
    problems.extend(_require(base / "audio_vae/diffusion_pytorch_model.safetensors", 605429340))
    problems.extend(_require(adapter / "config.json"))
    weights = adapter / "diffusion_pytorch_model.safetensors"
    problems.extend(_require(weights, ADAPTER_BYTES))
    if verify and _size(weights) == ADAPTER_BYTES:
        try:
            valid = verified_digest(weights) == ADAPTER_SHA256
        except (OSError, ValueError):
            valid = False
        if not valid:
            problems.append(f"{weights}（无法核对 SHA-256 或与四步发行版不符）")
    problems.append("pi-H3 1.5 四步原生加载器尚未通过设备验收")
    return problems
