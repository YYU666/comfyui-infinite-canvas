"""Read one original H3 text block at a time for the frozen H3 video recipe."""
from pathlib import Path
import sys

from safetensors import safe_open
import torch
from torch import nn


class DiskEmbedding(nn.Module):
    def __init__(self, path):
        super().__init__()
        self.path = path

    def forward(self, ids):
        unique, inverse = ids.cpu().unique(sorted=True, return_inverse=True)
        with safe_open(self.path, framework="pt", device="cpu") as file:
            table = file.get_slice("model.embed_tokens.weight")
            rows = torch.cat([table[i:i + 1] for i in unique.tolist()])
        return rows[inverse].to(ids.device)


class DiskTextBlock(nn.Module):
    def __init__(self, path, prefix, names, block_type, cfg, ops, reader=None):
        super().__init__()
        self.path, self.prefix, self.names = path, prefix, names
        self.block_type, self.cfg, self.ops = block_type, cfg, ops
        self.reader = reader

    def read_weights(self):
        if self.reader is not None:
            return {name: self.reader.tensor(None, self.prefix + name) for name in self.names}
        with safe_open(self.path, framework="pt", device="cpu") as file:
            return {name: file.get_tensor(self.prefix + name) for name in self.names}

    def forward(self, hidden, cos, sin, mask):
        block = self.block_type(self.cfg, self.ops, device="meta").requires_grad_(False)
        weights = self.read_weights()
        required = dict(block.named_parameters())
        if required.keys() - weights.keys():
            raise ValueError(f"H3 文本权重不完整：{self.prefix}")
        for name, value in weights.items():
            if name.endswith(".weight") and value.dtype == torch.int8:
                base = name.removesuffix(".weight")
                if base + ".weight_scale" not in weights or base + ".comfy_quant" not in weights:
                    raise ValueError(f"H3 INT8 权重缺少量化参数：{self.prefix}{base}")
        info = block.load_state_dict(weights, strict=False, assign=True)
        if info.unexpected_keys or any(p.is_meta for p in block.parameters()):
            raise ValueError(f"H3 文本层与权重布局不符：{self.prefix}")
        del weights
        block.to(hidden.device)
        return block(hidden, cos, sin, mask)


def encode_streamed_text(path: Path, prompt: str, ops, device: str, on_layer=None, *, prompt_dialect=None,
                         first_frame=None, references=None):
    reader = None
    if sys.platform == "win32":
        from native_h3_windows_io import UnbufferedTensors
        # Parse only files accepted by safetensors before consuming their offsets.
        with safe_open(path, framework="pt", device="cpu"):
            pass
        try:
            reader = UnbufferedTensors(path)
        except OSError:
            pass
    try:
        return _encode_blocks(path, prompt, ops, device, on_layer, reader, prompt_dialect, first_frame, references)
    finally:
        if reader is not None:
            reader.close()


def _encode_blocks(path, prompt, ops, device, on_layer, reader, prompt_dialect, first_frame, references):
    from src.platform.runtime.native.detect.te_detect import detect_te_config
    from src.platform.runtime.native.text_encoders.loader import _build_config
    from src.platform.runtime.native.text_encoders.qwen3 import (
        MiniMaxH3TextEncoder, Qwen3Config, Qwen3Model,
    )
    from src.platform.runtime.native.text_encoders.tokenization import MiniMaxH3Tokenizer

    initial = path.stat()
    with safe_open(path, framework="pt", device="cpu") as file:
        shapes = {k: torch.empty(file.get_slice(k).get_shape(), device="meta") for k in file.keys()}
    spec = detect_te_config(shapes)
    if not spec or spec.get("variant") != "qwen3vl_32b":
        raise ValueError("当前逐层文本编码仅支持 H3 原版 32B 文本权重。")
    vision = first_frame is not None or references is not None
    cfg = Qwen3Config.from_dict(_build_config(dict(spec, vision=vision), shapes))
    model = Qwen3Model(cfg, ops, device="meta")
    if vision:
        with safe_open(path, framework="pt", device="cpu") as file:
            weights = {key.removeprefix("visual."): file.get_tensor(key)
                       for key in file.keys() if key.startswith("visual.")}
        model.visual.load_state_dict(weights, assign=True, strict=True)
        del weights
        model.visual.to(device)
    model.model.embed_tokens = DiskEmbedding(path)
    count = len(model.model.layers)
    for i, original in enumerate(model.model.layers):
        prefix = f"model.layers.{i}."
        names = [k[len(prefix):] for k in shapes if k.startswith(prefix)]
        block = DiskTextBlock(path, prefix, names, type(original), cfg, ops, reader)
        completed = i + 1
        if on_layer and (completed % 5 == 0 or completed == count):
            def notify(module, inputs, output, completed=completed):
                on_layer(completed, count)
            block.register_forward_hook(notify)
        model.model.layers[i] = block
    model.post_load()
    tokenizer = MiniMaxH3Tokenizer()
    from native_h3_video_prompt import video_tokenizer
    encoder = MiniMaxH3TextEncoder(model, video_tokenizer(tokenizer, prompt_dialect), variant=spec["variant"], device=device)
    if references is not None:
        result = encoder.encode_reference_request(prompt, references)
    elif first_frame is not None:
        from src.pipelines.pipes.model_loader.minimax_h3.clip import _to_hwc_float01
        result = encoder.encode_request(prompt, images=[_to_hwc_float01(first_frame)])
    else:
        result = encoder.encode_request(prompt)
    final = path.stat()
    if (initial.st_ino, initial.st_size, initial.st_mtime_ns) != (final.st_ino, final.st_size, final.st_mtime_ns):
        raise ValueError("编码期间文本权重文件发生变化，请重新提交。")
    return result
