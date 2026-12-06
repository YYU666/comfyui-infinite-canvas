"""Load the exact project image recorded in a Flex first-frame job."""
import hashlib
import io

def read_verified(path, expected):
    from PIL import Image
    limit = 32 * 1024 * 1024
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("首帧图片超过 32 MiB。")
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("首帧 SHA-256 不一致，请核对原图后重试。")
    with Image.open(io.BytesIO(data)) as image:
        if (image.format not in {"PNG", "JPEG", "WEBP"} or image.width * image.height > 20_000_000
                or getattr(image, "is_animated", False)):
            raise ValueError("首帧需要不超过 2000 万像素的单张 PNG、JPEG 或 WebP。")
        image.load()
    return data


def decode(data):
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(data)) as image:
        oriented = ImageOps.exif_transpose(image).convert("RGBA")
        return Image.alpha_composite(Image.new("RGBA", oriented.size, "white"), oriented).convert("RGB")
