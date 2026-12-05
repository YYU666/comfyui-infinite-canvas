import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from native_qwen_reference_cache import ReferenceCache, cache_key
from native_variant_worker import reference_generator


class ReferenceCacheTests(unittest.TestCase):
    def setUp(self):
        import torch

        self.torch = torch
        self.enterContext(patch.object(torch.cuda, "_lazy_init", side_effect=AssertionError("CPU fixture")))
        self.cache = ReferenceCache(Path(self.enterContext(tempfile.TemporaryDirectory())) / "references")

    def test_reuses_exact_whole_latent_and_bypasses_tiled(self):
        torch = self.torch
        dtype = torch.bfloat16
        source = torch.ones((1, 64, 1, 2, 2), dtype=dtype)
        paths = ["unknown"]

        class Generator:
            calls = 0

            def latent_shape_for(self, width, height):
                return source.shape

            def _encode_causal3d(self, module, pixels, device, tile=None):
                self.calls += 1
                return source.clone() if tile is None else source + 2

        wrapped = reference_generator(Generator, self.cache, {"weights": "fixture"}, [("a", (32, 32))], paths)
        pixels = torch.zeros((1, 3, 32, 32), dtype=dtype)
        first = wrapped()
        first.reference_index = 0
        self.assertTrue(torch.equal(first._encode_causal3d(None, pixels, "cpu"), source))
        self.assertEqual(paths, ["whole-miss"])
        second = wrapped()
        second.reference_index = 0
        loaded = second._encode_causal3d(None, pixels, "cpu")
        self.assertTrue(torch.equal(loaded, source))
        self.assertEqual(second.calls, 0)
        self.assertEqual(paths, ["whole-hit"])
        self.assertTrue(torch.equal(second._encode_causal3d(None, pixels, "cpu", (32, 8)), source + 2))
        self.assertEqual(paths, ["tiled"])

    def test_different_keys_and_corruption_do_not_hit(self):
        torch = self.torch
        identity = {"weights": "A", "dtype": "torch.float32"}
        key = cache_key(identity, ["A", "B"], 0)
        tensor = torch.zeros((1, 64, 1, 2, 2))
        self.cache.save(key, tensor)
        self.assertIsNotNone(self.cache.lookup(key, tensor.shape, tensor.dtype))
        self.assertIsNone(self.cache.lookup(cache_key(identity, ["B", "A"], 0), tensor.shape, tensor.dtype))
        self.assertIsNone(self.cache.lookup(cache_key({**identity, "weights": "B"}, ["A", "B"], 0), tensor.shape, tensor.dtype))
        self.assertIsNone(self.cache.lookup(key, tensor.shape, torch.bfloat16))
        self.cache._path(key).write_bytes(b"damaged")
        self.assertIsNone(self.cache.lookup(key, tensor.shape, tensor.dtype))

    def test_bounded_files(self):
        tensor = self.torch.zeros((1, 64, 1, 2, 2))
        with patch("native_qwen_reference_cache.MAX_ENTRIES", 2):
            for i in range(4):
                self.cache.save(cache_key({"weights": "A"}, [i], 0), tensor)
        self.assertEqual(len(list(self.cache.root.iterdir())), 2)
        with patch("native_qwen_reference_cache.MAX_BYTES", 32):
            self.cache.save(cache_key({"weights": "A"}, [4], 0), tensor)
        self.assertEqual(len(list(self.cache.root.iterdir())), 2)
