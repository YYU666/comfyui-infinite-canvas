"""Bounded, local CPU storage for whole-frame Qwen reference latents."""
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import uuid4


MAX_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 16
KEY = re.compile(r"[a-f0-9]{64}\.safetensors")


def cache_key(identity, references, index):
    payload = json.dumps([1, identity, references, index], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def tensor_digest(tensor):
    from torch import uint8

    return hashlib.sha256(tensor.contiguous().view(uint8).numpy().tobytes()).hexdigest()


class ReferenceCache:
    def __init__(self, root):
        self.root = Path(root)

    def _path(self, key):
        return self.root / (key + ".safetensors")

    def lookup(self, key, shape, dtype):
        from safetensors import SafetensorError, safe_open

        path = self._path(key)
        try:
            if self.root.resolve() != self.root.absolute() or path.is_symlink() or not 0 < path.stat().st_size <= MAX_BYTES:
                return None
            with safe_open(str(path), framework="pt", device="cpu") as file:
                metadata = file.metadata() or {}
                if metadata.get("key") != key or list(file.keys()) != ["reference"]:
                    return None
                tensor = file.get_tensor("reference")
                if tensor.shape == shape and tensor.dtype == dtype and metadata.get("sha256") == tensor_digest(tensor):
                    return tensor.clone()
        except (OSError, ValueError, RuntimeError, SafetensorError):
            pass
        return None

    def save(self, key, tensor):
        from safetensors import SafetensorError
        from safetensors.torch import save_file

        if tensor.numel() * tensor.element_size() + 4096 > MAX_BYTES:
            return
        temp = self.root / (uuid4().hex + ".partial")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            if self.root.resolve() != self.root.absolute():
                return
            entries = []
            for path in self.root.iterdir():
                if re.fullmatch(r"[a-f0-9]{32}\.partial", path.name) and path != temp and not path.is_symlink():
                    path.unlink(missing_ok=True)
                if KEY.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                    entries.append((path.stat(), path))
            total = sum(stat.st_size for stat, _ in entries)
            count = len(entries)
            needed = tensor.numel() * tensor.element_size() + 4096
            for stat, path in sorted(entries, key=lambda item: item[0].st_mtime_ns):
                if total + needed <= MAX_BYTES and count < MAX_ENTRIES:
                    break
                path.unlink()
                count -= 1
                total -= stat.st_size
            cpu = tensor.detach().to("cpu").contiguous()
            save_file({"reference": cpu}, str(temp), metadata={"key": key, "sha256": tensor_digest(cpu)})
            os.replace(temp, self._path(key))
        except (OSError, ValueError, RuntimeError, SafetensorError):
            pass
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
