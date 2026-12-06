"""Validated job contract and transparency policy for native SeedVR2 images."""
import hashlib
import re
from pathlib import Path

from PIL import Image, ImageFilter

BACKEND = "native-seedvr2-image"
RECIPE = "seedvr2-image-apt-v1"
ASSET = re.compile(r"assets/([a-f0-9]{64})\.png")
SOURCE_OUTPUT = re.compile(r"outputs/(?:H3_Image|Qwen21_Image|H3_SeedVR2_Image)_[a-f0-9]{32}\.png")
REQUEST = re.compile(r"[a-f0-9]{32}")
MODEL = "seedvr2_3b"
DIT = ("seedvr2_3b_int8_convrot.safetensors", 3458259704)
VAE = ("seedvr2_ema_vae_fp16.safetensors", 501324814)


def file_sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def scope(payload):
    project, node, request = (payload.get(key) for key in ("projectId", "nodeId", "requestId"))
    if (not isinstance(project, str) or not re.fullmatch(r"prj_[A-Za-z0-9_-]{1,96}", project)
            or not isinstance(node, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", node)
            or not isinstance(request, str) or not REQUEST.fullmatch(request)):
        raise ValueError("图片二采的项目、原节点或提交标识无效。")
    return project, node, request


def read_workflow(workflow):
    required = {"recipe", "sourceNodeId", "sourceAsset", "model", "scale", "seed"}
    if (not isinstance(workflow, dict) or set(workflow) != required or workflow["recipe"] != RECIPE
            or not isinstance(workflow["sourceNodeId"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", workflow["sourceNodeId"])
            or not isinstance(workflow["sourceAsset"], str) or not (ASSET.fullmatch(workflow["sourceAsset"]) or SOURCE_OUTPUT.fullmatch(workflow["sourceAsset"]))
            or workflow["model"] != MODEL
            or type(workflow["scale"]) not in (int, float) or workflow["scale"] not in (1.5, 2)
            or type(workflow["seed"]) is not int or not 0 <= workflow["seed"] < 2**53):
        raise ValueError("独立图片二采仅支持 SeedVR2 3B、已保存的项目 PNG、固定倍率和非负整数种子。")
    return workflow


def read_source(store, job):
    """Check the saved intent, the active canvas link and the immutable source."""
    project_id, node_id, request = scope(job)
    recipe = read_workflow(job["workflow"])
    store.native_output_folder(project_id, check_writable=True)
    canvas = store.get(project_id)["canvas"]
    nodes = {node["id"]: node for node in canvas["nodes"]}
    generator = nodes.get(node_id, {}).get("data", {})
    target = nodes.get(node_id, {})
    source = nodes.get(recipe["sourceNodeId"], {})
    scale, seed = generator.get("imageScale"), generator.get("seed")
    settings = (generator.get("upscaleModel") or MODEL,
                1.5 if scale is None else scale, 42 if seed is None else seed)
    guides = [edge["source"] for edge in canvas["edges"]
              if edge["target"] == node_id and edge.get("targetHandle") == "guide"]
    if (target.get("type") != "generator" or generator.get("mode") != "imageUpscale"
            or generator.get("shotId") or generator.get("randomSeed")
            or generator.get("nativeSeedvr2CancelRequested")
            or generator.get("nativeSeedvr2Run") != dict(recipe, id=request)
            or settings != (recipe["model"], recipe["scale"], recipe["seed"])
            or guides != [recipe["sourceNodeId"]] or source.get("type") != "media"
            or source.get("data", {}).get("kind") != "image"
            or source["data"].get("assetPath") != recipe["sourceAsset"]):
        raise ValueError("保存的二采原节点、参数或原图连线已改变，未入队。")
    path = store.asset_file(project_id, recipe["sourceAsset"])
    sha256 = file_sha256(path)
    if sha256 != source_digest(recipe, job.get("seedvr2SourceSha256") or sha256):
        raise ValueError("二采来源内容与项目摘要不符。")
    size = png_size(path, "二采来源")
    output = target_size(size, recipe["scale"])
    with path.open("rb") as stream:
        read_pixels(stream)
    return dict(recipe, sourceSha256=sha256, sourceSize=size, outputSize=output)


def source_digest(recipe, verified=None):
    content_name = ASSET.fullmatch(recipe["sourceAsset"])
    digest = content_name[1] if content_name else verified
    if (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or verified is not None and digest != verified):
        raise ValueError("二采来源摘要已改变或无效。")
    return digest


def png_size(path, label):
    with Image.open(path) as image:
        if image.format != "PNG" or getattr(image, "n_frames", 1) != 1:
            raise ValueError(label + "必须是单帧 PNG。")
        size = list(image.size)
        image.verify()
    return size


def read_pixels(stream):
    stream.seek(24)  # IHDR bit depth; this is called after png_size validation.
    high_depth = stream.read(1) == b"\x10"
    stream.seek(0)
    with Image.open(stream) as image:
        has_alpha = "A" in image.getbands() or "transparency" in image.info
        if has_alpha and high_depth:
            raise ValueError("暂不支持 16 位透明 PNG。请使用 8 位 RGBA，以免静默降低 Alpha 精度。")
        if not has_alpha:
            return image.convert("RGB")
        rgba = image.convert("RGBA")
        if rgba.getchannel("A").getextrema()[1] == 0:
            raise ValueError("全透明 PNG 没有可供 SeedVR2 处理的可见像素。")
        return rgba


def inference_pixels(source):
    if source.mode == "RGB":
        return source
    # Discard arbitrary hidden RGB. The model receives a neutral matte while the
    # original coverage and edge colors travel outside its three-channel input.
    matte = Image.new("RGBA", source.size, (128, 128, 128, 255))
    return Image.alpha_composite(matte, source).convert("RGB")


def restore_alpha(source, restored):
    if source.mode == "RGB":
        return restored.convert("RGB")
    # Pillow resamples RGBA in premultiplied mode. Bilinear coverage cannot ring
    # outside the contour. Keep the original colors in the two-pixel edge band
    # and use the model's RGB detail in the fully covered interior.
    base = source.resize(restored.size, Image.Resampling.BILINEAR)
    alpha = source.getchannel("A").resize(restored.size, Image.Resampling.BILINEAR)
    interior = alpha.filter(ImageFilter.MinFilter(5))
    rgb = Image.composite(restored.convert("RGB"), base.convert("RGB"), interior)
    rgb = Image.composite(rgb, Image.new("RGB", rgb.size), alpha.point(lambda value: 255 if value else 0))
    rgb.putalpha(alpha)
    return rgb


def verify_alpha(source, output):
    with source.open("rb") as stream:
        pixels = read_pixels(stream)
    with Image.open(output) as image:
        if pixels.mode == "RGB":
            return
        expected = pixels.getchannel("A").resize(image.size, Image.Resampling.BILINEAR)
        if image.mode != "RGBA" or image.getchannel("A").tobytes() != expected.tobytes():
            raise ValueError("SeedVR2 成品的 Alpha 与原图覆盖率不符。")


def target_size(size, scale):
    output = [round(side * scale) // 16 * 16 for side in size]
    if any(target <= side for side, target in zip(size, output)) or max(output) > 4096:
        raise ValueError("此配方的目标尺寸必须可按 16 对齐放大，最长边最多 4096 像素。")
    return output


def verify_delivery(store, job, outputs):
    recipe = read_workflow(job["workflow"])
    project, _, request = scope(job)
    execution = job["executionId"]
    filename = f"H3_SeedVR2_Image_{execution}.png"
    asset = f"outputs/{filename}"
    try:
        [file] = outputs["seedvr2"]["images"]
        if (file["filename"], file["assetPath"], file["nativeProjectId"], file["type"]) != (filename, asset, project, "output"):
            raise ValueError("二采成品不属于当前项目或执行。")
        source = store.asset_file(project, recipe["sourceAsset"])
        source_sha = source_digest(recipe, job.get("seedvr2SourceSha256"))
        if file_sha256(source) != source_sha:
            raise ValueError("二采来源内容与项目摘要不符。")
        source_size = png_size(source, "二采来源")
        result = store.asset_file(project, asset)
        output_size = target_size(source_size, recipe["scale"])
        if png_size(result, "二采结果") != output_size:
            raise ValueError("二采成品尺寸与配方不符。")
        verify_alpha(source, result)
        receipt = dict(recipe, requestId=request, jobId=job["id"], executionId=execution, sourceSha256=source_sha,
                       outputSha256=file_sha256(result), sourceSize=source_size, outputSize=output_size)
        if file["seedvr2Receipt"] != receipt:
            raise ValueError("二采成品的回执与文件或作业不符。")
    except (KeyError, TypeError) as exc:
        raise ValueError("二采成品缺少完整回执。") from exc
