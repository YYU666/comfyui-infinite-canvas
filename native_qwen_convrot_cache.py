"""Opt-in, per-sample BF16 ConvRot operand reuse for the T04B diagnostic."""
from collections import Counter
from contextlib import contextmanager
import time


MIB = 1024 ** 2
GIB = 1024 ** 3
MAX_MIB = 512
BUDGET_ENV = "REFMUSE_QWEN_CONVROT_CACHE_MIB"


def experiment_budget(request, env, profile, benchmark_flag):
    value = env.get(BUDGET_ENV, "")
    if request.get("qwenNativeProfile") != profile or env.get(benchmark_flag) != "1":
        return None
    if not (value.isascii() and value.isdecimal() and len(value) <= 3):
        return None
    mib = int(value)
    return mib * MIB if mib <= MAX_MIB else None


def operand_identity(tensor):
    if tensor is None:
        return None
    return (id(tensor), tensor.data_ptr(), tensor.shape, tensor.stride(), tensor.device, tensor.dtype,
            None if tensor.is_inference() else tensor._version)


class ConvRotStepProbe:
    # Observe the step boundary before the numerics and progress hooks.
    priority = 2000

    def __init__(self, torch, dit, device, limit, reserve, free_memory, *, event=None, clock=time.perf_counter_ns):
        self.torch = torch
        self.dit = dit
        self.device = torch.device(device)
        self.limit = limit
        self.reserve = reserve
        self.free_memory = free_memory
        self.event = event
        self.clock = clock
        self.revision = dit.effective_revision
        self.entries = {}
        self.bytes = 0
        self.peak = 0
        self.layers = 0
        self.blocked = None
        self.start = None
        self.edge = None
        self.events = []
        self.steps = []
        self.step = 1
        self.total = None
        self.check_headroom = True
        self.counts = Counter()
        self.fallbacks = Counter()

    @contextmanager
    def install(self, linear_type):
        wrapped = []
        try:
            for layer in self.dit.module.modules():
                if (isinstance(layer, linear_type) and layer.weight.dtype == self.torch.int8
                        and layer.convrot_hadamard is not None
                        and "_prepare_dequant_operand" not in vars(layer)):
                    original = layer._prepare_dequant_operand
                    wrapped.append(layer)
                    layer._prepare_dequant_operand = self._wrap(layer, original)
            self.layers = len(wrapped)
            yield
        finally:
            for layer in reversed(wrapped):
                del layer._prepare_dequant_operand
            self.clear()

    def _wrap(self, layer, original):
        def prepare(dtype, device, *args, **kwargs):
            return self._prepare(layer, original, dtype, device, args, kwargs)
        return prepare

    def _prepare(self, layer, original, dtype, device, args, kwargs):
        def prepare():
            return original(dtype, device, *args, **kwargs)

        deltas = kwargs.get("deltas", args[0] if args else None)
        if not self.limit:
            return self._fallback("budget_disabled", prepare)
        if self.blocked:
            return self._fallback(self.blocked, prepare)
        if self.dit.effective_revision != self.revision:
            self._block("weight_revision")
            return self._fallback(self.blocked, prepare)
        if self.dit.is_streaming:
            self._block("streaming")
            return self._fallback(self.blocked, prepare)
        if dtype != self.torch.bfloat16:
            return self._fallback("compute_dtype", prepare)
        if self.torch.device(device) != self.device or layer.weight.device != self.device:
            return self._fallback("operand_device", prepare)
        if (layer.lora_deltas or deltas or layer._forward_pre_hooks or layer._forward_hooks
                or layer.weight_function or layer.bias_function):
            return self._fallback("layer_patch", prepare)
        if self.check_headroom:
            self.check_headroom = False
            if not self._has_headroom(0):
                self._block("headroom")
                return self._fallback(self.blocked, prepare)

        tensors = (layer.weight, layer.weight_scale, layer.convrot_hadamard, layer.bias)
        try:
            key = (layer.convrot_groupsize, *(operand_identity(tensor) for tensor in tensors))
        except RuntimeError:
            return self._fallback("operand_identity", prepare)
        layer_id = id(layer)
        entry = self.entries.get(layer_id)
        if entry is not None:
            old_key, operand, size, admitted_step = entry
            if old_key == key:
                self.counts["cross_step_hits" if admitted_step != self.step else "same_step_hits"] += 1
                return operand
            del self.entries[layer_id]
            self.bytes -= size
            del entry, operand
            self.counts["invalidations"] += 1
        self.counts["misses"] += 1
        if layer.weight_scale is None:
            return self._fallback("layer_format", prepare)

        # Weight and optional bias, each charged as BF16 even if bias aliases a model buffer.
        size = 2 * (layer.weight.numel() + (layer.bias.numel() if layer.bias is not None else 0))
        if self.bytes + size > self.limit:
            return self._fallback("budget", prepare)
        if not self._has_headroom(size):
            return self._fallback("headroom", prepare)
        operand = self._original(prepare)
        if not self.blocked:
            weight, bias, result_dtype = operand
            if (result_dtype != dtype or weight.shape != layer.weight.shape
                    or any(t is not None and (t.device != self.device or t.dtype != dtype)
                           for t in (weight, bias))):
                self.fallbacks["operand_layout"] += 1
            else:
                self.entries[layer_id] = (key, operand, size, self.step)
                self.bytes += size
                self.peak = max(self.peak, self.bytes)
                self.counts["stores"] += 1
        return operand

    def _has_headroom(self, extra):
        try:
            return self.free_memory() >= self.reserve + extra
        except (RuntimeError, OSError, TypeError):
            return False

    def _fallback(self, reason, prepare):
        self.fallbacks[reason] += 1
        return self._original(prepare)

    def _original(self, prepare):
        try:
            return prepare()
        except self.torch.OutOfMemoryError:
            if not self.entries:
                raise
        # Drop retained operands and leave the original arithmetic in charge of the retry.
        self._block("allocation_retry")
        self.fallbacks["allocation_retry"] += 1
        return prepare()

    def clear(self):
        self.entries.clear()
        self.bytes = 0

    def _block(self, reason):
        self.clear()
        self.blocked = reason

    def _event(self):
        if self.event is not None:
            try:
                mark = self.event()
                mark.record()
                return mark
            except RuntimeError:
                self.event = None
        return None

    def on_start(self, total_steps):
        self.total = total_steps
        self.resume_step()

    def resume_step(self):
        # The Worker calls this after reporting the preceding step's progress.
        self.start = self.clock()
        self.edge = self._event()

    def on_step(self, step_index, total_steps, x, sigma, denoised_x0):
        now = self.clock()
        end = self._event()
        self.events.append((self.edge, end))
        self.steps.append({"step": step_index + 1, "wall_interval_ms": round((now - self.start) / 1e6, 3),
                           "counts": dict(self.counts), "fallbacks": dict(self.fallbacks),
                           "retained_bytes": self.bytes})
        self.step = step_index + 2
        self.start, self.edge = now, end
        self.counts.clear()
        self.fallbacks.clear()
        self.check_headroom = True

    def on_end(self):
        self.clear()

    def receipt(self, completed):
        rows = []
        for row, (start, end) in zip(self.steps, self.events, strict=True):
            ms = None
            if completed and start is not None and end is not None:
                try:
                    ms = round(start.elapsed_time(end), 3)
                except RuntimeError:
                    pass
            rows.append(dict(row, cuda_stream_interval_ms=ms))
        return {"complete": bool(completed and self.total is not None and len(rows) == self.total),
                "budget_bytes": self.limit, "headroom_reserve_bytes": self.reserve,
                "peak_retained_bytes": self.peak, "wrapped_layers": self.layers,
                "steps": rows, "partial_step": {"counts": dict(self.counts), "fallbacks": dict(self.fallbacks)}}
