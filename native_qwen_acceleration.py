"""P1 acceleration switches, capability probing, and safe CPU/GPU fallbacks for native Qwen 2.1.

All switches default to conservative P0-identical behavior (SDPA attention, FBCache off,
PotionUI fused_elementwise off) so existing callers, projects, and tests remain unchanged
unless explicitly opted in.
"""
from __future__ import annotations

from contextlib import contextmanager
import importlib.metadata
import importlib.util
import inspect
import math
import os

ATTENTION_BACKEND_ENV = "REFMUSE_QWEN_ATTENTION_BACKEND"
SAGE_ATTENTION_ENV = "REFMUSE_QWEN_SAGE_ATTENTION"
FUSED_ELEMENTWISE_ENV = "REFMUSE_QWEN_FUSED_ELEMENTWISE"
SPEED_MODE_ENV = "REFMUSE_QWEN_SPEED_MODE"
FBCACHE_THRESHOLD_ENV = "REFMUSE_QWEN_FBCACHE_THRESHOLD"
FBCACHE_WARMUP_ENV = "REFMUSE_QWEN_FBCACHE_WARMUP"
FBCACHE_MAX_SKIP_ENV = "REFMUSE_QWEN_FBCACHE_MAX_SKIP"

KNOWN_ATTENTION_BACKENDS = frozenset({"sdpa", "auto", "sage2", "sage", "flash", "sage3"})
DEFAULT_FBCACHE_OPTIONS = {
    "rel_threshold": 0.08,
    "warmup_steps": 4,
    "max_consecutive_skips": 3,
}

_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off", ""})


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return None


def probe_acceleration_modules() -> dict:
    """Pure-CPU, non-CUDA probe of optional P1 acceleration packages."""
    triton_installed = _has_module("triton")
    sage_installed = _has_module("sageattention")
    sage_version = _package_version("sageattention") if sage_installed else None
    sage_is_v2 = bool(sage_version and str(sage_version).startswith("2"))
    return {
        "triton_available": triton_installed,
        "triton_version": (_package_version("triton") or _package_version("triton-windows")) if triton_installed else None,
        "sageattention_installed": sage_installed,
        "sageattention_version": sage_version,
        "sageattention_is_v2": sage_is_v2,
    }


def resolve_requested_attention_backend(env=None) -> tuple[str, str | None]:
    """Resolve requested attention backend from env. Defaults conservatively to 'sdpa'."""
    source = os.environ if env is None else env
    raw_backend = str(source.get(ATTENTION_BACKEND_ENV, "")).strip().lower()
    if raw_backend:
        if raw_backend in KNOWN_ATTENTION_BACKENDS:
            return raw_backend, None
        return "sdpa", f"invalid_attention_backend:{raw_backend}"

    raw_sage = str(source.get(SAGE_ATTENTION_ENV, "")).strip().lower()
    if raw_sage in _TRUE_WORDS:
        return "sage2", None
    if raw_sage == "auto":
        return "auto", None
    if raw_sage in _FALSE_WORDS:
        return "sdpa", None
    return "sdpa", f"invalid_sage_attention_flag:{raw_sage}"


