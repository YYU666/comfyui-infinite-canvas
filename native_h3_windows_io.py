"""Read large text tensors without displacing repeatedly-used diffusion weights from Windows' file cache."""
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import struct


class UnbufferedTensors:
    def __init__(self, path):
        from ctypes import WinDLL
        kernel = WinDLL("kernel32", use_last_error=True)
        self.open_file = kernel.CreateFileW
        self.open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self.open_file.restype = wintypes.HANDLE
        self.seek = kernel.SetFilePointerEx
        self.seek.argtypes = [wintypes.HANDLE, ctypes.c_longlong, ctypes.c_void_p, wintypes.DWORD]
        self.read = kernel.ReadFile
        self.read.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        self.close_handle = kernel.CloseHandle
        self.close_handle.argtypes = [wintypes.HANDLE]
        # The caller already validated this safetensors header with safe_open.
        path = self.path = Path(path)
        with path.open("rb") as stream:
            header_size, = struct.unpack("<Q", stream.read(8))
            if header_size > 100_000_000:
                raise ValueError("H3 权重索引过大。")
            self.header = json.loads(stream.read(header_size))
        self.start = 8 + header_size
        flags = 0x20000000  # FILE_FLAG_NO_BUFFERING
        self.handle = self.open_file(str(path), 0x80000000, 1, None, 3, flags, None)
        if self.handle == wintypes.HANDLE(-1).value:
            self.handle = None
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.handle is not None:
            self.close_handle(self.handle)
            self.handle = None

    def tensor(self, file, name):
        import torch
        spec = self.header[name]
        start, end = spec["data_offsets"]
        size = end - start
        dtype = {"BF16": torch.bfloat16, "F16": torch.float16, "F32": torch.float32,
                 "I8": torch.int8, "U8": torch.uint8}.get(spec["dtype"])
        if dtype is None or size > 1024**3:
            if file is not None:
                return file.get_tensor(name)
            from safetensors import safe_open
            with safe_open(self.path, framework="pt", device="cpu") as source:
                return source.get_tensor(name)
        offset = self.start + start
        def buffered():
            # A small scale or quantization descriptor should not map the entire
            # encoder. DiskTextBlock repeatedly requests these between large reads.
            if not size:
                return torch.empty(spec["shape"], dtype=dtype)
            data = bytearray(size)
            with self.path.open("rb") as source:
                source.seek(offset)
                if source.readinto(data) != size:
                    raise OSError("H3 文本权重读取不完整。")
            return torch.frombuffer(data, dtype=dtype).reshape(spec["shape"])
        if self.handle is None or size < 1024**2:
            return buffered()
        # FILE_FLAG_NO_BUFFERING requires aligned offsets, lengths and addresses.
        alignment = 4096
        lead = offset % alignment
        length = ((lead + size + alignment - 1) // alignment) * alignment
        buf = torch.empty(length + alignment, dtype=torch.uint8, device="cpu")
        aligned = (-buf.data_ptr()) % alignment
        actual = wintypes.DWORD()
        if (not self.seek(self.handle, offset - lead, None, 0)
                or not self.read(self.handle, buf.data_ptr() + aligned, length, ctypes.byref(actual), None)
                or actual.value < lead + size):
            # Some network shares and storage drivers cannot do unbuffered IO.
            # Read from the ordinary file handle for the rest of this encoding.
            self.close()
            return buffered()
        begin = aligned + lead
        if begin % dtype.itemsize:
            return buffered()
        return buf[begin:begin + size].view(dtype).reshape(spec["shape"])
