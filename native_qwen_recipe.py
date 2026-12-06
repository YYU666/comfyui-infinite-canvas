"""Read the built-in Qwen 2.1 standard 40-step graph for an offline worker."""
import json
import math
import re

STANDARD = "qwen_image_2.1_int8_convrot.safetensors"
ENCODER = "qwen3vl_8b_int8_convrot.safetensors"
VAE = "qwen_image_2.1_vae_bf16.safetensors"
REALISM = "Qwen2.1_Anything2RealCharacters.safetensors"
NATIVE_PROFILE = "reference-reuse-v1"
SPEED_MODES = ("standard", "fast")
DEFAULT_SPEED_MODE = "standard"
STANDARD_PREFIX = "image/H3_Qwen21Edit"
NATIVE_PREFIX = "image/RefMuse_Qwen21Native"
WEIGHT_BYTES = {
    STANDARD: 7256783064, ENCODER: 9350798360, VAE: 675509688, REALISM: 318820200,
}
PROJECT_IMAGE = re.compile(r"assets/[a-f0-9]{64}\.(?:png|jpe?g|webp)|outputs/(?:H3_Image|Qwen21_Image)_[a-f0-9]{32}\.png")


def read_recipe(graph):
    try:
        return _read(graph)
    except (KeyError, TypeError, IndexError, AttributeError) as exc:
        raise ValueError("Qwen 2.1 参考编辑配方不完整。") from exc


def _read(graph):
    expected = {}

    def op(key, kind, **inputs):
        expected[key] = {"class_type": kind, "inputs": inputs}

    weights = graph["model"]["inputs"]["unet_name"]
    if weights != STANDARD:
        raise ValueError("此实例仅接入独立 Qwen 2.1 标准版。")
    cache = graph.get("cache")
    if isinstance(cache, dict) and cache.get("class_type") == "QwenImage21Cache":
        raise ValueError("独立 Qwen 2.1 不兼容旧 CPU 参考缓存。原设置和成品已保留。")
    op("model", "UNETLoader", unet_name=weights, weight_dtype="default")
    op("text", "CLIPLoader", clip_name=ENCODER, type="qwen_image", device="default")
    op("vae", "VAELoader", vae_name=VAE)
    model = ["model", 0]
    strength = None
    if "realism" in graph:
        strength = graph["realism"]["inputs"]["strength_model"]
        if type(strength) not in (int, float) or not math.isfinite(strength):
            raise ValueError("无效的 Qwen LoRA 强度。")
        op("realism", "LoraLoaderModelOnly", model=model, lora_name=REALISM, strength_model=strength)
        model = ["realism", 0]

    enc = graph["encode"]["inputs"]
    prompt, resolution = enc["prompt"], enc["resolution"]
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
        raise ValueError("Qwen 提示词无效。")
    if type(resolution) is not int or not 0 <= resolution <= 4096:
        raise ValueError("Qwen 参考图尺寸无效。")
    pictures, links = [], {}
    for i in range(1, 11):
        key = "source" if i == 1 else "makeup" if i == 2 else f"reference_{i}"
        if key not in graph:
            break
        asset = graph[key]["inputs"]["image"]
        if not isinstance(asset, str) or not PROJECT_IMAGE.fullmatch(asset):
            raise ValueError("Qwen 参考图必须来自当前项目。")
        pictures.append(asset)
        op(key, "LoadImage", image=asset)
        links[f"images.image_{i}"] = [key, 0]
    if not pictures:
        raise ValueError("Qwen 编辑需要参考图。")
    op("encode", "TextEncodeQwenImage21", clip=["text", 0], vae=["vae", 0], prompt=prompt,
       negative_prompt="", resolution=resolution, **links)
    seed, steps = (graph["sample"]["inputs"][key] for key in ("seed", "steps"))
    if type(seed) is not int or not 0 <= seed < 2**53:
        raise ValueError("Qwen 种子无效。")
    if type(steps) is not int or steps != 40:
        raise ValueError("独立 Qwen 2.1 标准版仅支持 40 步。")
    op("sample", "KSampler", model=model, seed=seed, steps=steps, cfg=1, sampler_name="euler",
       scheduler="simple", positive=["encode", 0], negative=["encode", 1], latent_image=["encode", 2], denoise=1)
    op("decode", "VAEDecode", samples=["sample", 0], vae=["vae", 0])
    native = graph["save"]["inputs"].get("filename_prefix") == NATIVE_PREFIX
    op("save", "SaveImage", images=["decode", 0], filename_prefix=NATIVE_PREFIX if native else STANDARD_PREFIX)
    mask_asset = None
    if "paintMask" in graph:
        mask_asset = graph["paintMask"]["asset"]
        if not isinstance(mask_asset, str) or not re.fullmatch(r"assets/[a-f0-9]{64}\.png", mask_asset):
            raise ValueError("局部遮罩必须是项目中的 PNG。")
        expected["paintMask"] = {"asset": mask_asset}
    speed_mode = DEFAULT_SPEED_MODE
    if "speedMode" in graph:
        raw_speed = graph["speedMode"]
        if (
            not isinstance(raw_speed, dict)
            or set(raw_speed.keys()) != {"mode"}
            or raw_speed.get("mode") not in SPEED_MODES
        ):
            raise ValueError("Qwen 推理速度档位无效。")
        speed_mode = raw_speed["mode"]
        expected["speedMode"] = {"mode": speed_mode}
    if json.dumps(expected, sort_keys=True) != json.dumps(graph, sort_keys=True):
        raise ValueError("独立 Qwen 尚不支持该连线、遮罩、裁切或缓存配置。")
    return dict(qwenVariant="standard", prompt=prompt, referenceAssets=pictures, resolution=resolution,
                seed=seed, steps=steps, loraStrength=strength,
                **({"qwenNativeProfile": NATIVE_PROFILE} if native else {}),
                **({"maskAsset": mask_asset} if mask_asset else {}),
                **({"qwenSpeedMode": speed_mode} if speed_mode != DEFAULT_SPEED_MODE else {}))


def reference_size(width, height, resolution):
    ratio = width / height
    sides = (resolution * math.sqrt(ratio), resolution / math.sqrt(ratio)) if resolution else (width, height)
    size = tuple(max(32, round(side / 32) * 32) for side in sides)
    if max(size) > 8192 or math.prod(size) > 18_000_000:
        raise ValueError("Qwen 参考图缩放后尺寸超限。")
    return size