@contextmanager
def configure_attention_backend(env=None, *, dispatch_mod=None, probe: dict | None = None):
    """Safely configure PotionUI's native attention backend with automatic SDPA fallback.

    Yields a telemetry dict containing requested/active/available/fallback_reason and
    restores the prior override on exit.
    """
    requested, parse_fallback = resolve_requested_attention_backend(env)
    info_probe = probe if probe is not None else probe_acceleration_modules()

    telemetry = {
        "requested": requested,
        "active": "sdpa",
        "available": ["sdpa"],
        "fallback_reason": parse_fallback,
        "triton_available": bool(info_probe.get("triton_available")),
        "sageattention_installed": bool(info_probe.get("sageattention_installed")),
        "sageattention_version": info_probe.get("sageattention_version"),
    }

    mod = dispatch_mod
    if mod is None:
        try:
            from src.platform.runtime.native.kernels import dispatch as mod
        except Exception:
            mod = None

    if mod is None:
        if requested != "sdpa" and telemetry["fallback_reason"] is None:
            telemetry["fallback_reason"] = "engine_dispatch_unavailable"
        yield telemetry
        return

    prev_override = None
    has_override_api = hasattr(mod, "set_backend_override") and hasattr(mod, "get_backend_override")
    if has_override_api:
        try:
            prev_override = mod.get_backend_override()
        except Exception:
            prev_override = None

    try:
        available = list(mod.available_backends()) if hasattr(mod, "available_backends") else ["sdpa"]
    except Exception:
        available = ["sdpa"]
    if not available:
        available = ["sdpa"]
    telemetry["available"] = available

    applied_override = None
    override_changed = False
    dispatch_counts: dict[str, int] = {}
    orig_resolve = getattr(mod, "_resolve_dispatch", None)
    wrapped_resolve = False
    try:
        if requested == "sdpa":
            applied_override = "sdpa"
        elif requested == "auto":
            # Empty override lets PotionUI pick highest available and keep KernelLoadError -> SDPA fallback.
            applied_override = None
        else:
            if requested in ("sage2", "sage"):
                if not info_probe.get("sageattention_installed"):
                    telemetry["fallback_reason"] = "sageattention_not_installed"
                    applied_override = "sdpa"
                elif not info_probe.get("triton_available"):
                    telemetry["fallback_reason"] = "triton_not_installed"
                    applied_override = "sdpa"
                elif requested == "sage2" and not info_probe.get("sageattention_is_v2"):
                    telemetry["fallback_reason"] = "sageattention_not_v2"
                    applied_override = "sdpa"
                elif requested not in available:
                    telemetry["fallback_reason"] = f"{requested}_unavailable"
                    applied_override = "sdpa"
                else:
                    # Prefer unpinned auto when target is already top priority so PotionUI retains
                    # runtime KernelLoadError -> SDPA fallback instead of raising on pinned error.
                    applied_override = None if available[0] == requested else requested
            else:
                if requested not in available:
                    telemetry["fallback_reason"] = f"{requested}_unavailable"
                    applied_override = "sdpa"
                else:
                    applied_override = None if available[0] == requested else requested

        if has_override_api:
            mod.set_backend_override(applied_override)
            override_changed = True

        if callable(orig_resolve):
            def _counted_resolve(*args, **kwargs):
                chosen = orig_resolve(*args, **kwargs)
                key = str(chosen)
                dispatch_counts[key] = dispatch_counts.get(key, 0) + 1
                return chosen

            try:
                setattr(mod, "_resolve_dispatch", _counted_resolve)
                wrapped_resolve = True
            except Exception:
                wrapped_resolve = False

        if hasattr(mod, "get_attention_backend"):
            active = str(mod.get_attention_backend())
        else:
            active = applied_override or available[0]
        telemetry["active"] = active
        telemetry["dispatch_counts"] = dispatch_counts
        if requested not in ("sdpa", "auto") and active != requested and telemetry["fallback_reason"] is None:
            telemetry["fallback_reason"] = f"resolved_to_{active}"
        yield telemetry
    finally:
        if wrapped_resolve:
            try:
                setattr(mod, "_resolve_dispatch", orig_resolve)
            except Exception:
                pass
        broken = getattr(mod, "_broken_kernels", None)
        if isinstance(broken, dict):
            telemetry["broken_kernels"] = {str(k): str(v) for k, v in broken.items()}
        if hasattr(mod, "get_attention_backend"):
            try:
                telemetry["active_after"] = str(mod.get_attention_backend())
            except Exception:
                pass
        if override_changed and has_override_api:
            try:
                mod.set_backend_override(prev_override)
            except Exception:
                pass


@contextmanager
def configure_fused_elementwise(env=None, *, runtime_flags_mod=None, probe: dict | None = None):
    """Opt-in guard for PotionUI's native_fused_elementwise Triton kernels (default off)."""
    source = os.environ if env is None else env
    raw = str(source.get(FUSED_ELEMENTWISE_ENV, "")).strip().lower()
    requested = raw in _TRUE_WORDS
    info_probe = probe if probe is not None else probe_acceleration_modules()
    telemetry = {
        "requested": requested,
        "enabled": False,
        "fallback_reason": None,
    }
    if not requested:
        yield telemetry
        return
    if not info_probe.get("triton_available"):
        telemetry["fallback_reason"] = "triton_not_installed"
        yield telemetry
        return

    mod = runtime_flags_mod
    if mod is None:
        try:
            from src.platform.settings import runtime_flags as mod
        except Exception:
            mod = None
    if mod is None or not hasattr(mod, "runtime_flag_values"):
        telemetry["fallback_reason"] = "runtime_flags_unavailable"
        yield telemetry
        return

    values = mod.runtime_flag_values()
    prev = values.get("native_fused_elementwise", False)
    values["native_fused_elementwise"] = True
    telemetry["enabled"] = True
    try:
        yield telemetry
    finally:
        values["native_fused_elementwise"] = prev


def _parse_float(raw, default: float, *, low: float, high: float) -> float:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val) or val <= low or val > high:
        return default
    return val


def _parse_int(raw, default: int, *, low: int, high: int) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val < low or val > high:
        return default
    return val


