import tempfile
import unittest
from pathlib import Path

from PIL import Image

from native_image_receipt import file_hash
from native_qwen_paint_mask import composite_paint_mask, saved_paint_mask, validate_mask


class NativePaintMaskTests(unittest.TestCase):
    def test_project_wires_bind_mask_to_artwork(self):
        artwork = {"id": "paint", "type": "paint", "data": {"localMask": {"assetPath": "mask.png"}}}
        target = {"id": "qwen"}
        canvas = {"nodes": [artwork], "edges": [
            {"source": "paint", "target": "qwen", "sourceHandle": "mask", "targetHandle": "mask"},
        ]}
        self.assertEqual(saved_paint_mask(canvas, target, [("paint", "ref.png")]), "mask.png")
        with self.assertRaisesRegex(ValueError, "图1"):
            saved_paint_mask(canvas, target, [("other", "ref.png")])
        artwork["data"]["outputMode"] = "mask"
        with self.assertRaisesRegex(ValueError, "图1"):
            saved_paint_mask(canvas, target, [("paint", "ref.png")])

    def test_cpu_post_composite_preserves_original_and_soft_edges(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, mask, result, target = (root / name for name in ("ref.png", "mask.png", "result.png", "output.png"))
            Image.new("RGBA", (3, 1), (20, 40, 60, 255)).save(source)
            Image.new("RGB", (3, 1), (220, 240, 160)).save(result)
            coverage = Image.new("L", (3, 1))
            coverage.putdata([0, 128, 255])
            coverage.save(mask)
            addressed = root / (file_hash(mask) + ".png")
            mask.rename(addressed)
            validate_mask(addressed, source)
            worker_digest = file_hash(result)
            committed = composite_paint_mask(addressed, source, result, target, (3, 1), worker_digest)
            self.assertEqual(committed, file_hash(target))
            with Image.open(target) as image:
                self.assertEqual([image.getpixel((x, 0)) for x in range(3)], [(20, 40, 60, 255), (120, 140, 110, 255), (220, 240, 160, 255)])
            with self.assertRaisesRegex(ValueError, "回执"):
                composite_paint_mask(addressed, source, result, target, (3, 1), "0" * 64)
            Image.new("L", (1, 1)).save(addressed)
            with self.assertRaisesRegex(ValueError, "摘要"):
                validate_mask(addressed, source)
