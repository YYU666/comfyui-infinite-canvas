"""Local-only credentials and outbound destinations for the cloud providers."""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


PROVIDERS = {
    "openai": ("OPENAI_API_KEY", "https://api.openai.com"),
    "gemini": ("GEMINI_API_KEY", "https://generativelanguage.googleapis.com"),
}
HOST = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.I | re.ASCII)
PATH = re.compile(r"(?:/[A-Za-z0-9][A-Za-z0-9._~-]*)*/?")
KEY = re.compile(r"[!-~]{8,1024}")
LOOPBACK = {"localhost", "127.0.0.1"}
NUMERIC_HOST = re.compile(r"(?:[0-9]+|0x[0-9a-f]*)(?:\.(?:[0-9]+|0x[0-9a-f]*))*")
NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
SECRET_PATTERN = re.compile(r"(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{30,})")
MAX_RESPONSE = 112 * 1024 * 1024


class CloudError(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status


def provider_config(provider):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise CloudError("CLOUD_PROVIDER", "请选择支持的云服务商。")
    return PROVIDERS[provider]


def environment_keys():
    return {key for env, _ in PROVIDERS.values()
            if KEY.fullmatch(key := os.environ.get(env, "").strip())}


def bad_url():
    return CloudError("CLOUD_URL", "云服务地址须使用公开 HTTPS。仅显式测试模式允许 localhost / 127.0.0.1 的 HTTP 地址。")


def allow_http_mock(host):
    return os.environ.get("H3_WORKBENCH_TEST_MODE") == "1" and host in LOOPBACK


def parse_base(value):
    if not isinstance(value, str) or len(value) > 512 or re.search(r"[^!-~]|[?#\\%@]", value):
        raise bad_url()
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        raise bad_url() from None
    if (not HOST.fullmatch(host) or not PATH.fullmatch(parsed.path)
            or parsed.netloc.lower() != host + (f":{port}" if port is not None else "")
            or port == 0 or parsed.scheme not in {"http", "https"}
            or (parsed.scheme == "http" and not allow_http_mock(host))):
        raise bad_url()
    if parsed.scheme == "https":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        # Match legacy numeric forms without relying on platform-specific inet_aton behavior.
        if (host in LOOPBACK or (ip is not None and not public_ip(ip))
                or (ip is None and NUMERIC_HOST.fullmatch(host))):
            raise bad_url()
    return parsed


def public_ip(ip):
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback
                                 or ip.is_link_local or ip.is_unspecified
                                 or getattr(ip, "ipv4_mapped", None)
                                 or getattr(ip, "sixtofour", None)
                                 or getattr(ip, "teredo", None)
                                 or any(ip in prefix for prefix in NAT64))


def resolve_target(parsed):
    if parsed.scheme == "http":
        if not allow_http_mock(parsed.hostname):
            raise bad_url()
        # A hosts-file override cannot move a mock request off this machine.
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", parsed.port or 80))]
    rows = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    if not rows or any(not public_ip(ipaddress.ip_address(row[4][0])) for row in rows):
        raise bad_url()
    return rows


def _windows_protect(data, *, decrypt=False):
    """DPAPI current-user encryption. The other platforms use a 0600 file."""
    if os.name != "nt":
        return data
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("pointer", ctypes.c_void_p)]

    source = ctypes.create_string_buffer(data)
    incoming = Blob(len(data), ctypes.addressof(source))
    result = Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError("DPAPI")
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(result.pointer, result.size)
    finally:
        free(result.pointer)