def resolve_speed_mode(request: dict | None = None, env=None) -> tuple[str, dict | None, str | None]:
    """Resolve requested speed mode ('standard' or 'fast') and FirstBlockCache options."""
    source = os.environ if env is None else env
    req = request if isinstance(request, dict) else {}

    raw_mode = req.get("qwenSpeedMode")
    if raw_mode is None or str(raw_mode).strip() == "":
        raw_mode = source.get(SPEED_MODE_ENV, "standard")
    mode_str = str(raw_mode).strip().lower()
    if mode_str in ("", "standard", "fidelity", "default"):
        return "standard", None, None
    if mode_str in ("fast", "fbcache", "fast_fbcache"):
        req_opts = req.get("fbcacheOptions") if isinstance(req.get("fbcacheOptions"), dict) else {}
        opts = {
            "rel_threshold": _parse_float(
                req_opts.get("rel_threshold", source.get(FBCACHE_THRESHOLD_ENV)),
                DEFAULT_FBCACHE_OPTIONS["rel_threshold"],
                low=0.0,
                high=0.5,
            ),
            "warmup_steps": _parse_int(
                req_opts.get("warmup_steps", source.get(FBCACHE_WARMUP_ENV)),
                DEFAULT_FBCACHE_OPTIONS["warmup_steps"],
                low=1,
                high=39,
            ),
            "max_consecutive_skips": _parse_int(
                req_opts.get("max_consecutive_skips", source.get(FBCACHE_MAX_SKIP_ENV)),
                DEFAULT_FBCACHE_OPTIONS["max_consecutive_skips"],
                low=1,
                high=16,
            ),
        }
        return "fast", opts, None
    return "standard", None, f"invalid_speed_mode:{mode_str}"


def _callable_accepts_kwarg(fn, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def prepare_step_cache_for_generator(
    gen,
    dit,
    requested_mode: str,
    fbcache_options: dict | None,
    initial_fallback: str | None = None,
) -> tuple[dict | None, dict]:
    """Validate whether generator and model support FirstBlockCache, falling back safely."""
    telemetry = {
        "speed_mode_requested": requested_mode,
        "speed_mode_active": "standard",
        "fbcache_enabled": False,
        "fbcache_options": None,
        "fbcache_fallback_reason": initial_fallback,
    }
    if requested_mode != "fast" or not fbcache_options:
        return None, telemetry

    sample_fn = getattr(gen, "sample", None)
    if not callable(sample_fn) or not _callable_accepts_kwarg(sample_fn, "step_cache_options"):
        telemetry["fbcache_fallback_reason"] = "generator_sample_no_step_cache_options"
        return None, telemetry

    dit_module = getattr(dit, "module", None)
    dit_forward = getattr(dit_module, "forward", None) if dit_module is not None else None
    if callable(dit_forward) and not _callable_accepts_kwarg(dit_forward, "step_cache"):
        telemetry["fbcache_fallback_reason"] = "model_no_step_cache_support"
        return None, telemetry

    opts = dict(fbcache_options)
    telemetry.update(
        speed_mode_active="fast",
        fbcache_enabled=True,
        fbcache_options=opts,
        fbcache_fallback_reason=None,
    )
    return opts, telemetry


@contextmanager
def observe_step_cache_stats(dit, speed_telemetry: dict):
    """Observe FirstBlockCache instances passed into dit.module.forward and record skip stats."""
    if not isinstance(speed_telemetry, dict) or not speed_telemetry.get("fbcache_enabled"):
        yield speed_telemetry
        return
    module = getattr(dit, "module", None)
    orig_forward = getattr(module, "forward", None) if module is not None else None
    if module is None or not callable(orig_forward):
        yield speed_telemetry
        return

    had_instance_attr = "forward" in vars(module)
    seen_caches: dict[int, object] = {}

    def _observed_forward(*args, **kwargs):
        sc = kwargs.get("step_cache")
        if sc is not None:
            seen_caches[id(sc)] = sc
        return orig_forward(*args, **kwargs)

    setattr(module, "forward", _observed_forward)
    try:
        yield speed_telemetry
    finally:
        if had_instance_attr:
            setattr(module, "forward", orig_forward)
        else:
            try:
                delattr(module, "forward")
            except AttributeError:
                pass

        computed = 0
        skipped = 0
        for cache in seen_caches.values():
            stats_fn = getattr(cache, "stats", None)
            if callable(stats_fn):
                try:
                    st = stats_fn()
                    computed += int(st.get("computed", 0))
                    skipped += int(st.get("skipped", 0))
                except Exception:
                    pass
        total = computed + skipped
        speed_telemetry["fbcache_stats"] = {
            "branches": len(seen_caches),
            "computed_steps": computed,
            "skipped_steps": skipped,
            "total_steps": total,
            "skip_ratio": round(skipped / total, 4) if total > 0 else 0.0,
        }
