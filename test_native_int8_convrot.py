"""Pure-CPU numerical equivalence, fallback, and lifecycle tests for P0-b native INT8 ConvRot."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import torch
import torch.nn.functional as F

from native_int8_convrot import (
    FAST_ENV,
    Int8ConvRotFastPath,
    _cached_hadamard_t,
    _normalize_weight_scale,
    build_convrot_hadamard,
    clear_caches,
    int8_convrot_fast_enabled,
    int8_convrot_linear,
    int8_gemm,
    rotate_and_quantize_int8_pytorch,
)
from native_qwen_reference_cache import ReferenceCache, cache_key
from native_variant_worker import lookup_cached_reference


def _dequant_convrot_reference(x, weight_i8, weight_scale, hadamard, group_size, bias=None, pre_quant_scale=None):
    """Exact PotionUI reference path: dequantize weight -> unrotate weight @ H -> F.linear."""
    if pre_quant_scale is not None:
        x = x * pre_quant_scale.to(device=x.device, dtype=x.dtype)
    dt = x.dtype
    w = weight_i8.to(dt)
    if weight_scale is not None:
        w = w * weight_scale.to(dt)
    if hadamard is not None:
        out_f, in_f = w.shape
        w = torch.matmul(w.reshape(out_f, in_f // group_size, group_size), hadamard.to(dt)).reshape(out_f, in_f)
    b = bias.to(dt) if bias is not None else None
    return F.linear(x, w, b)


class SyntheticConvRotLinear(torch.nn.Module):
    """CPU stand-in matching PotionUI's Fp8ScaledLinear interface."""

    def __init__(self, in_features: int, out_features: int, group_size: int, *, per_channel: bool = False, with_bias: bool = True, seed: int = 0):
        super().__init__()
        gen = torch.Generator(device="cpu").manual_seed(seed)
        self.in_features = in_features
        self.out_features = out_features
        self.convrot_groupsize = group_size
        self.comfy_cast_weights = True
        self.lora_deltas = ()
        self.weight_function = ()
        self.bias_function = ()
        self.register_buffer("weight", torch.randint(-127, 128, (out_features, in_features), generator=gen, dtype=torch.int8))
        if per_channel:
            scale = (torch.rand((out_features, 1), generator=gen, dtype=torch.float32) * 0.04 + 0.01)
        else:
            scale = torch.tensor(0.025, dtype=torch.float32)
        self.register_buffer("weight_scale", scale)
        self.register_buffer("convrot_hadamard", build_convrot_hadamard(torch, group_size, device="cpu", dtype=torch.float32))
        if with_bias:
            self.register_buffer("bias", torch.randn((out_features,), generator=gen, dtype=torch.float32) * 0.1)
        else:
            self.register_buffer("bias", None)
        self.register_buffer("pre_quant_scale", None)
        self.fallback_calls = 0

    def forward_comfy_cast_weights(self, x: torch.Tensor) -> torch.Tensor:
        self.fallback_calls += 1
        return _dequant_convrot_reference(
            x, self.weight, self.weight_scale, self.convrot_hadamard, self.convrot_groupsize,
            bias=self.bias, pre_quant_scale=self.pre_quant_scale,
        )

    @contextmanager
    def prepared_linear(self, sample: torch.Tensor):
        yield self.forward_comfy_cast_weights

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if self.comfy_cast_weights or self.lora_deltas:
            return self.forward_comfy_cast_weights(x)
        return F.linear(x, self.weight.to(x.dtype), self.bias)


class Int8ConvRotMathAndEquivalenceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(torch.cuda, "_lazy_init", side_effect=AssertionError("CPU only")))

    def test_hadamard_orthogonality_and_factorizations(self):
        # Verify H_G is symmetric and orthogonal for all power-of-4 group sizes,
        # and verify the exact factorizations used by Triton kernels (G=256 via H16, G=4 via radix-4).
        for g in (4, 16, 64, 256):
            h = build_convrot_hadamard(torch, g, device="cpu", dtype=torch.float32)
            self.assertEqual(tuple(h.shape), (g, g))
            self.assertTrue(torch.allclose(h, h.t(), atol=1e-6))
            self.assertTrue(torch.allclose(h @ h.t(), torch.eye(g), atol=1e-5))

        # Verify G=256 Kronecker factorization: vec(X_16x16) @ H256 == vec(H16 @ X_16x16 @ H16).
        h16 = build_convrot_hadamard(torch, 16, device="cpu", dtype=torch.float32)
        h256 = build_convrot_hadamard(torch, 256, device="cpu", dtype=torch.float32)
        x = torch.randn((5, 256), dtype=torch.float32)
        ref = x @ h256
        factored = (h16 @ x.reshape(5, 16, 16) @ h16).reshape(5, 256)
        self.assertLess((ref - factored).abs().max().item(), 1e-5)

        # Verify G=4 radix-4 butterfly: y_k = (sum - 2 * x_{3-k}) * 0.5.
        h4 = build_convrot_hadamard(torch, 4, device="cpu", dtype=torch.float32)
        x4 = torch.randn((11, 4), dtype=torch.float32)
        s = x4.sum(dim=-1, keepdim=True)
        butterfly = (s - 2.0 * torch.flip(x4, dims=[-1])) * 0.5
        self.assertLess((x4 @ h4 - butterfly).abs().max().item(), 1e-6)

    def test_int8_gemm_matches_torch_int_mm_across_alignment_boundaries(self):
        gen = torch.Generator(device="cpu").manual_seed(123)
        for m in (1, 7, 16, 17, 32, 33):
            for k, n in ((16, 16), (64, 32), (256, 48)):
                a = torch.randint(-127, 128, (m, k), generator=gen, dtype=torch.int8)
                w = torch.randint(-127, 128, (n, k), generator=gen, dtype=torch.int8)
                out = int8_gemm(torch, a, w)
                ref = torch._int_mm(a, w.t())
                self.assertEqual(out.dtype, torch.int32)
                self.assertTrue(torch.equal(out, ref), f"mismatch at M={m}, K={k}, N={n}")

    def test_full_numerical_equivalence_matrix(self):
        # Covers M in (1, 7, 16, 33), group_size in (4, 16, 64, 256),
        # dtype in (bf16, fp16, fp32), with/without bias, per-tensor & per-channel scale.
        worst_max_abs = 0.0
        min_cos_sim = 1.0
        cases = 0

        for group_size in (4, 16, 64, 256):
            in_features = max(256, group_size * 2)
            out_features = 64
            hadamard = build_convrot_hadamard(torch, group_size, device="cpu", dtype=torch.float32)
            for m in (1, 7, 16, 33):
                for dtype in (torch.bfloat16, torch.float16, torch.float32):
                    for per_channel in (False, True):
                        for with_bias in (False, True):
                            gen = torch.Generator(device="cpu").manual_seed(1000 + cases)
                            # Smooth random activation with realistic scale (typical transformer hidden state).
                            x = (torch.randn((m, in_features), generator=gen, dtype=torch.float32) * 0.5).to(dtype)
                            weight = torch.randint(-127, 128, (out_features, in_features), generator=gen, dtype=torch.int8)
                            w_scale = (
                                (torch.rand((out_features, 1), generator=gen, dtype=torch.float32) * 0.02 + 0.005)
                                if per_channel
                                else torch.tensor(0.015, dtype=torch.float32)
                            )
                            bias = (
                                (torch.randn((out_features,), generator=gen, dtype=torch.float32) * 0.1).to(dtype)
                                if with_bias
                                else None
                            )
                            ref = _dequant_convrot_reference(x, weight, w_scale, hadamard, group_size, bias=bias)
                            fast, backend = int8_convrot_linear(
                                torch, x, weight, w_scale, hadamard, group_size, bias=bias,
                            )
                            self.assertEqual(backend, "pytorch")
                            self.assertEqual(fast.dtype, dtype)
                            self.assertEqual(fast.shape, ref.shape)

                            ref_f = ref.to(torch.float32).flatten()
                            fast_f = fast.to(torch.float32).flatten()
                            max_abs = float((fast_f - ref_f).abs().max().item())
                            cos_sim = float(F.cosine_similarity(fast_f.unsqueeze(0), ref_f.unsqueeze(0)).item())
                            worst_max_abs = max(worst_max_abs, max_abs)
                            min_cos_sim = min(min_cos_sim, cos_sim)
                            cases += 1
                            self.assertGreater(
                                cos_sim, 0.999,
                                f"cos_sim={cos_sim:.6f} at G={group_size}, M={m}, dtype={dtype}, pc={per_channel}, bias={with_bias}",
                            )

        # Also check 3D batched input (B, T, K) + pre_quant_scale.
        gen = torch.Generator(device="cpu").manual_seed(777)
        h64 = build_convrot_hadamard(torch, 64, device="cpu", dtype=torch.float32)
        x3d = torch.randn((2, 7, 256), generator=gen, dtype=torch.bfloat16)
        w = torch.randint(-127, 128, (96, 256), generator=gen, dtype=torch.int8)
        ws = torch.tensor(0.012, dtype=torch.float32)
        pqs = torch.rand((256,), generator=gen, dtype=torch.float32) * 0.5 + 0.5
        ref3d = _dequant_convrot_reference(x3d, w, ws, h64, 64, pre_quant_scale=pqs)
        fast3d, _ = int8_convrot_linear(torch, x3d, w, ws, h64, 64, pre_quant_scale=pqs)
        self.assertEqual(fast3d.shape, (2, 7, 96))
        cos3d = float(F.cosine_similarity(fast3d.float().reshape(1, -1), ref3d.float().reshape(1, -1)).item())
        self.assertGreater(cos3d, 0.999)
        self.assertGreaterEqual(cases, 192)
        self.assertGreater(min_cos_sim, 0.999)

    def test_fast_path_contextmanager_install_restore_and_safe_fallbacks(self):
        self.assertFalse(int8_convrot_fast_enabled({}))
        self.assertTrue(int8_convrot_fast_enabled({FAST_ENV: "1"}))

        dit_layer = SyntheticConvRotLinear(64, 32, 16, per_channel=True, with_bias=True, seed=1)
        te_layer = SyntheticConvRotLinear(64, 32, 64, per_channel=False, with_bias=False, seed=2)
        dit_mod = torch.nn.Sequential(dit_layer)
        te_mod = torch.nn.Sequential(te_layer)
        x = torch.randn((7, 64), dtype=torch.bfloat16)

        fast = Int8ConvRotFastPath(torch)
        with fast.install([dit_mod, te_mod], linear_type=SyntheticConvRotLinear):
            self.assertIn("forward_comfy_cast_weights", vars(dit_layer))
            self.assertIn("forward_comfy_cast_weights", vars(te_layer))

            # Normal fast-path hits on both DiT and text encoder layers + prepared_linear.
            y_dit = dit_mod(x)
            y_te = te_mod(x)
            with dit_layer.prepared_linear(x) as fn:
                y_prep = fn(x)
            self.assertEqual(dit_layer.fallback_calls, 0)
            self.assertEqual(te_layer.fallback_calls, 0)
            self.assertTrue(torch.equal(y_dit, y_prep))

            # Fallback 1: lora_deltas non-empty.
            dit_layer.lora_deltas = ("delta",)
            dit_mod(x)
            dit_layer.lora_deltas = ()

            # Fallback 2: weight_function / bias_function non-empty.
            dit_layer.weight_function = (lambda w: w,)
            dit_mod(x)
            dit_layer.weight_function = ()

            # Fallback 3: non-ConvRot (convrot_hadamard is None).
            saved_h = dit_layer.convrot_hadamard
            dit_layer.convrot_hadamard = None
            dit_layer.forward_comfy_cast_weights(x)
            dit_layer.convrot_hadamard = saved_h

            # Fallback 4: weight_scale is None.
            saved_s = dit_layer.weight_scale
            dit_layer.weight_scale = None
            dit_layer.forward_comfy_cast_weights(x)
            dit_layer.weight_scale = saved_s

            # Fallback 4b: in_features not divisible by convrot_groupsize.
            bad_dim_layer = SyntheticConvRotLinear(64, 32, 16, seed=9)
            bad_dim_layer.convrot_groupsize = 256
            bad_dim_layer.convrot_hadamard = build_convrot_hadamard(torch, 256, device="cpu", dtype=torch.float32)
            bad_dim_layer.forward_comfy_cast_weights = lambda inp: y_dit
            self.assertEqual(fast._reject_reason(bad_dim_layer, x), "dim_not_divisible_by_groupsize")

            # Fallback 5: non-int8 weight dtype.
            saved_w = dit_layer.weight
            dit_layer.weight = saved_w.to(torch.float32)
            dit_mod(x)
            dit_layer.weight = saved_w

            # Fallback 6: non-OOM kernel exception safely falls back to original.
            with patch("native_int8_convrot.int8_convrot_linear", side_effect=RuntimeError("synthetic kernel failure")):
                out_fb = dit_mod(x)
                self.assertEqual(out_fb.shape, y_dit.shape)

            # OOM must NOT be swallowed!
            with patch("native_int8_convrot.int8_convrot_linear", side_effect=torch.OutOfMemoryError("synthetic OOM")):
                with self.assertRaises(torch.OutOfMemoryError):
                    dit_mod(x)

        # Methods must be cleanly restored after exiting context (and after exception).
        self.assertNotIn("forward_comfy_cast_weights", vars(dit_layer))
        self.assertNotIn("forward_comfy_cast_weights", vars(te_layer))
        self.assertNotIn("prepared_linear", vars(dit_layer))

        receipt = fast.receipt()
        self.assertEqual(receipt["wrapped_layers"], 2)
        self.assertEqual(receipt["hits"], 3)
        self.assertEqual(receipt["pytorch_hits"], 3)
        self.assertEqual(receipt["fallbacks"]["lora_deltas"], 1)
        self.assertEqual(receipt["fallbacks"]["weight_or_bias_function"], 1)
        self.assertEqual(receipt["fallbacks"]["no_convrot"], 1)
        self.assertEqual(receipt["fallbacks"]["no_weight_scale"], 1)
        self.assertEqual(receipt["fallbacks"]["weight_dtype"], 1)
        self.assertEqual(receipt["fallbacks"]["kernel_error"], 1)

    def test_reference_cache_precheck_with_real_safetensors_and_torch(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = ReferenceCache(Path(tmp) / "refs")
            identity = {"vae": "v1", "dtype": "torch.bfloat16"}
            refs = [("sha-img1", (64, 64), "pix-hash")]
            shape = (1, 16, 1, 8, 8)
            expected = torch.randn(shape, dtype=torch.bfloat16)
            cache.save(cache_key(identity, refs, 0), expected)

            class Gen:
                encode_calls = 0

                def _is_causal3d_vae(self):
                    return True

                def latent_shape_for(self, w, h):
                    return (1, 16, 1, h // 8, w // 8)

                def encode_image(self, arr):
                    self.encode_calls += 1
                    return torch.zeros(shape, dtype=torch.bfloat16)

            gen = Gen()
            loaded = lookup_cached_reference(
                gen, cache, identity, refs, 0, (64, 64), dtype=torch.bfloat16, device="cpu",
            )
            self.assertIsNotNone(loaded)
            self.assertTrue(torch.equal(loaded, expected))
            self.assertEqual(gen.encode_calls, 0)

    def test_weight_scale_and_hadamard_caches_avoid_redundant_sync_and_transpose(self):
        clear_caches()
        hadamard = build_convrot_hadamard(torch, 64, device="cpu", dtype=torch.float32).clone()
        w_scale = torch.tensor(0.02, dtype=torch.float32)
        weight = torch.randint(-127, 128, (32, 128), dtype=torch.int8)
        x = torch.randn((7, 128), dtype=torch.bfloat16)

        orig_isfinite = torch.isfinite
        isfinite_calls = 0

        def counting_isfinite(t):
            nonlocal isfinite_calls
            isfinite_calls += 1
            return orig_isfinite(t)

        with patch.object(torch, "isfinite", side_effect=counting_isfinite):
            for _ in range(10):
                out, _ = int8_convrot_linear(torch, x, weight, w_scale, hadamard, 64)
                self.assertEqual(out.shape, (7, 32))
        self.assertEqual(isfinite_calls, 1)

        # Cached transposed Hadamard returns the exact same tensor instance on hits.
        h1 = _cached_hadamard_t(torch, hadamard, torch.device("cpu"), torch.bfloat16)
        h2 = _cached_hadamard_t(torch, hadamard, torch.device("cpu"), torch.bfloat16)
        self.assertIs(h1, h2)
        self.assertEqual(h1.dtype, torch.bfloat16)
        self.assertTrue(h1.is_contiguous())

        # In-place mutation invalidates both caches cleanly.
        hadamard.mul_(1.0)
        h3 = _cached_hadamard_t(torch, hadamard, torch.device("cpu"), torch.bfloat16)
        self.assertIsNot(h3, h1)

        with patch.object(torch, "isfinite", side_effect=counting_isfinite):
            w_scale.mul_(2.0)
            s_updated = _normalize_weight_scale(torch, w_scale, 32, torch.device("cpu"))
            self.assertAlmostEqual(float(s_updated.item()), 0.04, places=6)
            w_scale.fill_(float("nan"))
            self.assertIsNone(_normalize_weight_scale(torch, w_scale, 32, torch.device("cpu")))
        self.assertEqual(isfinite_calls, 3)

    def test_low_precision_tensorcore_matmul_path_preserves_cosine_similarity(self):
        """Exercise the CUDA BF16/FP16 Hadamard matmul + FP32 scale path on CPU."""
        clear_caches()
        min_cos = 1.0
        cases = 0
        for group_size in (4, 16, 64, 256):
            in_features = max(256, group_size * 2)
            out_features = 64
            hadamard = build_convrot_hadamard(torch, group_size, device="cpu", dtype=torch.float32)
            for m in (1, 7, 16, 33):
                for dtype in (torch.bfloat16, torch.float16):
                    gen = torch.Generator(device="cpu").manual_seed(5000 + cases)
                    x = (torch.randn((m, in_features), generator=gen, dtype=torch.float32) * 0.5).to(dtype)
                    weight = torch.randint(-127, 128, (out_features, in_features), generator=gen, dtype=torch.int8)
                    w_scale = torch.tensor(0.015, dtype=torch.float32)
                    ref = _dequant_convrot_reference(x, weight, w_scale, hadamard, group_size)
                    x_q, x_scale = rotate_and_quantize_int8_pytorch(
                        torch, x, hadamard, group_size, low_precision_matmul=True,
                    )
                    acc = int8_gemm(torch, x_q, weight)
                    out = (acc.to(torch.float32) * x_scale * w_scale.reshape(1, 1)).to(dtype)
                    cos = float(F.cosine_similarity(out.float().reshape(1, -1), ref.float().reshape(1, -1)).item())
                    min_cos = min(min_cos, cos)
                    cases += 1
                    self.assertGreater(cos, 0.999, f"cos={cos:.6f} at G={group_size}, M={m}, dtype={dtype}")
        self.assertEqual(cases, 32)
        self.assertGreater(min_cos, 0.999)

    def test_clear_caches_and_offload_clear_hadamard_cache_and_weakref_check_cache(self):
        import gc
        import native_int8_convrot as mod
        from native_variant_worker import PersistentQwenState

        mod.clear_caches()
        h = build_convrot_hadamard(torch, 16, device="cpu", dtype=torch.float32)
        self.assertGreater(len(mod._HADAMARD_CACHE), 0)

        # PersistentQwenState.offload_gpu() and clear_all() must purge _HADAMARD_CACHE too.
        state = PersistentQwenState()
        state.offload_gpu()
        self.assertEqual(len(mod._HADAMARD_CACHE), 0)

        build_convrot_hadamard(torch, 16, device="cpu", dtype=torch.float32)
        self.assertGreater(len(mod._HADAMARD_CACHE), 0)
        state.clear_all()
        self.assertEqual(len(mod._HADAMARD_CACHE), 0)

        # _STANDARD_HADAMARD_CHECK_CACHE must track tensor lifetime via weakref + finalize (no ABA).
        candidate = build_convrot_hadamard(torch, 16, device="cpu", dtype=torch.float32).clone()
        self.assertTrue(mod._is_standard_convrot_hadamard(torch, candidate, 16))
        self.assertEqual(len(mod._STANDARD_HADAMARD_CHECK_CACHE), 1)
        cached_key, cached_entry = next(iter(mod._STANDARD_HADAMARD_CHECK_CACHE.items()))
        self.assertIs(cached_entry[0](), candidate)
        self.assertTrue(cached_entry[1])

        # Simulate stale ABA entry with a dead/mismatched weakref for a non-standard matrix:
        non_standard = torch.zeros((16, 16), dtype=torch.float32)
        ver = mod._tensor_version(non_standard)
        ns_key = (
            id(non_standard), non_standard.data_ptr(), tuple(non_standard.shape),
            str(non_standard.device), str(non_standard.dtype), ver, 16,
        )
        mod._STANDARD_HADAMARD_CHECK_CACHE[ns_key] = (lambda: candidate, True)
        self.assertFalse(mod._is_standard_convrot_hadamard(torch, non_standard, 16))

        # Dropping candidate must automatically remove its entry via weakref.finalize.
        del candidate
        gc.collect()
        self.assertNotIn(cached_key, mod._STANDARD_HADAMARD_CHECK_CACHE)

    def test_triton_switch_sm80_gate_runtime_fallback_and_oom_propagation(self):
        import native_int8_convrot as mod

        mod.clear_caches()
        mod.reset_triton_state()
        self.addCleanup(mod.reset_triton_state)

        self.assertTrue(mod.int8_convrot_triton_enabled({}))
        self.assertTrue(mod.int8_convrot_triton_enabled({mod.TRITON_ENV: "1"}))
        self.assertTrue(mod.int8_convrot_triton_enabled({mod.TRITON_ENV: "auto"}))
        self.assertFalse(mod.int8_convrot_triton_enabled({mod.TRITON_ENV: "0"}))
        self.assertFalse(mod.int8_convrot_triton_enabled({mod.TRITON_ENV: "off"}))

        layer = SyntheticConvRotLinear(64, 32, 16, seed=7)
        x = torch.randn((8, 64), dtype=torch.bfloat16)

        class FakeCudaTensor:
            """Minimal wrapper simulating a CUDA tensor on CPU for Triton dispatch gating."""
            def __init__(self, inner):
                self._inner = inner

            @property
            def is_cuda(self):
                return True

            @property
            def device(self):
                return torch.device("cuda", 0)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        fake_x = FakeCudaTensor(x)
        expected_q, expected_s = rotate_and_quantize_int8_pytorch(torch, x, layer.convrot_hadamard, 16)

        # 1) SM75 (< SM80) must NOT invoke Triton and must safely run PyTorch.
        with (
            patch.object(mod, "TRITON_AVAILABLE", True),
            patch.object(mod, "_cuda_supports_triton_convrot", return_value=False),
            patch.object(mod, "rotate_and_quantize_int8_triton", side_effect=AssertionError("must not call triton on SM75")),
            patch.object(mod, "rotate_and_quantize_int8_pytorch", return_value=(expected_q, expected_s)),
        ):
            _, _, backend = mod.rotate_and_quantize_int8(torch, fake_x, layer.convrot_hadamard, 16, use_triton=True)
            self.assertEqual(backend, "pytorch")

        # 2) SM86 + TRITON_AVAILABLE + use_triton=True invokes Triton and records triton_hits.
        fast = Int8ConvRotFastPath(torch, use_triton=True)
        with (
            patch.object(mod, "TRITON_AVAILABLE", True),
            patch.object(mod, "_cuda_supports_triton_convrot", return_value=True),
            patch.object(mod, "rotate_and_quantize_int8_triton", return_value=(expected_q, expected_s)) as triton_mock,
            patch.object(mod, "int8_convrot_linear", wraps=mod.int8_convrot_linear),
        ):
            _, _, backend = mod.rotate_and_quantize_int8(torch, fake_x, layer.convrot_hadamard, 16, use_triton=True)
            self.assertEqual(backend, "triton")
            self.assertEqual(triton_mock.call_count, 1)

        # 3) Non-OOM Triton failure latches disabled_reason and safely falls back to PyTorch.
        mod.reset_triton_state()
        with (
            patch.object(mod, "TRITON_AVAILABLE", True),
            patch.object(mod, "_cuda_supports_triton_convrot", return_value=True),
            patch.object(mod, "rotate_and_quantize_int8_triton", side_effect=RuntimeError("triton compiler missing")) as triton_fail,
            patch.object(mod, "rotate_and_quantize_int8_pytorch", return_value=(expected_q, expected_s)),
        ):
            _, _, b1 = mod.rotate_and_quantize_int8(torch, fake_x, layer.convrot_hadamard, 16, use_triton=True)
            self.assertEqual(b1, "pytorch_triton_fallback")
            self.assertIn("triton compiler missing", mod.triton_disabled_reason() or "")
            # Second call skips Triton immediately because latch is tripped.
            _, _, b2 = mod.rotate_and_quantize_int8(torch, fake_x, layer.convrot_hadamard, 16, use_triton=True)
            self.assertEqual(b2, "pytorch")
            self.assertEqual(triton_fail.call_count, 1)

        # 4) Triton OOM must NEVER be swallowed!
        mod.reset_triton_state()
        with (
            patch.object(mod, "TRITON_AVAILABLE", True),
            patch.object(mod, "_cuda_supports_triton_convrot", return_value=True),
            patch.object(mod, "rotate_and_quantize_int8_triton", side_effect=torch.OutOfMemoryError("triton OOM")),
        ):
            with self.assertRaises(torch.OutOfMemoryError):
                mod.rotate_and_quantize_int8(torch, fake_x, layer.convrot_hadamard, 16, use_triton=True)
            self.assertIsNone(mod.triton_disabled_reason())

        # 5) Receipt includes triton_requested and triton_disabled_reason and tracks triton_fallback.
        fast_fb = Int8ConvRotFastPath(torch, use_triton=True)
        with (
            fast_fb.install(layer, linear_type=SyntheticConvRotLinear),
            patch.object(mod, "int8_convrot_linear", return_value=(torch.zeros((8, 32), dtype=torch.bfloat16), "pytorch_triton_fallback")),
        ):
            layer(x)
        rec = fast_fb.receipt()
        self.assertTrue(rec["triton_requested"])
        self.assertEqual(rec["pytorch_hits"], 1)
        self.assertEqual(rec["fallbacks"]["triton_fallback"], 1)


if __name__ == "__main__":
    unittest.main()