class CloudSecrets:
    def __init__(self, directory):
        self.path = Path(directory) / "cloud-secrets.json"
        self.lock = threading.RLock()

    @staticmethod
    def storage_error():
        return CloudError("CLOUD_STORAGE", "无法访问本机云服务凭据存储。", 500)

    def _read(self):
        try:
            try:
                content = self.path.read_bytes()
            except FileNotFoundError:
                return {}
            if len(content) > 16384:
                raise ValueError()
            document = json.loads(content)
            rows = document["providers"]
            if not isinstance(rows, dict):
                raise ValueError()
            return rows
        except (OSError, ValueError, KeyError, TypeError):
            raise self.storage_error() from None

    def _write(self, rows):
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".cloud-secrets-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps({"providers": rows}).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        except (OSError, ValueError, TypeError):
            raise self.storage_error() from None
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)

    def _credentials(self, provider, rows):
        env, default = provider_config(provider)
        row = rows.get(provider, {})
        fallback = os.environ.get(env, "").strip()
        fallback = fallback if KEY.fullmatch(fallback) else ""
        try:
            saved = row.get("key")
            base = row.get("baseUrl")
            if saved:
                api_key = _windows_protect(base64.b64decode(saved, validate=True), decrypt=True).decode("ascii")
                if not KEY.fullmatch(api_key):
                    raise ValueError()
                return api_key, base or default, "saved", bool(base)
            return fallback, base or default, "env" if fallback else "none", bool(base)
        except (OSError, ValueError, TypeError, AttributeError):
            # A damaged row must never redirect the environment key to its saved endpoint.
            return fallback, default, "env" if fallback else "none", False

    def credentials(self, provider):
        with self.lock:
            rows = self._read()
            key, base, _, _ = self._credentials(provider, rows)
            parsed = parse_base(base)
            if redact(base, self.keys(rows)) != base:
                raise bad_url()
        if not key:
            raise CloudError("CLOUD_KEY_MISSING", "请先配置该云服务商的 API Key。")
        return key, parsed

    def keys(self, rows=None):
        with self.lock:
            rows = self._read() if rows is None else rows
            return environment_keys() | {key for provider in PROVIDERS if (key := self._credentials(provider, rows)[0])}

    def _public(self, provider, rows):
        key, base, source, custom = self._credentials(provider, rows)
        try:
            parse_base(base)
            safe_url = base if redact(base, self.keys(rows)) == base else ""
        except CloudError:
            safe_url = ""
        return {"configured": bool(key), "source": source, "masked": "••••••••" if key else "",
                "baseUrl": safe_url, "customBaseUrl": custom}

    def public(self):
        with self.lock:
            rows = self._read()
            return {provider: self._public(provider, rows) for provider in PROVIDERS}

    def update(self, provider, *, key=None, base=None, clear=False):
        provider_config(provider)
        if key is not None and (not isinstance(key, str) or not KEY.fullmatch(key)):
            raise CloudError("CLOUD_KEY", "API Key 格式无效。")
        with self.lock:
            rows = self._read()
            if clear:
                rows.pop(provider, None)
            else:
                row = rows.get(provider)
                if not isinstance(row, dict):
                    row = rows[provider] = {}
                if base is not None:
                    if base != "":
                        base = parse_base(base).geturl().rstrip("/")
                        if redact(base, self.keys(rows) | ({key} if key else set())) != base:
                            raise bad_url()
                    row["baseUrl"] = base
                if key is not None:
                    try:
                        row["key"] = base64.b64encode(_windows_protect(key.encode("ascii"))).decode("ascii")
                    except OSError:
                        raise self.storage_error() from None
            self._write(rows)
            return self._public(provider, rows)


def redact(value, keys):
    for key in sorted(keys, key=len, reverse=True):
        value = value.replace(key, "[已隐藏]")
    return SECRET_PATTERN.sub("[已隐藏]", value)


def endpoint(base, suffix):
    prefix = base.path.rstrip("/")
    version, leaf = suffix.split("/", 2)[1:]
    return prefix + ("/" + leaf if prefix.endswith("/" + version) else suffix)


