"""Project-bound mask validation and CPU compositing for native Qwen."""
from PIL import Image, ImageChops, ImageOps

from native_image_receipt import file_hash


def saved_paint_mask(canvas, node, references):
    edges = [edge for edge in canvas["edges"] if edge.get("target") == node["id"] and edge.get("targetHandle") == "mask"]
    if not edges:
        return None
    if len(edges) != 1 or not references:
        raise ValueError("局部遮罩需要一个遮罩输入和图1。")
    nodes = {item["id"]: item for item in canvas["nodes"]}
    edge = edges[0]
    mask = nodes.get(edge["source"], {})
    data = mask.get("data", {})
    reference_id, reference_asset = references[0]
    asset = None
    if mask.get("type") == "paint":
        if edge.get("sourceHandle") == "mask":
            if mask["id"] == reference_id and data.get("outputMode") != "mask":
                asset = (data.get("localMask") or {}).get("assetPath")
        elif data.get("outputMode") == "mask":
            asset = data.get("assetPath")
    elif mask.get("type") == "media" and data.get("mediaRole") == "mask":
        guides = [wire["source"] for wire in canvas["edges"]
                  if wire.get("target") == mask["id"] and wire.get("targetHandle") == "guide"]
        if guides == [reference_id] and data.get("maskSourceId") == reference_id and data.get("maskSourceKey") == reference_asset:
            asset = data.get("assetPath")
    if not asset:
        raise ValueError("局部遮罩需要有效的项目资产及匹配的图1。")
    return asset


def validate_mask(path, reference):
    digest = file_hash(path)
    if digest != path.stem:
        raise ValueError("遮罩的内容与项目保存的摘要不一致。")
    with Image.open(path) as mask, Image.open(reference) as image:
        width, height = image.size
        if image.getexif().get(274) in (5, 6, 7, 8):
            width, height = height, width
        if mask.format != "PNG" or mask.n_frames != 1 or mask.size != (width, height):
            raise ValueError("局部遮罩 PNG 尺寸必须与图1一致。")
    return digest


def composite_paint_mask(path, reference, result, output, size, worker_digest):
    if result.is_symlink() or file_hash(result) != worker_digest:
        raise ValueError("Qwen 原始成图与执行器回执不一致。")
    with Image.open(result) as generated, Image.open(reference) as source, Image.open(path) as mask:
        if generated.format != "PNG" or generated.size != size:
            raise ValueError("Qwen 原始成图尺寸与执行器回执不一致。")
        original = ImageOps.exif_transpose(source).convert("RGBA").resize(size, Image.Resampling.LANCZOS)
        rgba_mask = mask.convert("RGBA")
        coverage = ImageChops.multiply(rgba_mask.convert("L"), rgba_mask.getchannel("A")).resize(size, Image.Resampling.BILINEAR)
        Image.composite(generated.convert("RGBA"), original, coverage).save(output, format="PNG")
    return file_hash(output)
