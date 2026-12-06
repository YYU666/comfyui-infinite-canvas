"""Pika Flex recipes for saved first frames and multimodal references."""
import hashlib
import re
from functools import lru_cache
from fractions import Fraction
from pathlib import Path
from stat import S_ISREG

from native_h3_first_frame import read_verified
from video_edit_ffmpeg import Runner, probe

FIRST = "pika-h3-flex-fl2va-first-480p-6step-v1"
MOTION = "pika-h3-flex-ref2va-motion-480p-6step-v1"
RECIPES = {FIRST: ("frames", ("image",)), MOTION: ("reference", ("image", "video", "audio"))}
SIZE = 1956172304
ADAPTERS = {
    FIRST: ("pika_h3_flex_fl2va_v1_bf16.safetensors",
            "cc5453aeecd6189468409003fe4cf1b57e52ff3a830a0a154b87decbe07358b7"),
    MOTION: ("pika_h3_flex_ref2va_v1_bf16.safetensors",
             "de3745ceb7d8d5c20898dd8fa3a05f1c0b00089ccd55297b2a8bab95c766b0e0"),
}
EXTENSIONS = {"image": "png|jpe?g|webp", "video": "mp4", "audio": "m4a|wav|mp3|aac"}
OUTPUT_MEDIA = {"image": r"(?:H3_Image|Qwen21_Image|H3_SeedVR2_Image)_[a-f0-9]{32}\.png",
                "video": r"H3_Video_[a-f0-9]{32}\.mp4", "audio": "(?!)"}
VIDEO_SIGMAS = "1.0, 0.972973, 0.923077, 0.8, 0.571429, 0.333333, 0.0"
AUDIO_SIGMAS = "1.0, 0.9, 0.75, 0.5, 0.25, 0.111111, 0.0"
LABELS = {"image": "<Picture 1>", "video": "<Video 1>", "audio": "<Audio 1>"}


def asset_binding(binding, kind):
    if not isinstance(binding, dict) or set(binding) != {"sourceNodeId", "assetPath", "sha256"}:
        raise ValueError("Pika 需要已保存的项目素材、节点和 SHA-256。")
    node, asset, digest = (binding[k] for k in ("sourceNodeId", "assetPath", "sha256"))
    if (not isinstance(node, str) or not 0 < len(node) <= 200 or not isinstance(asset, str)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("Pika 素材标识无效。")
    if not re.fullmatch(rf"assets/{digest}\.(?:{EXTENSIONS[kind]})|outputs/{OUTPUT_MEDIA[kind]}", asset):
        raise ValueError(f"Pika 素材路径或摘要不匹配：{asset}")
    return dict(binding)


def parse(request, base_weights):
    recipe_id = request.get("nativeVideoRecipe")
    if recipe_id not in RECIPES:
        raise ValueError("未知 Pika 配方。")
    mode, kinds = RECIPES[recipe_id]
    if set(request) != {"nativeVideoRecipe", "prompt", "seed", "ratio", "inputs"} or request["ratio"] not in ("16:9", "9:16"):
        raise ValueError("Pika 六步使用 16:9 或 9:16 的 480P、124 帧和 24fps。")
    inputs = request["inputs"]
    if not isinstance(inputs, dict) or set(inputs) != set(kinds):
        raise ValueError("Pika 需要连接指定的首帧，或各一份人物图片、动作视频和原音轨。")
    weights = dict(base_weights, lora=ADAPTERS[recipe_id][0])
    if recipe_id == MOTION:
        weights["model"] = "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
    width, height = (832, 480) if request["ratio"] == "16:9" else (480, 832)
    return dict(recipeId=recipe_id, prompt=request["prompt"], seed=request["seed"], mode=mode, ratio=request["ratio"],
                width=width, height=height, frames=124, fps=24, steps=6, sampler="lcm", scheduler="simple",
                shiftVideo=12, shiftAudio=3, loraStrength=1.0, weights=weights,
                inputs={kind: asset_binding(inputs[kind], kind) for kind in kinds})


def file_identity(path):
    stat = path.stat()
    if not S_ISREG(stat.st_mode):
        raise ValueError(f"不是常规文件：{path}")
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@lru_cache(maxsize=48)
def _digest(path, identity):
    with path.open("rb") as stream:
        value = hashlib.file_digest(stream, "sha256").hexdigest()
    if file_identity(path) != identity:
        raise ValueError(f"文件在核验期间发生变化：{path}")
    return value


def verified_digest(path):
    return _digest(path, file_identity(path))


def reference_prompt(plan, canvas):
    nodes = {node["id"]: node["data"] for node in canvas["nodes"] if node["type"] == "media"}
    replacements = {}
    for kind, binding in plan["inputs"].items():
        node = nodes.get(binding["sourceNodeId"], {})
        if title := node.get("title"):
            replacements["@" + title] = LABELS[kind]
        if tag := node.get("refTag"):
            replacements[tag] = LABELS[kind]
    if not replacements:
        return plan["prompt"]
    tokens = sorted(replacements, key=len, reverse=True)
    return re.sub("|".join(map(re.escape, tokens)), lambda match: replacements[match[0]], plan["prompt"])


def check_media(path, kind, digest):
    if verified_digest(path) != digest:
        raise ValueError(f"Pika 素材 SHA-256 不一致：{path}")
    if kind == "image":
        read_verified(path, digest)
        return
    _validate_av(path, file_identity(path), kind)


@lru_cache(maxsize=24)
def _validate_av(path, identity, kind):
    if identity[2] > 128 * 1024 * 1024:
        raise ValueError(f"参考素材超过 128 MiB：{path}")
    runner = Runner()
    media = probe(runner, path, max_read_seconds=6)
    duration = Fraction(124, 24)
    if kind == "video":
        if (media["frameCount"] != 124 or media["frameTimebase"] != Fraction(1, 24)
                or not 32 <= media["width"] <= 1920 or not 32 <= media["height"] <= 1920):
            raise ValueError(f"动作视频应是 124 帧恒定 24fps，尺寸范围 32–1920 像素：{path}")
    elif (media["frameCount"] or media["audioOffset"] != 0 or media["audioDuration"] is None
          or abs(media["audioDuration"] - duration) > Fraction(1, 24)):
        raise ValueError(f"原曲需要独立且与 124 帧动作片等长的音轨：{path}")
    if kind == "audio":
        try:
            runner.run(["-i", str(path), "-map", "0:a:0", "-c", "copy",
                        "-f", "mp4", "-movflags", "+empty_moov", "-"], timeout=15)
        except (OSError, ValueError, RuntimeError) as error:
            raise ValueError(f"原曲音轨无法直接封装为 MP4：{path}") from error
    if file_identity(path) != identity:
        raise ValueError(f"素材在核验期间发生变化：{path}")


def staged_path(folder, kind, binding):
    return folder / ("input-" + kind + Path(binding["assetPath"]).suffix)


def stage_inputs(store, project, plan, folder, cancel):
    for kind, binding in plan.get("inputs", {}).items():
        source = store.asset_file(project, binding["assetPath"])
        target = staged_path(folder, kind, binding)
        with source.open("rb") as src, target.open("xb") as dest:
            while not cancel.is_set() and (chunk := src.read(1024 * 1024)):
                dest.write(chunk)
        if cancel.is_set():
            return
        check_media(target, kind, binding["sha256"])