class CloudCancellation:
    """A job signal with one interruptible provider connection."""

    def __init__(self):
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.interrupt = None

    def is_set(self):
        return self.event.is_set()

    def set(self):
        with self.lock:
            if self.is_set():
                return
            self.event.set()
            interrupt = self.interrupt
        if interrupt:
            interrupt()

    def bind(self, interrupt):
        with self.lock:
            self.interrupt = interrupt
            cancelled = self.is_set()
        if interrupt and cancelled:
            interrupt()


def request_json(base, suffix, provider, key, *, data=None, content_type="application/json",
                 timeout=30, limit=MAX_RESPONSE, cancel=None):
    """Open one direct socket to a vetted address. TLS still verifies the original hostname."""
    connection = http.client.HTTPConnection(base.hostname, base.port, timeout=timeout)
    transport = None
    transport_lock = threading.Lock()
    expired = threading.Event()
    deadline = time.monotonic() + timeout

    def interrupt_socket():
        with transport_lock:
            if transport is not None:
                try:
                    transport.shutdown(socket.SHUT_RDWR)
                except OSError:
                    transport.close()

    def expire():
        expired.set()
        interrupt_socket()

    def check():
        if cancel is not None and cancel.is_set():
            raise CloudError("CLOUD_CANCELLED", "已取消云端任务。", 409)
        if expired.is_set() or time.monotonic() >= deadline:
            raise CloudError("CLOUD_TIMEOUT", "云服务请求超时，请稍后重试。", 504)

    watchdog = threading.Timer(timeout, expire)
    watchdog.daemon = True
    watchdog.start()
    try:
        if cancel is not None:
            cancel.bind(interrupt_socket)
        check()
        last_error = None
        for family, socktype, proto, _, address in resolve_target(base):
            with transport_lock:
                check()
                transport = socket.socket(family, socktype, proto)
                transport.settimeout(max(0.001, deadline - time.monotonic()))
            try:
                transport.connect(address)
                break
            except OSError as error:
                last_error = error
                transport.close()
        else:
            raise last_error
        check()
        if base.scheme == "https":
            context = ssl.create_default_context()
            with transport_lock:
                check()
                transport = context.wrap_socket(transport, server_hostname=base.hostname, do_handshake_on_connect=False)
            transport.do_handshake()
            check()
        connection.sock = transport
        headers = {"Accept": "application/json", "Connection": "close"}
        headers.update({"Authorization": f"Bearer {key}"} if provider == "openai" else {"x-goog-api-key": key})
        if data is not None:
            headers["Content-Type"] = content_type
            if not isinstance(data, bytes):
                data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        # Explicit Host is required because TLS wraps a numeric address.
        headers["Host"] = base.netloc
        check()
        connection.request("POST" if data is not None else "GET", endpoint(base, suffix), data, headers)
        with connection.getresponse() as response:
            check()
            status = response.status
            if status in {401, 403}:
                raise CloudError("CLOUD_AUTH", "云服务鉴权失败，请检查 API Key 和权限。", 502)
            if status == 429:
                raise CloudError("CLOUD_RATE_LIMIT", "云服务限流或额度不足，请稍后再试。", 429)
            if not 200 <= status < 300:
                raise CloudError("CLOUD_UPSTREAM", "云服务拒绝了请求，请检查模型和配置。", 502)
            raw = response.read(limit + 1)
            check()
            if len(raw) > limit:
                raise ValueError()
            return json.loads(raw)
    except CloudError:
        raise
    except TimeoutError:
        check()
        raise CloudError("CLOUD_TIMEOUT", "云服务请求超时，请稍后重试。", 504) from None
    except (OSError, http.client.HTTPException, UnicodeError, ValueError, RecursionError):
        check()
        raise CloudError("CLOUD_RESPONSE", "无法读取云服务响应，请检查连接和配置。", 502) from None
    finally:
        watchdog.cancel()
        if cancel is not None:
            cancel.bind(None)
        with transport_lock:
            connection.close()
            if transport is not None:
                transport.close()
                transport = None
