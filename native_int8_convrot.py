"""Native INT8 ConvRot fast linear path (zero third-party comfy* dependencies).

Exploits orthogonality of the ConvRot Hadamard transform H (H @ H^T = I):
    X @ (W_q * s_w @ H)^T = (X @ H^T) @ W_q^T * s_w
Online grouped activation rotation + rowwise symmetric INT8 quantization +
INT8 TensorCore GEMM (torch._int_mm on SM75+ CUDA; exact int32 reference on CPU)
avoids per-step dequantizing and unrotating 7.26 GB of INT8 weights.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import os
import weakref

FAST_ENV = "REFMUSE_QWEN_INT8_CONVROT_FAST"
TRITON_ENV = "REFMUSE_QWEN_INT8_CONVROT_TRITON"
SUPPORTED_GROUPSIZES = frozenset({4, 16, 64, 256})
_CONVROT_H4 = (
    (1.0, 1.0, 1.0, -1.0),
    (1.0, 1.0, -1.0, 1.0),
    (1.0, -1.0, 1.0, 1.0),
    (-1.0, 1.0, 1.0, 1.0),
)
_HADAMARD_CACHE: dict[tuple[int, str, str], object] = {}
_HADAMARD_T_CACHE: dict[tuple, object] = {}
_WEIGHT_SCALE_CACHE: dict[tuple, object] = {}
_SM_CAPABILITY_CACHE: dict[int, tuple[int, int]] = {}
_STANDARD_HADAMARD_CHECK_CACHE: dict[tuple, tuple[object, bool]] = {}
_MAX_HADAMARD_T_CACHE = 256
_MAX_WEIGHT_SCALE_CACHE = 4096
_MAX_STANDARD_HADAMARD_CHECK_CACHE = 256
_TRITON_DISABLED_REASON: str | None = None


def _tensor_version(tensor):
    if tensor.is_inference():
        return "inference"
    try:
        return int(tensor._version)
    except RuntimeError:
        return None


def clear_caches() -> None:
    """Clear internal Hadamard/scale/check lookup caches (also called on GPU offload)."""
    _HADAMARD_CACHE.clear()
    _HADAMARD_T_CACHE.clear()
    _WEIGHT_SCALE_CACHE.clear()
    _STANDARD_HADAMARD_CHECK_CACHE.clear()


def reset_triton_state() -> None:
    """Reset runtime Triton fallback latch (primarily for tests)."""
    global _TRITON_DISABLED_REASON
    _TRITON_DISABLED_REASON = None


def triton_disabled_reason() -> str | None:
    return _TRITON_DISABLED_REASON


try:
    import triton
    import triton.language as tl

    TRITON_AVAILABLE = True
except Exception:
    triton = None
    tl = None
    TRITON_AVAILABLE = False


def int8_convrot_fast_enabled(env=None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(FAST_ENV, "")).strip() == "1"


def int8_convrot_triton_enabled(env=None) -> bool:
    """Return whether Triton fused ConvRot kernels are permitted (default: auto/True when available)."""
    source = os.environ if env is None else env
    raw = str(source.get(TRITON_ENV, "")).strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on", "auto", ""}:
        return True
    return True


def is_valid_convrot_groupsize(group_size) -> bool:
    return isinstance(group_size, int) and not isinstance(group_size, bool) and group_size in SUPPORTED_GROUPSIZES


def build_convrot_hadamard(torch_mod, group_size: int, device="cpu", dtype=None):
    """Build the normalized Kronecker power of H4 / sqrt(group_size)."""
    if not is_valid_convrot_groupsize(group_size):
        raise ValueError(f"Unsupported ConvRot group_size: {group_size}")
    if dtype is None:
        dtype = torch_mod.float32
    key = (group_size, str(device), str(dtype))
    cached = _HADAMARD_CACHE.get(key)
    if cached is not None:
        return cached
    base = torch_mod.tensor(_CONVROT_H4, device=device, dtype=torch_mod.float32)
    h = base
    rem = group_size // 4
    while rem > 1:
        h = torch_mod.kron(h, base)
        rem //= 4
    h = (h / (group_size ** 0.5)).to(dtype=dtype).contiguous()
    _HADAMARD_CACHE[key] = h
    return h


def _is_standard_convrot_hadamard(torch_mod, hadamard, group_size: int) -> bool:
    if hadamard is None or not is_valid_convrot_groupsize(group_size):
        return False
    if tuple(hadamard.shape) != (group_size, group_size):
        return False
    ver = _tensor_version(hadamard)
    key = (
        id(hadamard),
        hadamard.data_ptr(),
        tuple(hadamard.shape),
        str(hadamard.device),
        str(hadamard.dtype),
        ver,
        group_size,
    )
    if ver is not None:
        entry = _STANDARD_HADAMARD_CHECK_CACHE.get(key)
        if entry is not None and entry[0]() is hadamard:
            return entry[1]
    ref = build_convrot_hadamard(torch_mod, group_size, device=hadamard.device, dtype=torch_mod.float32)
    matches = bool(torch_mod.allclose(hadamard.to(torch_mod.float32), ref, atol=1e-4, rtol=1e-4))
    if ver is not None:
        if len(_STANDARD_HADAMARD_CHECK_CACHE) >= _MAX_STANDARD_HADAMARD_CHECK_CACHE:
            _STANDARD_HADAMARD_CHECK_CACHE.clear()
        try:
            ref_weak = weakref.ref(hadamard)
            _STANDARD_HADAMARD_CHECK_CACHE[key] = (ref_weak, matches)
            weakref.finalize(hadamard, _STANDARD_HADAMARD_CHECK_CACHE.pop, key, None)
        except TypeError:
            pass
    return matches


if TRITON_AVAILABLE:
    @triton.jit
    def _convrot_quant_g256_kernel(
        x_ptr,
        h16_ptr,
        xq_ptr,
        scale_ptr,
        stride_xm,
        stride_xqm,
        n_groups,
        K: tl.constexpr,
    ):
        """Fused G=256 ConvRot rotation (H16 @ X_16x16 @ H16) + rowwise INT8 quant."""
        row = tl.program_id(0)
        offs = tl.arange(0, 16)
        h_offs = offs[:, None] * 16 + offs[None, :]
        h16 = tl.load(h16_ptr + h_offs).to(tl.float32)

        row_base_x = x_ptr + row * stride_xm
        row_base_q = xq_ptr + row * stride_xqm

        amax = tl.zeros((), dtype=tl.float32)
        for g in range(0, n_groups):
            g_offs = g * 256 + h_offs
            xg = tl.load(row_base_x + g_offs).to(tl.float32)
            yg = tl.dot(h16, tl.dot(xg, h16, input_precision="ieee"), input_precision="ieee")
            amax = tl.maximum(amax, tl.max(tl.abs(yg)))

        scale = tl.maximum(amax, 1e-8) / 127.0
        tl.store(scale_ptr + row, scale)
        inv_scale = 1.0 / scale

        for g in range(0, n_groups):
            g_offs = g * 256 + h_offs
            xg = tl.load(row_base_x + g_offs).to(tl.float32)
            yg = tl.dot(h16, tl.dot(xg, h16, input_precision="ieee"), input_precision="ieee")
            scaled = yg * inv_scale
            rounded = tl.where(scaled >= 0.0, tl.floor(scaled + 0.5), tl.ceil(scaled - 0.5))
            q = tl.minimum(tl.maximum(rounded, -127.0), 127.0).to(tl.int8)
            tl.store(row_base_q + g_offs, q)

    @triton.jit
    def _convrot_quant_tile_kernel(
        x_ptr,
        h_ptr,
        xq_ptr,
        scale_ptr,
        M,
        stride_xm,
        stride_xqm,
        n_groups,
        BLOCK_M: tl.constexpr,
        GROUP_SIZE: tl.constexpr,
    ):
        """Fused G=16 or G=64 ConvRot rotation + rowwise INT8 quant over BLOCK_M rows."""
        pid = tl.program_id(0)
        m_offs = pid * BLOCK_M + tl.arange(0, BLOCK_M)
        m_mask = m_offs < M
        g_offs = tl.arange(0, GROUP_SIZE)
        h_mat = tl.load(h_ptr + g_offs[:, None] * GROUP_SIZE + g_offs[None, :]).to(tl.float32)

        amax = tl.zeros((BLOCK_M,), dtype=tl.float32)
        for g in range(0, n_groups):
            col_offs = g * GROUP_SIZE + g_offs
            ptrs = x_ptr + m_offs[:, None] * stride_xm + col_offs[None, :]
            xg = tl.load(ptrs, mask=m_mask[:, None], other=0.0).to(tl.float32)
            yg = tl.dot(xg, h_mat, input_precision="ieee")
            amax = tl.maximum(amax, tl.max(tl.abs(yg), axis=1))

        scale = tl.maximum(amax, 1e-8) / 127.0
        tl.store(scale_ptr + m_offs, scale, mask=m_mask)
        inv_scale = 1.0 / scale

        for g in range(0, n_groups):
            col_offs = g * GROUP_SIZE + g_offs
            ptrs = x_ptr + m_offs[:, None] * stride_xm + col_offs[None, :]
            xg = tl.load(ptrs, mask=m_mask[:, None], other=0.0).to(tl.float32)
            yg = tl.dot(xg, h_mat, input_precision="ieee")
            scaled = yg * inv_scale[:, None]
            rounded = tl.where(scaled >= 0.0, tl.floor(scaled + 0.5), tl.ceil(scaled - 0.5))
            q = tl.minimum(tl.maximum(rounded, -127.0), 127.0).to(tl.int8)
            q_ptrs = xq_ptr + m_offs[:, None] * stride_xqm + col_offs[None, :]
            tl.store(q_ptrs, q, mask=m_mask[:, None])

    @triton.jit
    def _convrot_quant_g4_kernel(
        x_ptr,
        xq_ptr,
        scale_ptr,
        stride_xm,
        stride_xqm,
        n_groups,
        BLOCK_G: tl.constexpr,
    ):
        """Fused G=4 ConvRot radix-4 butterfly + rowwise INT8 quant."""
        row = tl.program_id(0)
        row_base_x = x_ptr + row * stride_xm
        row_base_q = xq_ptr + row * stride_xqm
        g_idx = tl.arange(0, BLOCK_G)

        amax = tl.zeros((), dtype=tl.float32)
        for g0 in range(0, n_groups, BLOCK_G):
            gs = g0 + g_idx
            mask = gs < n_groups
            base = gs * 4
            v0 = tl.load(row_base_x + base + 0, mask=mask, other=0.0).to(tl.float32)
            v1 = tl.load(row_base_x + base + 1, mask=mask, other=0.0).to(tl.float32)
            v2 = tl.load(row_base_x + base + 2, mask=mask, other=0.0).to(tl.float32)
            v3 = tl.load(row_base_x + base + 3, mask=mask, other=0.0).to(tl.float32)
            s = v0 + v1 + v2 + v3
            y0 = (s - 2.0 * v3) * 0.5
            y1 = (s - 2.0 * v2) * 0.5
            y2 = (s - 2.0 * v1) * 0.5
            y3 = (s - 2.0 * v0) * 0.5
            local_max = tl.maximum(tl.maximum(tl.abs(y0), tl.abs(y1)), tl.maximum(tl.abs(y2), tl.abs(y3)))
            local_max = tl.where(mask, local_max, 0.0)
            amax = tl.maximum(amax, tl.max(local_max))

        scale = tl.maximum(amax, 1e-8) / 127.0
        tl.store(scale_ptr + row, scale)
        inv_scale = 1.0 / scale

        for g0 in range(0, n_groups, BLOCK_G):
            gs = g0 + g_idx
            mask = gs < n_groups
            base = gs * 4
            v0 = tl.load(row_base_x + base + 0, mask=mask, other=0.0).to(tl.float32)
            v1 = tl.load(row_base_x + base + 1, mask=mask, other=0.0).to(tl.float32)
            v2 = tl.load(row_base_x + base + 2, mask=mask, other=0.0).to(tl.float32)
            v3 = tl.load(row_base_x + base + 3, mask=mask, other=0.0).to(tl.float32)
            s = v0 + v1 + v2 + v3
            y0 = (s - 2.0 * v3) * (0.5 * inv_scale)
            y1 = (s - 2.0 * v2) * (0.5 * inv_scale)
            y2 = (s - 2.0 * v1) * (0.5 * inv_scale)
            y3 = (s - 2.0 * v0) * (0.5 * inv_scale)
            q0 = tl.minimum(tl.maximum(tl.where(y0 >= 0.0, tl.floor(y0 + 0.5), tl.ceil(y0 - 0.5)), -127.0), 127.0).to(tl.int8)
            q1 = tl.minimum(tl.maximum(tl.where(y1 >= 0.0, tl.floor(y1 + 0.5), tl.ceil(y1 - 0.5)), -127.0), 127.0).to(tl.int8)
            q2 = tl.minimum(tl.maximum(tl.where(y2 >= 0.0, tl.floor(y2 + 0.5), tl.ceil(y2 - 0.5)), -127.0), 127.0).to(tl.int8)
            q3 = tl.minimum(tl.maximum(tl.where(y3 >= 0.0, tl.floor(y3 + 0.5), tl.ceil(y3 - 0.5)), -127.0), 127.0).to(tl.int8)
            tl.store(row_base_q + base + 0, q0, mask=mask)
            tl.store(row_base_q + base + 1, q1, mask=mask)
            tl.store(row_base_q + base + 2, q2, mask=mask)
            tl.store(row_base_q + base + 3, q3, mask=mask)


def rotate_and_quantize_int8_triton(torch_mod, x_2d, group_size: int):
    """Fused CUDA Triton online ConvRot rotation + dynamic rowwise INT8 quantization."""
    if not TRITON_AVAILABLE or not x_2d.is_cuda:
        raise RuntimeError("Triton fused ConvRot kernel requires CUDA and triton.")
    if not is_valid_convrot_groupsize(group_size):
        raise ValueError(f"Unsupported ConvRot group_size: {group_size}")
    x_2d = x_2d.contiguous()
    m, k = x_2d.shape
    if k % group_size != 0:
        raise ValueError(f"K={k} not divisible by group_size={group_size}")
    n_groups = k // group_size
    x_q = torch_mod.empty((m, k), device=x_2d.device, dtype=torch_mod.int8)
    x_scale = torch_mod.empty((m, 1), device=x_2d.device, dtype=torch_mod.float32)

    if group_size == 256:
        h16 = build_convrot_hadamard(torch_mod, 16, device=x_2d.device, dtype=torch_mod.float32)
        _convrot_quant_g256_kernel[(m,)](
            x_2d, h16, x_q, x_scale,
            x_2d.stride(0), x_q.stride(0),
            n_groups, K=k,
        )
    elif group_size in (16, 64):
        h_mat = build_convrot_hadamard(torch_mod, group_size, device=x_2d.device, dtype=torch_mod.float32)
        block_m = 16
        grid = ((m + block_m - 1) // block_m,)
        _convrot_quant_tile_kernel[grid](
            x_2d, h_mat, x_q, x_scale,
            m, x_2d.stride(0), x_q.stride(0),
            n_groups, BLOCK_M=block_m, GROUP_SIZE=group_size,
        )
    elif group_size == 4:
        block_g = 64
        _convrot_quant_g4_kernel[(m,)](
            x_2d, x_q, x_scale,
            x_2d.stride(0), x_q.stride(0),
            n_groups, BLOCK_G=block_g,
        )
    return x_q, x_scale


def _cached_hadamard_t(torch_mod, hadamard, device, matmul_dtype):
    """Cache contiguous transposed Hadamard matrices per (tensor, device, dtype, version)."""
    ver = _tensor_version(hadamard)
    key = (
        id(hadamard),
        hadamard.data_ptr(),
        tuple(hadamard.shape),
        str(hadamard.device),
        str(hadamard.dtype),
        str(device),
        str(matmul_dtype),
        ver,
    )
    if ver is not None:
        entry = _HADAMARD_T_CACHE.get(key)
        if entry is not None and entry[0]() is hadamard:
            return entry[1]
    h_t = hadamard.to(device=device, dtype=matmul_dtype).transpose(0, 1).contiguous()
    if ver is not None:
        if len(_HADAMARD_T_CACHE) >= _MAX_HADAMARD_T_CACHE:
            _HADAMARD_T_CACHE.clear()
        try:
            ref = weakref.ref(hadamard)
            _HADAMARD_T_CACHE[key] = (ref, h_t)
            weakref.finalize(hadamard, _HADAMARD_T_CACHE.pop, key, None)
        except TypeError:
            pass
    return h_t


def rotate_and_quantize_int8_pytorch(torch_mod, x_2d, hadamard, group_size: int, *, low_precision_matmul: bool | None = None):
    """PyTorch grouped ConvRot rotation + rowwise symmetric INT8 quant.

    On CUDA with BF16/FP16 activations, executes the grouped Hadamard matmul in native
    half/bfloat16 TensorCore precision using a cached contiguous transposed Hadamard
    matrix, then promotes to FP32 for accurate rowwise amax/scale and INT8 quantization.
    CPU and FP32 inputs stay in FP32 throughout.
    """
    m, k = x_2d.shape
    if k % group_size != 0:
        raise ValueError(f"K={k} not divisible by group_size={group_size}")
    n_groups = k // group_size
    use_half_tc = (
        (x_2d.is_cuda if low_precision_matmul is None else bool(low_precision_matmul))
        and x_2d.dtype in (torch_mod.bfloat16, torch_mod.float16)
    )
    if use_half_tc:
        matmul_dtype = x_2d.dtype
        h_t = _cached_hadamard_t(torch_mod, hadamard, x_2d.device, matmul_dtype)
        x_rot = torch_mod.matmul(x_2d.reshape(m, n_groups, group_size), h_t).reshape(m, k).to(torch_mod.float32)
    else:
        h_t = _cached_hadamard_t(torch_mod, hadamard, x_2d.device, torch_mod.float32)
        x_rot = torch_mod.matmul(x_2d.to(torch_mod.float32).reshape(m, n_groups, group_size), h_t).reshape(m, k)
    amax = x_rot.abs().amax(dim=-1, keepdim=True)
    x_scale = amax.clamp(min=1e-8) / 127.0
    x_q = torch_mod.round(x_rot / x_scale).clamp(-127.0, 127.0).to(torch_mod.int8).contiguous()
    return x_q, x_scale


def _cuda_device_capability(torch_mod, device) -> tuple[int, int]:
    idx = device.index if device.index is not None else torch_mod.cuda.current_device()
    cap = _SM_CAPABILITY_CACHE.get(idx)
    if cap is None:
        raw = torch_mod.cuda.get_device_capability(device)
        cap = (int(raw[0]), int(raw[1]))
        _SM_CAPABILITY_CACHE[idx] = cap
    return cap


def _cuda_supports_triton_convrot(torch_mod, device) -> bool:
    try:
        return _cuda_device_capability(torch_mod, device) >= (8, 0)
    except Exception:
        return False


def rotate_and_quantize_int8(torch_mod, x_2d, hadamard, group_size: int, *, use_triton: bool = True):
    global _TRITON_DISABLED_REASON
    if (
        use_triton
        and TRITON_AVAILABLE
        and _TRITON_DISABLED_REASON is None
        and x_2d.is_cuda
        and _cuda_supports_triton_convrot(torch_mod, x_2d.device)
        and _is_standard_convrot_hadamard(torch_mod, hadamard, group_size)
    ):
        try:
            x_q, x_scale = rotate_and_quantize_int8_triton(torch_mod, x_2d, group_size)
            return x_q, x_scale, "triton"
        except Exception as exc:
            if _is_oom(torch_mod, exc):
                raise
            _TRITON_DISABLED_REASON = f"{type(exc).__name__}: {exc}"[:300]
            x_q, x_scale = rotate_and_quantize_int8_pytorch(torch_mod, x_2d, hadamard, group_size)
            return x_q, x_scale, "pytorch_triton_fallback"
    x_q, x_scale = rotate_and_quantize_int8_pytorch(torch_mod, x_2d, hadamard, group_size)
    return x_q, x_scale, "pytorch"


def int8_gemm(torch_mod, x_q, weight_q):
    """Exact int8 x int8 -> int32 matrix multiply handling CUDA _int_mm alignment boundaries.

    x_q: (M, K) int8 contiguous
    weight_q: (N, K) int8 contiguous
    returns: (M, N) int32
    """
    m, k = x_q.shape
    n, wk = weight_q.shape
    if wk != k:
        raise ValueError(f"Mismatched K dimensions: x_q={k}, weight_q={wk}")
    x_q = x_q.contiguous()
    weight_q = weight_q.contiguous()

    if x_q.is_cuda:
        if k % 8 != 0 or n % 8 != 0:
            raise ValueError(f"CUDA torch._int_mm requires K ({k}) and N ({n}) divisible by 8")
        # PyTorch CUDA _int_mm requires M > 16 and prefers 16-aligned rows.
        if m <= 16 or (m % 16) != 0:
            m_pad = max(32, ((m + 15) // 16) * 16)
            x_pad = torch_mod.zeros((m_pad, k), device=x_q.device, dtype=torch_mod.int8)
            x_pad[:m] = x_q
            return torch_mod._int_mm(x_pad, weight_q.t())[:m]
        return torch_mod._int_mm(x_q, weight_q.t())

    # Pure CPU deterministic exact int32 equivalent (bit-identical to _int_mm).
    if m <= 16 or (m % 16) != 0:
        m_pad = max(32, ((m + 15) // 16) * 16)
        x_pad = torch_mod.zeros((m_pad, k), device=x_q.device, dtype=torch_mod.int8)
        x_pad[:m] = x_q
        return torch_mod.matmul(x_pad.to(torch_mod.int32), weight_q.to(torch_mod.int32).t())[:m]
    return torch_mod.matmul(x_q.to(torch_mod.int32), weight_q.to(torch_mod.int32).t())


def _normalize_weight_scale(torch_mod, weight_scale, out_features: int, device):
    if weight_scale is None:
        return None
    ver = _tensor_version(weight_scale)
    key = (
        id(weight_scale),
        weight_scale.data_ptr(),
        tuple(weight_scale.shape),
        str(weight_scale.device),
        str(weight_scale.dtype),
        out_features,
        str(device),
        ver,
    )
    if ver is not None:
        entry = _WEIGHT_SCALE_CACHE.get(key)
        if entry is not None and entry[0]() is weight_scale:
            return entry[1]
    numel = weight_scale.numel()
    if numel == 1:
        scale = weight_scale.to(device=device, dtype=torch_mod.float32).reshape(1, 1)
    elif numel == out_features:
        scale = weight_scale.to(device=device, dtype=torch_mod.float32).reshape(1, out_features)
    else:
        scale = None
    if scale is not None and not bool(torch_mod.isfinite(scale).all()):
        scale = None
    if ver is not None:
        if len(_WEIGHT_SCALE_CACHE) >= _MAX_WEIGHT_SCALE_CACHE:
            _WEIGHT_SCALE_CACHE.clear()
        try:
            ref = weakref.ref(weight_scale)
            _WEIGHT_SCALE_CACHE[key] = (ref, scale)
            weakref.finalize(weight_scale, _WEIGHT_SCALE_CACHE.pop, key, None)
        except TypeError:
            pass
    return scale


def _cuda_supports_int8_tensorcore(torch_mod, device) -> bool:
    return _cuda_device_capability(torch_mod, device) >= (7, 5)


def int8_convrot_linear(
    torch_mod,
    x,
    weight,
    weight_scale,
    hadamard,
    group_size: int,
    *,
    bias=None,
    pre_quant_scale=None,
    use_triton: bool = True,
):
    """Run one ConvRot INT8 linear forward pass and return (output, backend_tag)."""
    orig_shape = x.shape
    out_dtype = x.dtype
    in_features = weight.shape[1]
    out_features = weight.shape[0]
    if orig_shape[-1] != in_features:
        raise ValueError(f"Input last dim {orig_shape[-1]} != weight in_features {in_features}")

    if pre_quant_scale is not None:
        x = x * pre_quant_scale.to(device=x.device, dtype=out_dtype)

    x_2d = x.reshape(-1, in_features)
    w_scale = _normalize_weight_scale(torch_mod, weight_scale, out_features, x.device)
    if w_scale is None:
        raise ValueError("Unsupported or non-finite weight_scale")

    x_q, x_scale, backend = rotate_and_quantize_int8(
        torch_mod, x_2d, hadamard, group_size, use_triton=use_triton,
    )
    acc_i32 = int8_gemm(torch_mod, x_q, weight)
    out = acc_i32.to(torch_mod.float32)
    out.mul_(x_scale)
    out.mul_(w_scale)
    out = out.to(out_dtype)
    if bias is not None:
        out = out + bias.to(device=x.device, dtype=out_dtype)
    return out.reshape(*orig_shape[:-1], out_features), backend


def _is_oom(torch_mod, exc: BaseException) -> bool:
    oom_type = getattr(torch_mod, "OutOfMemoryError", None)
    if oom_type is not None and isinstance(exc, oom_type):
        return True
    cuda_oom = getattr(getattr(torch_mod, "cuda", None), "OutOfMemoryError", None)
    if cuda_oom is not None and isinstance(exc, cuda_oom):
        return True
    return "out of memory" in str(exc).lower()


class Int8ConvRotFastPath:
    """Safe, reversible runtime hook installing native INT8 ConvRot on linear layers."""

    def __init__(self, torch_mod=None, *, use_triton: bool = True, allow_cpu: bool = True):
        if torch_mod is None:
            import torch as torch_mod
        self.torch = torch_mod
        self.use_triton = bool(use_triton)
        self.allow_cpu = bool(allow_cpu)
        self.wrapped_layers = 0
        self.counts: Counter[str] = Counter()
        self.fallbacks: Counter[str] = Counter()

    def _reject_reason(self, layer, x) -> str | None:
        torch = self.torch
        if getattr(layer, "lora_deltas", None):
            return "lora_deltas"
        if getattr(layer, "weight_function", None) or getattr(layer, "bias_function", None):
            return "weight_or_bias_function"
        weight = getattr(layer, "weight", None)
        if weight is None or getattr(weight, "dtype", None) != torch.int8:
            return "weight_dtype"
        if getattr(weight, "ndim", 0) != 2:
            return "weight_ndim"
        hadamard = getattr(layer, "convrot_hadamard", None)
        group_size = getattr(layer, "convrot_groupsize", None)
        if hadamard is None or group_size is None:
            return "no_convrot"
        if not is_valid_convrot_groupsize(group_size):
            return "invalid_groupsize"
        out_features, in_features = weight.shape
        if in_features % group_size != 0:
            return "dim_not_divisible_by_groupsize"
        if tuple(hadamard.shape) != (group_size, group_size):
            return "invalid_hadamard_shape"
        weight_scale = getattr(layer, "weight_scale", None)
        if weight_scale is None:
            return "no_weight_scale"
        if weight_scale.numel() not in (1, out_features):
            return "unsupported_weight_scale"
        if x.ndim < 2 or x.numel() == 0 or x.shape[-1] != in_features:
            return "invalid_input"
        if x.dtype not in (torch.bfloat16, torch.float16, torch.float32):
            return "input_dtype"
        dev_type = x.device.type
        if dev_type == "cuda":
            if weight.device != x.device:
                return "weight_device"
            if not _cuda_supports_int8_tensorcore(torch, x.device):
                return "unsupported_sm"
            if in_features % 8 != 0 or out_features % 8 != 0:
                return "unaligned_cuda_mm"
        elif dev_type == "cpu":
            if not self.allow_cpu:
                return "cpu_disabled"
            if weight.device != x.device:
                return "weight_device"
        else:
            return "unsupported_device"
        return None

    def _run_layer(self, layer, original, x):
        reason = self._reject_reason(layer, x)
        if reason is not None:
            self.fallbacks[reason] += 1
            return original(x)
        try:
            out, backend = int8_convrot_linear(
                self.torch,
                x,
                layer.weight,
                layer.weight_scale,
                layer.convrot_hadamard,
                layer.convrot_groupsize,
                bias=getattr(layer, "bias", None),
                pre_quant_scale=getattr(layer, "pre_quant_scale", None),
                use_triton=self.use_triton,
            )
        except Exception as exc:
            if _is_oom(self.torch, exc):
                raise
            self.fallbacks["kernel_error"] += 1
            return original(x)
        self.counts["hits"] += 1
        if backend == "pytorch_triton_fallback":
            self.counts["pytorch_hits"] += 1
            self.fallbacks["triton_fallback"] += 1
        else:
            self.counts[f"{backend}_hits"] += 1
        return out

    @contextmanager
    def install(self, modules, linear_type=None):
        """Wrap eligible linear modules in-place and restore cleanly on exit."""
        if modules is None:
            yield self
            return
        if hasattr(modules, "modules") and callable(modules.modules):
            roots = [modules]
        else:
            roots = [m for m in modules if m is not None and hasattr(m, "modules")]

        wrapped_forward = []
        wrapped_prepared = []
        seen = set()
        try:
            for root in roots:
                for layer in root.modules():
                    lid = id(layer)
                    if lid in seen:
                        continue
                    seen.add(lid)
                    if linear_type is not None and not isinstance(layer, linear_type):
                        continue
                    if not hasattr(layer, "forward_comfy_cast_weights"):
                        continue
                    if "forward_comfy_cast_weights" in vars(layer):
                        continue
                    original = layer.forward_comfy_cast_weights

                    def _make_forward(target_layer, orig_fn):
                        def _wrapped(x):
                            return self._run_layer(target_layer, orig_fn, x)
                        return _wrapped

                    layer.forward_comfy_cast_weights = _make_forward(layer, original)
                    wrapped_forward.append(layer)

                    if hasattr(layer, "prepared_linear") and "prepared_linear" not in vars(layer):
                        orig_prepared = layer.prepared_linear

                        def _make_prepared(target_layer, orig_ctx, orig_fwd):
                            @contextmanager
                            def _wrapped_prepared(sample):
                                reason = self._reject_reason(target_layer, sample)
                                if reason is None:
                                    yield lambda chunk: self._run_layer(target_layer, orig_fwd, chunk)
                                else:
                                    self.fallbacks[reason] += 1
                                    with orig_ctx(sample) as fn:
                                        yield fn
                            return _wrapped_prepared

                        layer.prepared_linear = _make_prepared(layer, orig_prepared, original)
                        wrapped_prepared.append(layer)

            self.wrapped_layers += len(wrapped_forward)
            yield self
        finally:
            for layer in reversed(wrapped_prepared):
                try:
                    del layer.prepared_linear
                except AttributeError:
                    pass
            for layer in reversed(wrapped_forward):
                try:
                    del layer.forward_comfy_cast_weights
                except AttributeError:
                    pass

    def receipt(self) -> dict:
        return {
            "wrapped_layers": self.wrapped_layers,
            "hits": int(self.counts.get("hits", 0)),
            "triton_hits": int(self.counts.get("triton_hits", 0)),
            "pytorch_hits": int(self.counts.get("pytorch_hits", 0)),
            "fallbacks": dict(self.fallbacks),
            "triton_available": bool(TRITON_AVAILABLE),
            "triton_requested": bool(self.use_triton),
            "triton_disabled_reason": _TRITON_DISABLED_REASON,
        }
