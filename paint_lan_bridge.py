"""On-demand LAN sketch companion. It never binds the main workbench port."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import math
import os
import queue
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import zlib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from paint_mask_handoff import MaskHandoff

VIRTUAL_HINTS = (
    "wsl", "hyper-v", "hyperv", "docker", "vmware", "vbox", "virtualbox", "bluetooth", "loopback",
    "tun", "tap", "wintun", "wireguard", "tailscale", "zerotier", "clash", "mihomo", "sing-box",
    "tap-windows", "vethernet", "virtual",
)
IDLE_TIMEOUT = 2 * 60 * 60
COOKIE = "refmuse_lan"
MAX_FAILURES = 5
MAX_BODY = 12 * 1024 * 1024
LAYER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
WRITE_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
SINCE_VALUE = re.compile(r"-?\d+")
MAX_DOCUMENT_WRITES = 64
BACKGROUNDS = {"transparent", "white", "warm", "dark"}
TEXTURES = {"none", "sketch", "watercolor"}
GUIDES = {"none", "thirds", "grid", "story-2x2", "story-3x2"}
OUTPUT_MODES = {"transparent", "composite", "mask"}
BLEND_MODES = {"normal", "multiply", "screen", "add", "overlay", "soft-light", "darken", "lighten", "difference", "hard-light"}
GROUP_BLEND_MODES = BLEND_MODES | {"passthrough"}
PAPER_KEYS = {"width", "height", "background", "texture", "textureOpacity", "textureInOutput", "guideGrid"}
OVERLAY_KEYS = {"visible", "opacity", "position"}
LAYER_KEYS = {"id", "name", "visible", "opacity", "blendMode", "alphaLock", "clippingMask", "pngBase64"}
FILL_SETTINGS_KEYS = {"referenceMode", "referenceLayerId", "closeGap"}
FILL_REFERENCE_MODES = {"visible", "active", "layer"}
DOCUMENT_KEYS = {"title", "paper", "outputMode", "baseOverlay", "maskOverlayColor", "swatches", "activeLayerId", "layers", "fillSettings", "layerGroups", "localMask"}
WRITE_KEYS = {"sessionId", "baseVersion", "writeId", "document"}
SAVED_KEYS = {"sessionId", "version"}
FORBIDDEN_KEYS = {
    "assetPath", "assetPaths", "assets", "url", "urls", "uri", "nodeId", "path", "paths", "file", "filename",
    "basePng", "basePngBase64", "baseImage", "baseImagePath", "src", "href",
}
_HTML_REF = re.compile(r"""(?:src|href)\s*=\s*['"]([^'"]+)['"]""")
_MODULE_SPEC = re.compile(r"""(?:\bfrom\s*|\bimport\s*(?:\(\s*)?)['"]([^'"]+)['"]""")
_CSS_URL = re.compile(r"""url\(\s*['"]?([^'")\s]+)['"]?\s*\)""")
EMBEDDED_COMPANION = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Refmuse 平板画板</title></head><body><main id="companion">Refmuse LAN Sketch Companion</main></body></html>"""


class BridgeError(Exception):
    def __init__(self, message, status=400, code="BAD_LAN", extra=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.extra = dict(extra or {})


def _error_body(exc):
    body = {"code": exc.code, "message": exc.message}
    if exc.extra:
        body.update(exc.extra)
    return body


def filter_addresses(items):
    usable = []
    for item in items or []:
        name = str(item.get("name", ""))
        address = str(item.get("address", ""))
        if any(hint in name.lower() for hint in VIRTUAL_HINTS):
            continue
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if ip.version != 4 or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            continue
        if str(ip).startswith("169.254.") or str(ip).startswith("127."):
            continue
        usable.append({"name": name, "address": str(ip), "description": str(item.get("description", ""))})
    return sorted(usable, key=address_rank)


def address_rank(item):
    label = f"{item.get('name', '')} {item.get('description', '')}".lower()
    ip = ipaddress.ip_address(item["address"])
    wifi = any(token in label for token in ("wi-fi", "wifi", "wlan", "wireless", "无线"))
    ethernet = any(token in label for token in ("ethernet", "以太网"))
    if ip in ipaddress.ip_network("192.168.0.0/16") and (wifi or ethernet):
        return (0, item["address"])
    if ip in ipaddress.ip_network("192.168.0.0/16"):
        return (1, item["address"])
    if ip in ipaddress.ip_network("172.16.0.0/12") and (wifi or ethernet):
        return (2, item["address"])
    if ip in ipaddress.ip_network("10.0.0.0/8") and (wifi or ethernet):
        return (3, item["address"])
    if ip in ipaddress.ip_network("172.16.0.0/12"):
        return (4, item["address"])
    if ip in ipaddress.ip_network("10.0.0.0/8"):
        return (5, item["address"])
    return (6, item["address"])


def parse_ipconfig(text):
    items = []
    current = None
    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if line[:1] not in {" ", "\t"} and ":" in line:
            current = {"name": line.split(":", 1)[0].strip(), "description": ""}
            continue
        if current is None or ":" not in line:
            continue
        key, value = line.split(":", 1)
        value = value.strip()
        if "Description" in key or "描述" in key:
            current["description"] = value
        if "IPv4" in key or key.strip() in {"IP Address", "IP 地址", "IPv4 地址"} or "IPv4 地址" in key:
            address = value.split("(")[0].strip()
            label = f"{current['name']} {current['description']}".strip()
            items.append({"name": label, "description": current["description"], "address": address})
    return items


def decode_ipconfig(data):
    if isinstance(data, str):
        return data
    for encoding in ("utf-8", "cp936"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def windows_adapters():
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        iphlpapi = ctypes.WinDLL("iphlpapi")
        size = wintypes.ULONG(16 * 1024)
        buffer = ctypes.create_string_buffer(size.value)
        flags = 0x0002 | 0x0004 | 0x0008
        for _ in range(3):
            ret = iphlpapi.GetAdaptersAddresses(2, flags, None, ctypes.cast(buffer, ctypes.c_void_p), ctypes.byref(size))
            if ret == 0:
                break
            if ret != 111:
                return []
            buffer = ctypes.create_string_buffer(size.value)
        else:
            return []
        pointer = ctypes.sizeof(ctypes.c_void_p)
        if pointer == 8:
            next_off, uni_off, desc_off, name_off = 8, 24, 64, 72
        else:
            next_off, uni_off, desc_off, name_off = 8, 16, 36, 40
        items = []
        current = ctypes.addressof(buffer)
        for _ in range(64):
            if not current:
                break
            nxt = int.from_bytes(ctypes.string_at(current + next_off, pointer), "little")
            uni = int.from_bytes(ctypes.string_at(current + uni_off, pointer), "little")
            desc_ptr = int.from_bytes(ctypes.string_at(current + desc_off, pointer), "little")
            name_ptr = int.from_bytes(ctypes.string_at(current + name_off, pointer), "little")
            description = ctypes.wstring_at(desc_ptr) if desc_ptr else ""
            friendly = ctypes.wstring_at(name_ptr) if name_ptr else ""
            node = uni
            for _hop in range(32):
                if not node:
                    break
                if pointer == 8:
                    node_next = int.from_bytes(ctypes.string_at(node + 8, 8), "little")
                    sockaddr = int.from_bytes(ctypes.string_at(node + 16, 8), "little")
                else:
                    node_next = int.from_bytes(ctypes.string_at(node + 8, 4), "little")
                    sockaddr = int.from_bytes(ctypes.string_at(node + 12, 4), "little")
                if sockaddr and int.from_bytes(ctypes.string_at(sockaddr, 2), "little") == 2:
                    ip = ".".join(str(byte) for byte in ctypes.string_at(sockaddr + 4, 4))
                    items.append({"name": f"{friendly} {description}".strip(), "description": description, "address": ip})
                node = node_next
            current = nxt
        return items
    except Exception:
        return []


def local_interfaces():
    if os.name == "nt":
        found = windows_adapters()
        if not found:
            try:
                completed = subprocess.run(["ipconfig", "/all"], capture_output=True, timeout=4)
                found = parse_ipconfig(decode_ipconfig(completed.stdout or b""))
            except Exception:
                found = []
        if found:
            return found
    found = []
    route = Path("/proc/net/route")
    names = []
    if route.is_file():
        for line in route.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
            parts = line.split()
            if parts and parts[0] not in names:
                names.append(parts[0])
    try:
        import fcntl
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for name in names:
                try:
                    packed = struct.pack("256s", name.encode("utf-8")[:15])
                    result = fcntl.ioctl(sock.fileno(), 0x8915, packed)
                    found.append({"name": name, "address": socket.inet_ntoa(result[20:24])})
                except OSError:
                    continue
        finally:
            sock.close()
    except Exception:
        found = []
    if found:
        return found
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        infos = []
    return [{"name": socket.gethostname(), "address": item[4][0]} for item in infos]


def _finite(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _normalize_bucket_fill(raw):
    """Explicit bucket options. Omitted fields use the shared fill defaults."""
    if raw is None:
        return {"sampleAll": True, "tolerance": 12, "expand": 0}
    if not isinstance(raw, dict) or any(key not in {"sampleAll", "tolerance", "expand"} for key in raw):
        return None
    sample_all = raw.get("sampleAll", True)
    tolerance = raw.get("tolerance", 12)
    expand = raw.get("expand", 0)
    if not isinstance(sample_all, bool) or isinstance(tolerance, bool) or isinstance(expand, bool):
        return None
    if not isinstance(tolerance, (int, float)) or not isinstance(expand, (int, float)):
        return None
    if not math.isfinite(float(tolerance)) or not math.isfinite(float(expand)):
        return None
    if int(tolerance) != tolerance or int(expand) != expand:
        return None
    tolerance = int(tolerance)
    expand = int(expand)
    if not 0 <= tolerance <= 100 or not 0 <= expand <= 3:
        return None
    return {"sampleAll": sample_all, "tolerance": tolerance, "expand": expand}


def _png_bytes(value):
    if value in (None, ""):
        return b""
    if not isinstance(value, str):
        raise BridgeError("图层图案不是有效的 PNG。")
    try:
        data = base64.b64decode(value, validate=True)
    except Exception as exc:
        raise BridgeError("图层图案不是有效的 PNG。") from exc
    if len(data) > 8 * 1024 * 1024 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise BridgeError("图层图案不是有效的 PNG。")
    return data


def _png_ihdr(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    length = int.from_bytes(data[8:12], "big")
    chunk_type = data[12:16]
    if chunk_type != b"IHDR" or length != 13:
        return None
    payload = data[16:29]
    expected = int.from_bytes(data[29:33], "big")
    if zlib.crc32(chunk_type + payload) & 0xFFFFFFFF != expected:
        return None
    width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", payload)
    if not 1 <= width <= 4096 or not 1 <= height <= 4096:
        return None
    if depth != 8 or color not in {0, 2, 3, 4, 6} or compression != 0 or filtering != 0 or interlace not in {0, 1}:
        return None
    return width, height


def _stored_opacity(value, default):
    """Keep a real zero. Only a missing value uses the default."""
    if isinstance(value, bool) or value is None or value == "":
        return default
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return default
        value = int(value)
    if not isinstance(value, int):
        return default
    return max(0, min(100, value))


def _opacity_value(value, default, strict):
    if isinstance(value, bool) or value is None or value == "":
        if strict and value is not None:
            raise BridgeError("不透明度无效。")
        return default
    number = value
    if isinstance(number, float):
        if not math.isfinite(number) or not number.is_integer():
            raise BridgeError("不透明度无效。")
        number = int(number)
    if not isinstance(number, int) or not 0 <= number <= 100:
        if strict:
            raise BridgeError("不透明度无效。")
        return default
    return number


def _has_locator(value):
    if not isinstance(value, str):
        return True
    lowered = value.lower()
    return (
        "\x00" in value or "\\" in value or "/" in value or ".." in value
        or "://" in lowered or lowered.startswith("assets") or lowered.startswith("file:")
    )


def _label(value, limit, fallback, strict):
    if not isinstance(value, str) or not value.strip():
        if strict and value not in (None, ""):
            raise BridgeError("画稿字段无效。")
        return fallback
    return value.strip()[:limit]


def _color_text(value, fallback, strict):
    if not isinstance(value, str) or not value.strip() or len(value) > 80 or _has_locator(value):
        if strict and value not in (None, ""):
            raise BridgeError("画稿颜色无效。")
        return fallback
    return value.strip()


def _swatches(value, strict):
    if value is None:
        return []
    if not isinstance(value, list):
        raise BridgeError("色板无效。")
    if len(value) > 24:
        if strict:
            raise BridgeError("色板过大。")
        value = value[:24]
    colors = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 40 or _has_locator(item):
            if strict:
                raise BridgeError("色板无效。")
            continue
        colors.append(item.strip())
    return colors


def _require_known(raw, allowed):
    if not isinstance(raw, dict) or set(raw) - allowed or any(key in FORBIDDEN_KEYS for key in raw):
        raise BridgeError("画稿包含不允许的字段。")


def _reject_forbidden(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_KEYS:
                raise BridgeError("画稿不能更改路径、素材或节点。")
            _reject_forbidden(item)
    elif isinstance(value, list):
        for item in value:
            _reject_forbidden(item)


def _paper_from(raw, strict):
    if not isinstance(raw, dict):
        raise BridgeError("画纸无效。")
    if strict:
        _require_known(raw, PAPER_KEYS)
    width, height = raw.get("width"), raw.get("height")
    if strict:
        if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int):
            raise BridgeError("画纸尺寸无效。")
    else:
        try:
            if isinstance(width, bool) or isinstance(height, bool):
                raise ValueError
            width, height = int(width), int(height)
        except (TypeError, ValueError) as exc:
            raise BridgeError("画纸尺寸无效。") from exc
    if not 64 <= width <= 4096 or not 64 <= height <= 4096:
        raise BridgeError("画纸尺寸无效。")
    background = raw.get("background", "transparent")
    texture = raw.get("texture", "none")
    guide = raw.get("guideGrid", "none")
    if background not in BACKGROUNDS or texture not in TEXTURES or guide not in GUIDES:
        if strict:
            raise BridgeError("画纸无效。")
        background = background if background in BACKGROUNDS else "transparent"
        texture = texture if texture in TEXTURES else "none"
        guide = guide if guide in GUIDES else "none"
    texture_in = raw.get("textureInOutput", False)
    if not isinstance(texture_in, bool):
        if strict:
            raise BridgeError("画纸无效。")
        texture_in = texture_in is True
    return {
        "width": width,
        "height": height,
        "background": background,
        "texture": texture,
        "textureOpacity": _opacity_value(raw.get("textureOpacity", 20), 20, strict),
        "textureInOutput": texture_in,
        "guideGrid": guide,
    }


def _overlay_from(raw, strict, default_opacity):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise BridgeError("底图叠加无效。")
    if strict:
        _require_known(raw, OVERLAY_KEYS)
    visible = raw.get("visible", True)
    if not isinstance(visible, bool):
        if strict:
            raise BridgeError("底图叠加无效。")
        visible = visible is not False
    position = raw.get("position", "below")
    if position not in {"above", "below"}:
        if strict:
            raise BridgeError("底图叠加无效。")
        position = "below"
    return {
        "visible": visible,
        "opacity": _opacity_value(raw.get("opacity", default_opacity), default_opacity, strict),
        "position": position,
    }


def _default_fill_settings():
    return {"referenceMode": "visible", "referenceLayerId": "", "closeGap": 0}


def _fill_settings(raw, layer_ids, strict):
    """Missing stored settings use defaults. Explicit wire settings must be an object."""
    if raw is None and not strict:
        return None
    if not isinstance(raw, dict):
        if strict:
            raise BridgeError("填色设置无效。")
        return _default_fill_settings()
    if strict:
        _require_known(raw, FILL_SETTINGS_KEYS)
    mode = raw.get("referenceMode", "visible")
    layer_id = raw.get("referenceLayerId", "")
    gap = raw.get("closeGap", 0)
    if not isinstance(mode, str) or mode not in FILL_REFERENCE_MODES:
        if strict:
            raise BridgeError("填色参考无效。")
        mode = "visible"
    if not isinstance(layer_id, str) or (layer_id and LAYER_ID.fullmatch(layer_id) is None):
        if strict:
            raise BridgeError("填色参考无效。")
        layer_id = ""
    if isinstance(gap, bool) or not isinstance(gap, int):
        if strict:
            raise BridgeError("填色缝隙无效。")
        try:
            gap = int(gap)
        except (TypeError, ValueError):
            gap = 0
    if not 0 <= gap <= 8:
        if strict:
            raise BridgeError("填色缝隙无效。")
        gap = max(0, min(8, gap))
    if mode != "layer" or layer_id not in layer_ids:
        if mode == "layer":
            mode = "visible"
        layer_id = ""
    return {"referenceMode": mode, "referenceLayerId": layer_id, "closeGap": gap}


def _layer_groups(raw, layers, strict, previous=None):
    if not isinstance(raw, list) or len(raw) > 12:
        if strict:
            raise BridgeError("图层分组无效。")
        return []
    positions = {layer["id"]: index for index, layer in enumerate(layers)}
    previous_by_id = {group["id"]: group for group in previous or []}
    used_ids = set(positions)
    groups = {}
    bounds = {}
    for item in raw:
        if not isinstance(item, dict):
            if strict:
                raise BridgeError("图层分组无效。")
            continue
        if strict:
            _require_known(item, {"id", "name", "layerIds", "parentId", "visible", "locked", "opacity", "blendMode"})
        group_id = item.get("id")
        parent_id = item.get("parentId")
        members = item.get("layerIds")
        if (not isinstance(group_id, str) or LAYER_ID.fullmatch(group_id) is None or
                group_id in used_ids or not isinstance(members, list) or not 1 <= len(members) <= 12 or
                any(not isinstance(member, str) for member in members) or
                (parent_id is not None and (not isinstance(parent_id, str) or not LAYER_ID.fullmatch(parent_id)))):
            if strict:
                raise BridgeError("图层分组无效。")
            continue
        layer_ids = sorted(set(members).intersection(positions), key=positions.__getitem__)
        if strict and len(layer_ids) != len(members):
            raise BridgeError("分组引用了重复或不存在的图层。")
        if not layer_ids or positions[layer_ids[-1]] - positions[layer_ids[0]] + 1 != len(layer_ids):
            if strict:
                raise BridgeError("分组内的图层须连续。")
            continue
        used_ids.add(group_id)
        old = previous_by_id.get(group_id, {})
        visible = item.get("visible", old.get("visible", True))
        locked = item.get("locked", old.get("locked", False))
        if strict and (not isinstance(visible, bool) or not isinstance(locked, bool)):
            raise BridgeError("分组的可见性或锁定状态无效。")
        opacity = item.get("opacity", old.get("opacity", 100))
        mode = item.get("blendMode", old.get("blendMode", "passthrough"))
        if isinstance(opacity, bool) or not isinstance(opacity, int) or not 0 <= opacity <= 100:
            if strict:
                raise BridgeError("图层组不透明度无效。")
            opacity = 100
        if not isinstance(mode, str) or mode not in GROUP_BLEND_MODES:
            if strict:
                raise BridgeError("图层组混合模式无效。")
            mode = "passthrough"
        group = {"id": group_id, "name": _label(item.get("name"), 40, "分组", strict), "layerIds": layer_ids}
        if opacity != 100:
            group["opacity"] = opacity
        if mode != "passthrough":
            group["blendMode"] = mode
        if parent_id is not None:
            group["parentId"] = parent_id
        if visible is False:
            group["visible"] = False
        if locked is True:
            group["locked"] = True
        groups[group_id] = group
        bounds[group_id] = (positions[layer_ids[0]], positions[layer_ids[-1]])

    def ancestors(group_id):
        seen = {group_id}
        current = group_id
        while (parent := groups[current].get("parentId")) is not None:
            if parent not in groups or parent in seen:
                return None
            left, right = bounds[current]
            start, end = bounds[parent]
            if start > left or end < right:
                return None
            seen.add(parent)
            current = parent
        return seen - {group_id}

    relationships = {}
    for group_id in groups:
        parents = ancestors(group_id)
        if parents is None:
            if strict:
                raise BridgeError("图层组的父子关系无效。")
            continue
        relationships[group_id] = parents

    accepted = {}
    for group_id in sorted(relationships, key=lambda key: (bounds[key][0], len(relationships[key]))):
        group = groups[group_id]
        if group.get("parentId") is not None and group["parentId"] not in accepted:
            continue
        if any(bounds[prior][1] >= bounds[group_id][0] and prior not in relationships[group_id] for prior in accepted):
            if strict:
                raise BridgeError("不同分支的图层组不能重叠。")
            continue
        accepted[group_id] = group
    return list(accepted.values())


def _local_mask(value, ids, strict=False):
    if value is None:
        return None
    if (isinstance(value, dict) and set(value) == {"layerId", "inverted", "feather"}
            and isinstance(value["layerId"], str) and value["layerId"] in ids
            and type(value["inverted"]) is bool
            and type(value["feather"]) is int and 0 <= value["feather"] <= 20):
        return dict(value)
    if strict:
        raise BridgeError("局部遮罩的图层或羽化无效。")
    return None


def _public_document(doc):
    return {
        "title": doc["title"],
        "paper": dict(doc["paper"]),
        "outputMode": doc["outputMode"],
        "baseOverlay": dict(doc["baseOverlay"]),
        "maskOverlayColor": doc["maskOverlayColor"],
        "swatches": list(doc["swatches"]),
        "activeLayerId": doc["activeLayerId"],
        "fillSettings": dict(doc.get("fillSettings") or _default_fill_settings()),
        "layerGroups": _layer_groups(doc.get("layerGroups"), doc["layers"], False),
        **({"localMask": doc["localMask"]} if "localMask" in doc else {}),
        "layers": [{
            "id": layer["id"],
            "name": layer["name"],
            "visible": layer["visible"],
            "opacity": layer["opacity"],
            "blendMode": layer["blendMode"],
            "alphaLock": layer["alphaLock"],
            "clippingMask": layer["clippingMask"],
            "pngBase64": base64.b64encode(layer["png"]).decode("ascii") if layer.get("png") else "",
        } for layer in doc["layers"]],
    }


def _document_digest(document):
    raw = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _since_value(handler, fallback_path):
    found = None
    for candidate in (getattr(handler, "path", None), fallback_path):
        if not candidate:
            continue
        parsed = urllib.parse.urlparse(candidate)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if "since" in query:
            found = query["since"][0]
            break
    if found is None:
        return -1
    if not isinstance(found, str) or not SINCE_VALUE.fullmatch(found):
        raise BridgeError("同步游标无效。")
    return int(found)


class LanBridge:
    def __init__(self, static_root=None, interfaces=None):
        self.static_root = Path(static_root) if static_root else None
        self.interface_source = interfaces
        self.lock = threading.RLock()
        self.httpd = None
        self.thread = None
        self.port = None
        self.code = None
        self.token = None
        self.failures = 0
        self.session = None
        self.strokes = []
        self.commands = []
        self.events = []
        self.revision = 0
        self.subscribers = []
        self.doc = None
        self.doc_version = 0
        self.doc_saved = -1
        self.doc_session_id = None
        self.mask_handoff = MaskHandoff()
        self.doc_writes = {}
        self._allow_cache = None
        self.idle_timeout = IDLE_TIMEOUT
        self._now = time.monotonic
        self.last_activity = self._now()

    def touch(self):
        self.last_activity = self._now()

    def expired(self):
        return self.running and (self._now() - self.last_activity) > self.idle_timeout

    def expire_if_idle(self):
        if self.expired():
            self.stop()
            return True
        return False

    def publish(self, event):
        if not isinstance(event, dict):
            raise BridgeError("同步事件无效。")
        if self.expire_if_idle() or not self.running:
            raise BridgeError("局域网画板尚未开启。", 409, "LAN_STOPPED")
        with self.lock:
            self.touch()
            self.revision += 1
            payload = {
                "type": str(event.get("type") or "update")[:40],
                "clientId": str(event.get("clientId") or "")[:40],
                "layerId": str(event.get("layerId") or "")[:64],
                "revision": self.revision,
            }
            for key in ("tool", "brushId", "color", "opacity", "visible"):
                if key in event:
                    payload[key] = event[key]
            if isinstance(event.get("points"), list):
                payload["points"] = event["points"][:5000]
            if isinstance(event.get("params"), dict):
                payload["params"] = event["params"]
            if payload.get("tool") == "bucket":
                fill = _normalize_bucket_fill(event.get("fill"))
                points = payload.get("points") or []
                if fill is None or len(points) != 1 or not isinstance(points[0], dict):
                    raise BridgeError("油漆桶参数无效。")
                payload["fill"] = fill
                payload["points"] = [points[0]]
            self.events.append(payload)
            self.events = self.events[-200:]
            subscribers = list(self.subscribers)
        for subscriber in subscribers:
            subscriber.append(payload)
        return payload

    def addresses(self):
        source = self.interface_source() if self.interface_source else local_interfaces()
        return filter_addresses(source)

    @property
    def running(self):
        return self.httpd is not None

    def status(self):
        self.expire_if_idle()
        with self.lock:
            return {
                "running": self.running,
                "port": self.port,
                "code": self.code if self.running else None,
                "hosts": self.addresses(),
                "nodeId": (self.session or {}).get("nodeId"),
                "paired": bool(self.token),
                "sessionId": self.doc_session_id if self.running else None,
            }

    def start(self, session, host="0.0.0.0", port=0):
        self._validate_session(session)
        with self.lock:
            self.session = session
            self.code = f"{secrets.randbelow(1000000):06d}"
            self.token = None
            self.failures = 0
            self.strokes = []
            self.commands = []
            self.events = []
            self.revision = 0
            self.touch()
            self._reset_document_locked(session)
            if self.httpd is None:
                handler = lambda *args, **kwargs: CompanionHandler(self, *args, **kwargs)
                self.httpd = ThreadingHTTPServer((host, int(port)), handler)
                self.httpd.bridge = self
                self.port = self.httpd.server_address[1]
                self.thread = threading.Thread(target=self.httpd.serve_forever, name="paint-lan", daemon=True)
                self.thread.start()
        return self.status()

    def update_session(self, session):
        self._validate_session(session)
        with self.lock:
            if not self.running:
                raise BridgeError("局域网画板尚未开启。", 409, "LAN_STOPPED")
            self.session = session
        return self.status()

    def _reset_document_locked(self, session):
        layers = []
        for index, layer in enumerate(session.get("layers") or [], 1):
            layers.append({
                "id": layer["id"],
                "name": _label(layer.get("name"), 40, f"图层 {index}", False),
                "visible": layer.get("visible") is not False,
                "opacity": _stored_opacity(layer.get("opacity"), 100),
                "blendMode": layer.get("blendMode") if layer.get("blendMode") in BLEND_MODES else "normal",
                "alphaLock": layer.get("alphaLock") is True,
                "clippingMask": layer.get("clippingMask") is True,
                "png": bytes(layer.get("png") or b""),
            })
        active = session.get("activeLayerId")
        if not any(layer["id"] == active for layer in layers):
            active = layers[-1]["id"]
        layer_ids = {layer["id"] for layer in layers}
        fill_settings = _fill_settings(session.get("fillSettings"), layer_ids, False) or _default_fill_settings()
        self.doc_session_id = secrets.token_hex(16)
        self.mask_handoff.reset(self.doc_session_id)
        self.doc_version = 0
        self.doc_saved = -1
        self.doc_writes = {}
        self.doc = {
            "title": _label(session.get("title"), 80, "绘画节点", False),
            "paper": _paper_from(session.get("paper") or {}, False),
            "outputMode": session.get("outputMode") if session.get("outputMode") in OUTPUT_MODES else "transparent",
            **({"localMask": _local_mask(session["localMask"], {layer["id"] for layer in layers})} if "localMask" in session else {}),
            "baseOverlay": _overlay_from(session.get("baseOverlay"), False, _stored_opacity((session.get("baseOverlay") or {}).get("opacity"), 100)),
            "maskOverlayColor": _color_text(session.get("maskOverlayColor"), "rgba(255, 48, 56, 0.5)", False),
            "swatches": _swatches(session.get("swatches"), False),
            "activeLayerId": active,
            "fillSettings": fill_settings,
            "layerGroups": _layer_groups(session.get("layerGroups"), layers, False),
            "layers": layers,
        }

    def _document_state(self, document, version=None):
        current = self.doc_version if version is None else version
        visible = _public_document(self.doc) if document is not None and current == self.doc_version else document
        return {
            "version": current,
            "savedVersion": self.doc_saved,
            "sessionId": self.doc_session_id,
            "document": visible,
        }

    def document_view(self, since):
        if self.expire_if_idle():
            raise BridgeError("局域网画板尚未开启。", 409, "LAN_STOPPED")
        with self.lock:
            if not self.running or self.doc is None or not self.doc_session_id:
                raise BridgeError("局域网画板尚未开启。", 409, "LAN_STOPPED")
            self.touch()
            document = None if since >= self.doc_version else _public_document(self.doc)
            return self._document_state(document)

    def mask_exchange(self, payload, *, desktop):
        if not isinstance(payload, dict):
            raise BridgeError("选区导出请求无效。")
        session = payload.get("sessionId")
        action = payload.get("action")
        key = payload.get("id", "")
        with self.lock:
            if not self.running or not session or session != self.doc_session_id or payload.get("nodeId") != self.session["nodeId"]:
                raise BridgeError("选区所属的画板会话已关闭。", 409)
            self.touch()
            box = self.mask_handoff
            if desktop and action == "take":
                pending = box.pending
                return {"job": {"id": pending["id"], **pending["payload"]} if pending else None}
            if not isinstance(key, str) or len(key) > 64:
                raise BridgeError("无效的导出编号。")
            if desktop and action == "finish" and isinstance(payload.get("ok"), bool):
                return box.finish(key, payload["ok"])
            if not desktop and action == "status":
                return box.read(key)
            if desktop or action != "submit":
                raise BridgeError("不支持的选区导出操作。")
            paper = self.doc["paper"]
            size = (paper["width"], paper["height"])
        images = {k: payload.get(k) for k in ("sourcePng", "maskPng")}
        source, mask = (_png_bytes(images[k]) for k in ("sourcePng", "maskPng"))
        if _png_ihdr(source) != size or _png_ihdr(mask) != size:
            raise BridgeError("遮罩或参考图与当前画板尺寸不一致。")
        with self.lock:
            if not self.running or session != self.doc_session_id or self.doc["paper"] != paper:
                raise BridgeError("画板已切换。", 409)
            return box.submit(source, mask, images, BridgeError)

    def _normalize_document(self, raw):
        if not isinstance(raw, dict):
            raise BridgeError("画稿无效。")
        _reject_forbidden(raw)
        _require_known(raw, DOCUMENT_KEYS)
        paper = _paper_from(raw.get("paper"), True)
        output_mode = raw.get("outputMode")
        if output_mode not in OUTPUT_MODES:
            raise BridgeError("输出方式无效。")
        layers_raw = raw.get("layers")
        if not isinstance(layers_raw, list) or not 1 <= len(layers_raw) <= 12:
            raise BridgeError("图层数量无效。")
        previous = {layer["id"]: layer["png"] for layer in self.doc["layers"]} if self.doc else {}
        old_paper = (self.doc or {}).get("paper") or {}
        paper_changed = old_paper.get("width") != paper["width"] or old_paper.get("height") != paper["height"]
        layers = []
        seen = set()
        total = 0
        for index, item in enumerate(layers_raw, 1):
            if not isinstance(item, dict):
                raise BridgeError("图层无效。")
            _reject_forbidden(item)
            _require_known(item, LAYER_KEYS)
            layer_id = item.get("id")
            if not isinstance(layer_id, str) or not LAYER_ID.fullmatch(layer_id) or layer_id in seen:
                raise BridgeError("图层编号无效。")
            seen.add(layer_id)
            encoded = item.get("pngBase64", "")
            data = _png_bytes(encoded)
            prior = None if paper_changed else previous.get(layer_id)
            if prior is None or data != prior:
                if _png_ihdr(data) != (paper["width"], paper["height"]):
                    raise BridgeError("图层图案尺寸与画纸不一致。")
            total += len(data)
            if total > MAX_BODY:
                raise BridgeError("画稿过大。", 413, "TOO_LARGE")
            layers.append({
                "id": layer_id,
                "name": _label(item.get("name"), 40, f"图层 {index}", True),
                "visible": self._strict_bool(item.get("visible", True), "图层可见性无效。"),
                "opacity": _opacity_value(item.get("opacity", 100), 100, True),
                "blendMode": item.get("blendMode") if item.get("blendMode") in BLEND_MODES else None,
                "alphaLock": self._strict_bool(item.get("alphaLock", False), "图层锁定无效。"),
                "clippingMask": self._strict_bool(item.get("clippingMask", False), "剪贴蒙版无效。"),
                "png": data,
            })
            if layers[-1]["blendMode"] is None:
                raise BridgeError("图层混合模式无效。")
        active = raw.get("activeLayerId")
        if not isinstance(active, str) or active not in seen:
            raise BridgeError("当前图层无效。")
        if "fillSettings" in raw:
            fill_settings = _fill_settings(raw.get("fillSettings"), seen, True)
        else:
            previous = (self.doc or {}).get("fillSettings")
            fill_settings = _fill_settings(previous, seen, False) or _default_fill_settings()
        previous_groups = (self.doc or {}).get("layerGroups")
        groups = _layer_groups(raw.get("layerGroups", previous_groups), layers, "layerGroups" in raw, previous_groups)
        return {
            "title": _label(raw.get("title"), 80, "绘画节点", True),
            "paper": paper,
            "outputMode": output_mode,
            "baseOverlay": _overlay_from(raw.get("baseOverlay"), True, 55),
            "maskOverlayColor": _color_text(raw.get("maskOverlayColor"), "rgba(255, 48, 56, 0.5)", True),
            "swatches": _swatches(raw.get("swatches"), True),
            "activeLayerId": active,
            "fillSettings": fill_settings,
            "layerGroups": groups,
            **({"localMask": _local_mask(raw["localMask"], seen, True)} if "localMask" in raw else
               ({"localMask": _local_mask(self.doc["localMask"], seen)} if self.doc and "localMask" in self.doc else {})),
            "layers": layers,
        }

    @staticmethod
    def _strict_bool(value, message):
        if not isinstance(value, bool):
            raise BridgeError(message)
        return value

    def _commit_document_locked(self, doc):
        preserved = self.session or {}
        base_png = preserved.get("basePng", b"")
        node_id = preserved.get("nodeId")
        brushes = preserved.get("brushes")
        self.doc = doc
        session = dict(preserved)
        session["nodeId"] = node_id
        session["basePng"] = base_png
        if brushes is not None:
            session["brushes"] = brushes
        session["paper"] = dict(doc["paper"])
        session["activeLayerId"] = doc["activeLayerId"]
        session["fillSettings"] = dict(doc["fillSettings"])
        session["layerGroups"] = doc["layerGroups"]
        if "localMask" in doc:
            session["localMask"] = doc["localMask"]
        session["baseOverlay"] = dict(doc["baseOverlay"])
        session["title"] = doc["title"]
        session["outputMode"] = doc["outputMode"]
        session["maskOverlayColor"] = doc["maskOverlayColor"]
        session["swatches"] = list(doc["swatches"])
        session["layers"] = [{
            "id": layer["id"], "name": layer["name"], "visible": layer["visible"], "opacity": layer["opacity"],
            "blendMode": layer["blendMode"], "clippingMask": layer["clippingMask"], "alphaLock": layer["alphaLock"],
            "png": layer["png"],
        } for layer in doc["layers"]]
        self.session = session

    def apply_document(self, payload):
        if self.expire_if_idle() or not self.running:
            raise BridgeError("局域网画板尚未开启。", 409, "LAN_STOPPED")
        if not isinstance(payload, dict) or set(payload) - WRITE_KEYS:
            raise BridgeError("画稿包含不允许的字段。")
        _reject_forbidden(payload.get("document"))
        with self.lock:
            if not self.running or self.doc is None or not self.doc_session_id:
                raise BridgeError("局域网画板尚未开启。", 409, "LAN_STOPPED")
            self.touch()
            if not isinstance(payload.get("sessionId"), str) or payload.get("sessionId") != self.doc_session_id:
                raise BridgeError("画稿会话不匹配。", 409, "STALE_SESSION", {"sessionId": self.doc_session_id, "version": self.doc_version})
            write_id = payload.get("writeId")
            if not isinstance(write_id, str) or not WRITE_ID.fullmatch(write_id):
                raise BridgeError("写入编号无效。")
            # A retry carries the same request even if another client has changed
            # the settings that an older client omits.
            raw_document = payload.get("document")
            digest = _document_digest(raw_document)
            prior = self.doc_writes.get(write_id)
            if prior is not None:
                if prior["digest"] != digest:
                    raise BridgeError("写入编号已用于其他画稿。", 409, "WRITE_CONFLICT", {"version": self.doc_version, "sessionId": self.doc_session_id})
                response = self._document_state(_public_document(self.doc) if prior["version"] == self.doc_version else None, prior["version"])
                response["ok"] = True
                return response
            base_version = payload.get("baseVersion")
            if isinstance(base_version, bool) or not isinstance(base_version, int) or base_version != self.doc_version:
                raise BridgeError("画稿版本已变化。", 409, "STALE_VERSION", {"version": self.doc_version, "sessionId": self.doc_session_id})
            self._commit_document_locked(self._normalize_document(raw_document))
            self.doc_version += 1
            self.doc_writes[write_id] = {"digest": digest, "version": self.doc_version}
            while len(self.doc_writes) > MAX_DOCUMENT_WRITES:
                self.doc_writes.pop(next(iter(self.doc_writes)))
            response = self._document_state(_public_document(self.doc))
            response["ok"] = True
            return response

    def mark_document_saved(self, payload):
        if self.expire_if_idle() or not self.running:
            raise BridgeError("局域网画板尚未开启。", 409, "LAN_STOPPED")
        if not isinstance(payload, dict) or set(payload) - SAVED_KEYS:
            raise BridgeError("保存版本包含不允许的字段。")
        with self.lock:
            if not self.running or not self.doc_session_id:
                raise BridgeError("局域网画板尚未开启。", 409, "LAN_STOPPED")
            self.touch()
            if payload.get("sessionId") != self.doc_session_id:
                raise BridgeError("画稿会话不匹配。", 409, "STALE_SESSION", {"sessionId": self.doc_session_id, "version": self.doc_version})
            version = payload.get("version")
            if isinstance(version, bool) or not isinstance(version, int) or version < 0:
                raise BridgeError("保存版本无效。")
            if version > self.doc_version:
                raise BridgeError("不能记录尚未出现的画稿版本。", 409, "STALE_VERSION", {"version": self.doc_version, "sessionId": self.doc_session_id})
            if version > self.doc_saved:
                self.doc_saved = version
            response = self._document_state(None)
            response["ok"] = True
            return response

    def stop(self, expected=None):
        with self.lock:
            if expected:
                if expected.get("sessionId") != self.doc_session_id:
                    raise BridgeError("局域网会话已更新。", 409, "STALE_SESSION")
                if "savedVersion" in expected and (expected["savedVersion"] != self.doc_version or self.doc_saved != self.doc_version):
                    raise BridgeError("平板刚刚提交了修改，请再次保存并断开。", 409, "UNSAVED_VERSION")
            httpd = self.httpd
            self.httpd = None
            self.code = None
            self.token = None
            self.failures = 0
            self.session = None
            self.strokes = []
            self.commands = []
            self.events = []
            self.revision = 0
            self.doc = None
            self.doc_version = 0
            self.doc_saved = -1
            self.doc_session_id = None
            self.doc_writes = {}
            subscribers = list(self.subscribers)
            self.subscribers = []
            port = self.port
            self.port = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        for subscriber in subscribers:
            subscriber.append(None)
        return {"running": False, "port": port}

    def poll(self):
        if self.expire_if_idle():
            return {"running": False, "strokes": [], "commands": []}
        with self.lock:
            self.touch()
            strokes = list(self.strokes)
            commands = list(self.commands)
            self.strokes = []
            self.commands = []
            running = self.running
        return {"running": running, "strokes": strokes, "commands": commands}

    def handle_control(self, handler, method, path):
        if not path.startswith("/api/paint/lan/"):
            return False
        try:
            if path == "/api/paint/lan/mask-export" and method == "POST":
                handler.send_json(200, self.mask_exchange(_json_body(handler), desktop=True))
                return True
            if path == "/api/paint/lan/status" and method == "GET":
                handler.send_json(200, self.status())
                return True
            if path == "/api/paint/lan/poll" and method == "GET":
                handler.send_json(200, self.poll())
                return True
            if path == "/api/paint/lan/start" and method == "POST":
                payload = _json_body(handler)
                host = payload.get("bindHost") or "0.0.0.0"
                if host not in {"0.0.0.0", "127.0.0.1"}:
                    raise BridgeError("伴侣服务只绑定局域网或本机回环。")
                handler.send_json(200, self.start(payload, host=host, port=int(payload.get("port") or 0)))
                return True
            if path == "/api/paint/lan/snapshot" and method == "POST":
                handler.send_json(200, self.update_session(_json_body(handler)))
                return True
            if path == "/api/paint/lan/stop" and method == "POST":
                handler.send_json(200, self.stop(_json_body(handler)))
                return True
            if path == "/api/paint/lan/publish" and method == "POST":
                handler.send_json(200, self.publish(_json_body(handler)))
                return True
            route = urllib.parse.urlparse(path).path
            if route == "/api/paint/lan/document" and method == "GET":
                handler.send_json(200, self.document_view(_since_value(handler, path)))
                return True
            if route == "/api/paint/lan/document" and method == "POST":
                handler.send_json(200, self.apply_document(_json_body(handler)))
                return True
            if route == "/api/paint/lan/document-saved" and method == "POST":
                handler.send_json(200, self.mark_document_saved(_json_body(handler)))
                return True
            handler.send_json(404, {"code": "NOT_FOUND", "message": "接口不存在。"})
            return True
        except BridgeError as exc:
            handler.send_json(exc.status, _error_body(exc))
            return True
        except (TypeError, ValueError):
            handler.send_json(400, {"code": "BAD_LAN", "message": "局域网画板参数无效。"})
            return True

    def _validate_session(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("nodeId"), str) or not payload["nodeId"]:
            raise BridgeError("缺少要授权的绘画节点。")
        paper = payload.get("paper") or {}
        width = int(paper.get("width") or 0)
        height = int(paper.get("height") or 0)
        if width < 64 or height < 64 or width > 4096 or height > 4096:
            raise BridgeError("画纸尺寸无效。")
        layers = payload.get("layers") or []
        if not isinstance(layers, list) or not layers or len(layers) > 12:
            raise BridgeError("图层数量无效。")
        stored = []
        for layer in layers:
            if not isinstance(layer, dict) or not LAYER_ID.fullmatch(str(layer.get("id") or "")):
                raise BridgeError("图层编号无效。")
            stored.append({
                "id": layer["id"], "name": str(layer.get("name") or "图层")[:40],
                "visible": bool(layer.get("visible", True)), "opacity": _stored_opacity(layer.get("opacity"), 100),
                "blendMode": str(layer.get("blendMode") or "normal")[:20],
                "clippingMask": bool(layer.get("clippingMask")), "alphaLock": bool(layer.get("alphaLock")),
                "png": _png_bytes(layer.get("pngBase64")),
            })
        if "layerGroups" in payload:
            payload["layerGroups"] = _layer_groups(payload["layerGroups"], stored, True)
        payload["layers"] = stored
        payload["basePng"] = _png_bytes(payload.get("basePngBase64"))
        overlay = payload.get("baseOverlay") if isinstance(payload.get("baseOverlay"), dict) else {}
        payload["baseOverlay"] = {
            "visible": bool(overlay.get("visible", True)),
            "opacity": _stored_opacity(overlay.get("opacity"), 100),
            "position": "above" if overlay.get("position") == "above" else "below",
        }
        brushes = payload.get("brushes") if isinstance(payload.get("brushes"), list) else []
        payload["brushes"] = [item for item in brushes if isinstance(item, dict)][:40]
        return payload


def _json_body(handler):
    length = int(handler.headers.get("Content-Length", "0") or 0)
    if length < 0 or length > MAX_BODY:
        raise BridgeError("请求过大。", 413, "TOO_LARGE")
    raw = handler.rfile.read(length) if length else b"{}"
    return json.loads(raw.decode("utf-8"))


class CompanionHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, bridge, *args, **kwargs):
        self.bridge = bridge
        super().__init__(*args, **kwargs)

    def log_message(self, format, *args):
        return

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def _route(self, method):
        path = urllib.parse.urlparse(self.path).path
        if path in {"/api/projects", "/api/comfy/prompt", "/api/native3d/jobs"} or path.startswith(("/api/projects", "/api/comfy/", "/api/native3d/", "/api/agent/")):
            self._send(404, {"code": "NOT_FOUND", "message": "伴侣服务不提供该接口。"})
            return
        if path in {"/companion", "/companion/"} and method == "GET":
            body, content_type = self.bridge._companion_body()
            self._raw(200, body, content_type)
            return
        static = self.bridge._static(path) if method == "GET" else None
        if static:
            self._raw(200, static[0], static[1])
            return
        if path == "/api/lan/pair" and method == "POST":
            self._pair()
            return
        if not path.startswith("/api/lan/"):
            self._send(404, {"code": "NOT_FOUND", "message": "伴侣服务不提供该接口。"})
            return
        if not self._authorized():
            self._send(401, {"code": "UNAUTHORIZED", "message": "平板会话无效或已断开。"})
            return
        if path == "/api/lan/mask-export" and method == "POST":
            try:
                self._send(200, self.bridge.mask_exchange(_json_body(self), desktop=False))
            except BridgeError as exc:
                self._send(exc.status, _error_body(exc))
            except (ValueError, TypeError):
                self._send(400, {"message": "无效的遮罩导出请求。"})
            return
        if path == "/api/lan/session" and method == "GET":
            self._send(200, self._public_session())
            return
        if path == "/api/lan/base-image" and method == "GET":
            self._image((self.bridge.session or {}).get("basePng") or b"")
            return
        if path.startswith("/api/lan/layer/") and method == "GET":
            self._layer(path.rsplit("/", 1)[-1])
            return
        if path == "/api/lan/events" and method == "GET":
            self._events()
            return
        if path == "/api/lan/sync" and method == "GET":
            self._sync()
            return
        if path == "/api/lan/document" and method == "GET":
            self._document_get()
            return
        if path == "/api/lan/document" and method == "POST":
            self._document_post()
            return
        if path == "/api/lan/stroke" and method == "POST":
            self._stroke()
            return
        if path == "/api/lan/command" and method == "POST":
            self._command()
            return
        self._send(404, {"code": "NOT_FOUND", "message": "伴侣服务不提供该接口。"})

    def _authorized(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return False
        morsel = cookie.get(COOKIE)
        with self.bridge.lock:
            return bool(morsel and self.bridge.token and secrets.compare_digest(morsel.value, self.bridge.token))

    def _pair(self):
        try:
            payload = _json_body(self)
        except Exception:
            self._send(400, {"code": "BAD_LAN", "message": "配对参数无效。"})
            return
        code = str(payload.get("code") or "")
        with self.bridge.lock:
            if not self.bridge.running or not self.bridge.code:
                self._send(401, {"code": "UNAUTHORIZED", "message": "配对码已失效。"})
                return
            if self.bridge.failures >= MAX_FAILURES:
                self.bridge.code = None
                self._send(429, {"code": "PAIR_LOCKED", "message": "配对失败次数过多，请在电脑上重新生成。"})
                return
            if len(code) != len(self.bridge.code) or not secrets.compare_digest(code, self.bridge.code):
                self.bridge.failures += 1
                self._send(401, {"code": "BAD_CODE", "message": "配对码不正确。"})
                return
            self.bridge.token = secrets.token_hex(16)
            self.bridge.code = None
            token = self.bridge.token
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        body = json.dumps({"ok": True, "session": self._public_session()}, ensure_ascii=False).encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _public_session(self):
        session = self.bridge.session or {}
        return {
            "nodeId": session.get("nodeId"),
            "paper": session.get("paper"),
            "layers": [{
                "id": layer["id"], "name": layer["name"], "visible": layer["visible"], "opacity": layer["opacity"],
                "blendMode": layer.get("blendMode") or "normal", "clippingMask": bool(layer.get("clippingMask")),
                "alphaLock": bool(layer.get("alphaLock")),
            } for layer in session.get("layers") or []],
            "baseOverlay": session.get("baseOverlay") or {"visible": True, "opacity": 100, "position": "below"},
            "brushes": [{
                "id": item.get("id"), "name": item.get("name"), "kind": item.get("kind") or "",
                "params": item.get("params") if isinstance(item.get("params"), dict) else {},
                "stampPngBase64": item.get("stampPngBase64") if isinstance(item.get("stampPngBase64"), str) and len(item.get("stampPngBase64")) < 300000 else "",
            } for item in session.get("brushes") or [] if isinstance(item, dict)],
            "activeLayerId": session.get("activeLayerId") or (session.get("layers") or [{"id": ""}])[0]["id"],
            "layerGroups": _layer_groups(session.get("layerGroups"), session.get("layers") or [], False),
        }

    def _layer(self, layer_id):
        if not LAYER_ID.fullmatch(layer_id):
            self._send(404, {"code": "NOT_FOUND", "message": "找不到图层。"})
            return
        for layer in (self.bridge.session or {}).get("layers") or []:
            if layer["id"] == layer_id:
                self._image(layer.get("png") or b"")
                return
        self._send(404, {"code": "NOT_FOUND", "message": "找不到图层。"})

    def _image(self, data):
        if not data:
            self._send(404, {"code": "NOT_FOUND", "message": "没有可同步的图像。"})
            return
        self._raw(200, data, "image/png")

    def _stroke(self):
        try:
            payload = _json_body(self)
        except Exception:
            self._send(400, {"code": "BAD_LAN", "message": "笔迹无效。"})
            return
        points = payload.get("points") if isinstance(payload.get("points"), list) else []
        if len(points) > 5000:
            self._send(413, {"code": "TOO_LARGE", "message": "单笔点数过多。"})
            return
        layer_id = str(payload.get("layerId") or "")
        if not any(layer["id"] == layer_id for layer in (self.bridge.session or {}).get("layers") or []):
            self._send(404, {"code": "NOT_FOUND", "message": "笔迹图层不存在。"})
            return
        cleaned = []
        for point in points:
            if not isinstance(point, dict):
                continue
            x = _finite(point.get("x"))
            y = _finite(point.get("y"))
            pressure = _finite(point.get("pressure", 1))
            if x is None or y is None or pressure is None:
                self._send(400, {"code": "BAD_LAN", "message": "笔迹坐标无效。"})
                return
            cleaned.append({"x": x, "y": y, "pressure": pressure})
        tool = payload.get("tool") if payload.get("tool") in {"brush", "eraser", "bucket", "picker", "geometry"} else "brush"
        fill = None
        if tool == "bucket":
            if len(cleaned) != 1:
                self._send(400, {"code": "BAD_LAN", "message": "油漆桶需要一个落点。"})
                return
            fill = _normalize_bucket_fill(payload.get("fill"))
            if fill is None:
                self._send(400, {"code": "BAD_LAN", "message": "油漆桶参数无效。"})
                return
        stroke = {
            "clientId": str(payload.get("clientId") or "")[:40],
            "layerId": layer_id,
            "tool": tool,
            "brushId": str(payload.get("brushId") or "builtin-hard-round")[:64],
            "color": str(payload.get("color") or "#111111")[:32],
            "params": payload.get("params") if isinstance(payload.get("params"), dict) else {},
            "points": cleaned,
        }
        if fill is not None:
            stroke["fill"] = fill
        if self.bridge.expire_if_idle():
            self._send(409, {"code": "LAN_STOPPED", "message": "局域网画板已因空闲关闭。"})
            return
        with self.bridge.lock:
            self.bridge.touch()
            self.bridge.strokes.append(stroke)
        self._send(202, {"ok": True})

    def _command(self):
        try:
            payload = _json_body(self)
        except Exception:
            self._send(400, {"code": "BAD_LAN", "message": "图层指令无效。"})
            return
        kind = payload.get("type")
        if kind not in {"switchLayer", "toggleVisible", "opacity", "undo", "redo", "clearLayer"}:
            self._send(400, {"code": "BAD_LAN", "message": "不支持的图层指令。"})
            return
        command = {"type": kind, "layerId": str(payload.get("layerId") or ""), "opacity": payload.get("opacity"), "visible": payload.get("visible"), "clientId": str(payload.get("clientId") or "")[:40]}
        if self.bridge.expire_if_idle():
            self._send(409, {"code": "LAN_STOPPED", "message": "局域网画板已因空闲关闭。"})
            return
        with self.bridge.lock:
            self.bridge.touch()
            self.bridge.commands.append(command)
        self._send(202, {"ok": True})

    def _document_get(self):
        try:
            self._send(200, self.bridge.document_view(_since_value(self, self.path)))
        except BridgeError as exc:
            self._send(exc.status, _error_body(exc))

    def _document_post(self):
        try:
            self._send(200, self.bridge.apply_document(_json_body(self)))
        except BridgeError as exc:
            self._send(exc.status, _error_body(exc))
        except Exception:
            self._send(400, {"code": "BAD_DOCUMENT", "message": "画稿无效。"})

    def _sync(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            since = int((query.get("since") or ["0"])[0])
        except ValueError:
            since = 0
        with self.bridge.lock:
            self.bridge.touch()
            events = [item for item in self.bridge.events if item.get("revision", 0) > since]
            revision = self.bridge.revision
        self._send(200, {"revision": revision, "events": events, "session": self._public_session()})

    def _events(self):
        updates = []
        with self.bridge.lock:
            self.bridge.subscribers.append(updates)
            revision = self.bridge.revision
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            self.wfile.write(f"event: ready\ndata: {json.dumps({'revision': revision})}\n\n".encode("utf-8"))
            self.wfile.flush()
            while self.bridge.running:
                if updates:
                    item = updates.pop(0)
                    if item is None:
                        break
                    self.wfile.write(b"event: update\ndata: " + json.dumps(item, ensure_ascii=False).encode("utf-8") + b"\n\n")
                    self.wfile.flush()
                    continue
                time.sleep(0.2)
                if not updates:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except Exception:
            pass
        finally:
            with self.bridge.lock:
                if updates in self.bridge.subscribers:
                    self.bridge.subscribers.remove(updates)

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._raw(status, body, "application/json; charset=utf-8")

    def _raw(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)


def _companion_text(static_root):
    path = Path(static_root) / "companion.html" if static_root else None
    if path and path.is_file() and not path.is_symlink():
        return path.read_text(encoding="utf-8")
    return EMBEDDED_COMPANION


def _content_type(path):
    if path.endswith((".js", ".mjs", ".jsx")):
        return "text/javascript; charset=utf-8"
    if path.endswith(".css"):
        return "text/css; charset=utf-8"
    if path.endswith(".svg"):
        return "image/svg+xml"
    return "application/octet-stream"


def _safe_static_relative(ref, base, root):
    spec = str(ref or "").split("#", 1)[0].split("?", 1)[0].strip()
    if not spec or "\\" in spec or spec.startswith(("http://", "https://", "data:", "file:")):
        return None
    if spec.startswith("/"):
        candidate = (root / spec.lstrip("/")).resolve()
    elif base is not None:
        candidate = (Path(base) / spec).resolve()
    else:
        candidate = (root / spec).resolve()
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return None
    if any(part in {"", ".", ".."} for part in relative.parts):
        return None
    return relative.as_posix()


def _static_specs(text):
    specs = list(_MODULE_SPEC.findall(text))
    specs.extend(_CSS_URL.findall(text))
    return specs


def _static_allowlist(bridge):
    root_path = Path(bridge.static_root)
    html_path = root_path / "companion.html"
    try:
        stamp = (html_path.stat().st_mtime_ns, html_path.stat().st_size) if html_path.is_file() and not html_path.is_symlink() else (0, 0)
    except OSError:
        stamp = (0, 0)
    cache = bridge._allow_cache
    if cache and cache[0] == stamp and cache[1] == str(root_path):
        return cache[2]
    root = root_path.resolve()
    html = _companion_text(root_path)
    queue = [(ref, None) for ref in _HTML_REF.findall(html)]
    allowed = {}
    seen = set()
    while queue and len(seen) < 64:
        ref, base = queue.pop()
        relative = _safe_static_relative(ref, base, root)
        if relative is None or relative in seen:
            continue
        seen.add(relative)
        file = (root / relative).resolve()
        if root not in file.parents or not file.is_file() or file.is_symlink():
            continue
        allowed[relative] = file
        if file.suffix.lower() in {".js", ".mjs", ".jsx", ".css"} and file.stat().st_size <= 1_500_000:
            text = file.read_text(encoding="utf-8", errors="ignore")
            for spec in _static_specs(text):
                if spec.startswith(("./", "../", "/")):
                    queue.append((spec, file.parent))
    bridge._allow_cache = (stamp, str(root_path), allowed)
    return allowed


def _static_file(bridge, path):
    if not bridge.static_root:
        return None
    relative = path[1:] if path.startswith("/") else path
    if not relative or "\\" in relative or ".." in Path(relative).parts:
        return None
    allowed = _static_allowlist(bridge)
    file = allowed.get(Path(relative).as_posix())
    if file is None:
        return None
    return file.read_bytes(), _content_type(file.name)


def _companion_body(bridge):
    return _companion_text(bridge.static_root).encode("utf-8"), "text/html; charset=utf-8"


LanBridge._companion_body = lambda self: _companion_body(self)
LanBridge._static = lambda self, path: _static_file(self, path)
