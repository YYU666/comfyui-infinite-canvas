import base64
import io
import json
import re
import socket
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from pathlib import Path

from paint_lan_bridge import LanBridge, filter_addresses, parse_ipconfig


PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")


def session():
    return {
        "nodeId": "paint-1",
        "paper": {"width": 320, "height": 240, "background": "white"},
        "activeLayerId": "layer-1",
        "layers": [{"id": "layer-1", "name": "图层 1", "visible": True, "opacity": 100, "pngBase64": PNG}],
        "brushes": [{"id": "builtin-hard-round", "name": "硬圆勾线笔"}],
    }


def request(port, method, path, body=None, cookie=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=3) as response:
            return response.status, response.read(), response.headers.get("Set-Cookie")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Set-Cookie")


class LanBridgeTest(unittest.TestCase):
    def test_virtual_addresses_are_removed(self):
        usable = filter_addresses([
            {"name": "Ethernet", "address": "127.0.0.1"},
            {"name": "Link", "address": "169.254.3.4"},
            {"name": "docker0", "address": "172.17.0.1"},
            {"name": "vEthernet (WSL)", "address": "10.0.0.8"},
            {"name": "VMware Network Adapter", "address": "192.168.88.1"},
            {"name": "Wi-Fi", "address": "192.168.1.25"},
        ])
        self.assertEqual([(item["name"], item["address"]) for item in usable], [("Wi-Fi", "192.168.1.25")])

    def test_windows_adapters_prefer_real_lan(self):
        ranked = filter_addresses([
            {"name": "DESKTOP-7L28U1N", "address": "10.2.0.2"},
            {"name": "DESKTOP-7L28U1N", "address": "192.168.1.4"},
        ])
        self.assertEqual(ranked[0]["address"], "192.168.1.4")
        text = """
Wireless LAN adapter Wi-Fi:

   Description . . . . . . . . . . . : Intel Wi-Fi 6
   IPv4 Address. . . . . . . . . . . : 192.168.1.4

Ethernet adapter vEthernet (WSL):

   Description . . . . . . . . . . . : Hyper-V Virtual Ethernet Adapter
   IPv4 Address. . . . . . . . . . . : 172.21.0.1

Unknown adapter Clash:

   Description . . . . . . . . . . . : wintun tunnel
   IPv4 Address. . . . . . . . . . . : 10.2.0.2
"""
        names = [item["name"].lower() for item in filter_addresses(parse_ipconfig(text))]
        self.assertEqual(filter_addresses(parse_ipconfig(text))[0]["address"], "192.168.1.4")
        self.assertFalse(any("vethernet" in name or "clash" in name or "wintun" in name for name in names))

    def test_bridge_stays_down_until_started_and_rejects_foreign_routes(self):
        bridge = LanBridge()
        self.assertFalse(bridge.status()["running"])
        source = Path("workbench_lifecycle.py").read_text(encoding="utf-8")
        self.assertIn('("127.0.0.1", port)', source)
        try:
            started = bridge.start(session(), host="127.0.0.1", port=0)
            self.assertTrue(started["running"])
            self.assertRegex(started["code"], r"^\d{6}$")
            port = started["port"]
            self.assertNotIn(port, {8188, 8189, 8790, 8870})
            for path in ("/api/projects", "/api/comfy/prompt", "/api/native3d/jobs"):
                status, _body, _cookie = request(port, "GET", path)
                self.assertEqual(status, 404, path)
            status, _body, _cookie = request(port, "GET", "/api/lan/session")
            self.assertEqual(status, 401)
            status, body, _cookie = request(port, "POST", "/api/lan/pair", {"code": "000000"})
            self.assertEqual(status, 401)
            self.assertIn("配对码".encode(), body)
            for _ in range(4):
                request(port, "POST", "/api/lan/pair", {"code": "111111"})
            status, _body, _cookie = request(port, "POST", "/api/lan/pair", {"code": "222222"})
            self.assertEqual(status, 429)
        finally:
            bridge.stop()

    def test_pair_once_then_invalidate_after_stop(self):
        bridge = LanBridge()
        try:
            started = bridge.start(session(), host="127.0.0.1", port=0)
            port = started["port"]
            code = started["code"]
            status, body, cookie = request(port, "POST", "/api/lan/pair", {"code": code})
            self.assertEqual(status, 200)
            self.assertIn("HttpOnly", cookie)
            token = cookie.split(";", 1)[0]
            status, _body, _cookie = request(port, "POST", "/api/lan/sam3", {}, cookie=token)
            self.assertEqual(status, 404)
            status, _body, _cookie = request(port, "POST", "/api/lan/pair", {"code": code})
            self.assertEqual(status, 401)
            status, payload, _cookie = request(port, "GET", "/api/lan/session", cookie=token)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(payload)["nodeId"], "paint-1")
            status, image, _cookie = request(port, "GET", "/api/lan/layer/layer-1", cookie=token)
            self.assertEqual(status, 200)
            self.assertTrue(image.startswith(b"\x89PNG"))
            status, _body, _cookie = request(port, "GET", "/api/lan/session", cookie="refmuse_lan=deadbeef")
            self.assertEqual(status, 401)
            status, _body, _cookie = request(port, "POST", "/api/lan/stroke", {
                "clientId": "tablet", "layerId": "layer-1", "tool": "brush", "color": "#224466",
                "points": [{"x": 4, "y": 5, "pressure": 0.5}],
            }, cookie=token)
            self.assertEqual(status, 202)
            polled = bridge.poll()
            self.assertEqual(polled["strokes"][0]["color"], "#224466")
            self.assertEqual(bridge.poll()["strokes"], [])
            old = token
            bridge.stop()
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
            restarted = bridge.start(session(), host="127.0.0.1", port=0)
            status, _body, _cookie = request(restarted["port"], "GET", "/api/lan/session", cookie=old)
            self.assertEqual(status, 401)
            page, html, _cookie = request(restarted["port"], "GET", "/companion")
            self.assertEqual(page, 200)
            self.assertIn(b"companion", html.lower())
            missing, _body, _cookie = request(restarted["port"], "GET", "/assets/not-companion.js")
            self.assertEqual(missing, 404)
        finally:
            bridge.stop()


    def test_sync_idle_timeout_and_finite_points(self):
        source = Path("video_workbench_launcher.py").read_text(encoding="utf-8")
        self.assertLess(source.find("'/api/paint/lan/'"), source.find("'/api/paint/brushes'"))
        bridge = LanBridge()
        clock = {"t": 10}
        bridge._now = lambda: clock["t"]
        try:
            started = bridge.start(session(), host="127.0.0.1", port=0)
            port = started["port"]
            _status, _body, cookie = request(port, "POST", "/api/lan/pair", {"code": started["code"]})
            token = cookie.split(";", 1)[0]
            status, body, _cookie = request(port, "POST", "/api/lan/stroke", {
                "layerId": "layer-1", "points": [{"x": float("nan"), "y": 1, "pressure": 1}],
            }, cookie=token)
            self.assertEqual(status, 400)
            self.assertIn("坐标".encode(), body)
            bridge.publish({"type": "stroke", "clientId": "desktop", "layerId": "layer-1", "points": [{"x": 1, "y": 2, "pressure": 1}]})
            status, payload, _cookie = request(port, "GET", "/api/lan/sync?since=0", cookie=token)
            synced = json.loads(payload)
            self.assertEqual(status, 200)
            self.assertEqual(synced["events"][0]["clientId"], "desktop")
            sock = socket.create_connection(("127.0.0.1", port), timeout=2)
            sock.sendall(b"GET /api/lan/events HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: " + token.encode() + b"\r\n\r\n")
            sock.settimeout(2)
            data = b""
            while b"event: ready" not in data:
                data += sock.recv(1024)
            self.assertIn(b"text/event-stream", data.lower())
            self.assertNotIn(b"connection: close", data.lower())
            sock.close()
            clock["t"] = 10 + 3 * 60 * 60
            self.assertFalse(bridge.poll()["running"])
        finally:
            bridge.stop()


def solid_png(width, height, pixel=b"\x00\x00\x00\x00"):
    row = b"\x00" + pixel * width
    raw = row * height

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class HostCall:
    def __init__(self, path, body=None):
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        self.path = path
        self.headers = {"Content-Length": str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.status = None
        self.payload = None

    def send_json(self, status, payload):
        self.status = status
        self.payload = payload


def host_call(bridge, method, path, body=None):
    handler = HostCall(path, body)
    bridge.handle_control(handler, method, path)
    return handler.status, handler.payload


class PaintDocumentSyncTest(unittest.TestCase):
    def test_versioned_document_sync_is_scoped_and_idempotent(self):
        base_png = b"\x89PNG\r\n\x1a\n" + b"\x11" * 24
        payload = session()
        payload["title"] = "共享画板"
        payload["outputMode"] = "mask"
        payload["maskOverlayColor"] = "rgba(255, 48, 56, 0.5)"
        payload["swatches"] = ["#112233"]
        payload["layers"][0]["opacity"] = 0
        payload["layers"][0]["name"] = "线稿"
        payload["baseOverlay"] = {"visible": True, "opacity": 0, "position": "above"}
        payload["basePngBase64"] = base64.b64encode(base_png).decode("ascii")
        bridge = LanBridge()
        try:
            started = bridge.start(payload, host="127.0.0.1", port=0)
            self.assertRegex(started["sessionId"], r"^[0-9a-f]{32}$")
            restarted = bridge.start(payload, host="127.0.0.1", port=0)
            self.assertNotEqual(started["sessionId"], restarted["sessionId"])
            self.assertRegex(restarted["sessionId"], r"^[0-9a-f]{32}$")
            port = restarted["port"]
            status, view = host_call(bridge, "GET", "/api/paint/lan/document?since=-1")
            self.assertEqual(status, 200)
            self.assertEqual(view["version"], 0)
            self.assertEqual(view["savedVersion"], -1)
            self.assertEqual(view["sessionId"], restarted["sessionId"])
            self.assertEqual(view["document"]["title"], "共享画板")
            self.assertEqual(view["document"]["outputMode"], "mask")
            self.assertEqual(view["document"]["layers"][0]["opacity"], 0)
            self.assertEqual(view["document"]["baseOverlay"]["opacity"], 0)
            self.assertEqual(view["document"]["layers"][0]["name"], "线稿")
            self.assertNotIn("assetPath", view["document"])
            self.assertNotIn("nodeId", view["document"])
            status, unchanged = host_call(bridge, "GET", "/api/paint/lan/document?since=0")
            self.assertEqual(status, 200)
            self.assertIsNone(unchanged["document"])
            status, ahead = host_call(bridge, "GET", "/api/paint/lan/document?since=9007199254740991")
            self.assertIsNone(ahead["document"])
            self.assertEqual(ahead["savedVersion"], -1)
            denied, _body, _cookie = request(port, "GET", "/api/lan/document")
            self.assertEqual(denied, 401)
            _status, _body, cookie = request(port, "POST", "/api/lan/pair", {"code": restarted["code"]})
            token = cookie.split(";", 1)[0]
            status, raw, _cookie = request(port, "GET", "/api/lan/document", cookie=token)
            paired_view = json.loads(raw)
            self.assertEqual(status, 200)
            self.assertEqual(paired_view["sessionId"], view["sessionId"])
            self.assertEqual(paired_view["document"]["layers"][0]["opacity"], 0)
            status, session_raw, _cookie = request(port, "GET", "/api/lan/session", cookie=token)
            self.assertEqual(json.loads(session_raw)["layers"][0]["opacity"], 0)
            self.assertEqual(json.loads(session_raw)["nodeId"], "paint-1")
            document = paired_view["document"]
            write = {"sessionId": paired_view["sessionId"], "baseVersion": 0, "writeId": "retry-1", "document": document}
            status, first, _cookie = request(port, "POST", "/api/lan/document", write, cookie=token)
            first_body = json.loads(first)
            self.assertEqual(status, 200)
            self.assertEqual(first_body["version"], 1)
            self.assertEqual(first_body["savedVersion"], -1)
            status, second, _cookie = request(port, "POST", "/api/lan/document", write, cookie=token)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(second)["version"], 1)
            changed = json.loads(json.dumps(document))
            changed["title"] = "第二笔"
            stale = {"sessionId": paired_view["sessionId"], "baseVersion": 0, "writeId": "retry-2", "document": changed}
            status, body, _cookie = request(port, "POST", "/api/lan/document", stale, cookie=token)
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(body)["code"], "STALE_VERSION")
            status, host_view = host_call(bridge, "GET", "/api/paint/lan/document?since=0")
            self.assertEqual(host_view["version"], 1)
            self.assertEqual(host_view["document"]["title"], "共享画板")
            conflict = {"sessionId": paired_view["sessionId"], "baseVersion": 1, "writeId": "retry-1", "document": changed}
            status, conflict_body = host_call(bridge, "POST", "/api/paint/lan/document", conflict)
            self.assertEqual(status, 409)
            self.assertEqual(conflict_body["code"], "WRITE_CONFLICT")
            accepted = {"sessionId": paired_view["sessionId"], "baseVersion": 1, "writeId": "host-2", "document": changed}
            status, posted = host_call(bridge, "POST", "/api/paint/lan/document", accepted)
            self.assertEqual(status, 200)
            self.assertEqual(posted["version"], 2)
            self.assertEqual(posted["document"]["title"], "第二笔")
            pixels = base64.b64encode(solid_png(320, 240, b"\x10\x20\x30\xff")).decode("ascii")
            wrong = json.loads(json.dumps(changed))
            wrong["layers"][0]["pngBase64"] = base64.b64encode(solid_png(64, 64)).decode("ascii")
            status, rejected = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": paired_view["sessionId"], "baseVersion": 2, "writeId": "bad-size", "document": wrong,
            })
            self.assertEqual(status, 400)
            self.assertIn("尺寸", rejected["message"])
            painted = json.loads(json.dumps(changed))
            painted["layers"][0]["pngBase64"] = pixels
            painted["layers"][0]["opacity"] = 0
            status, painted_body = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": paired_view["sessionId"], "baseVersion": 2, "writeId": "good-png", "document": painted,
            })
            self.assertEqual(status, 200)
            self.assertEqual(painted_body["version"], 3)
            self.assertEqual(painted_body["document"]["layers"][0]["opacity"], 0)
            status, image, _cookie = request(port, "GET", "/api/lan/layer/layer-1", cookie=token)
            self.assertEqual(status, 200)
            self.assertTrue(image.startswith(b"\x89PNG"))
            self.assertEqual(struct.unpack(">II", image[16:24]), (320, 240))
            status, base, _cookie = request(port, "GET", "/api/lan/base-image", cookie=token)
            self.assertEqual(base, base_png)
            for extra in (
                {"assetPath": "assets/secret.png"},
                {"url": "https://example.test/a.png"},
                {"nodeId": "other-node"},
                {"basePngBase64": pixels},
            ):
                smuggled = json.loads(json.dumps(painted))
                smuggled.update(extra)
                status, denied_body = host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": paired_view["sessionId"], "baseVersion": 3, "writeId": "smuggle", "document": smuggled,
                })
                self.assertEqual(status, 400, extra)
                self.assertIn("路径", denied_body["message"] + denied_body["code"])
            status, session_raw, _cookie = request(port, "GET", "/api/lan/session", cookie=token)
            self.assertEqual(json.loads(session_raw)["nodeId"], "paint-1")
            missing, _body, _cookie = request(port, "POST", "/api/lan/document-saved", {"sessionId": paired_view["sessionId"], "version": 3}, cookie=token)
            self.assertEqual(missing, 404)
            status, saved = host_call(bridge, "POST", "/api/paint/lan/document-saved", {"sessionId": paired_view["sessionId"], "version": 3})
            self.assertEqual(status, 200)
            self.assertEqual(saved["savedVersion"], 3)
            status, older = host_call(bridge, "POST", "/api/paint/lan/document-saved", {"sessionId": paired_view["sessionId"], "version": 1})
            self.assertEqual(older["savedVersion"], 3)
            status, future = host_call(bridge, "POST", "/api/paint/lan/document-saved", {"sessionId": paired_view["sessionId"], "version": 9})
            self.assertEqual(future["code"], "STALE_VERSION")
            self.assertEqual(future.get("savedVersion", saved["savedVersion"]), 3)
            status, polled = host_call(bridge, "GET", "/api/paint/lan/document?since=9007199254740991")
            self.assertIsNone(polled["document"])
            self.assertEqual(polled["savedVersion"], 3)
            for blocked in ("/api/projects", "/api/paint/lan/document", "/api/paint/lan/document-saved"):
                status, _body, _cookie = request(port, "GET", blocked, cookie=token)
                self.assertEqual(status, 404, blocked)
        finally:
            bridge.stop()

    def test_fill_settings_survive_start_apply_and_old_clients(self):
        payload = session()
        payload["layers"].append({"id": "ink", "name": "人物线稿", "visible": False, "opacity": 100, "pngBase64": PNG})
        payload["fillSettings"] = {"referenceMode": "layer", "referenceLayerId": "ink", "closeGap": 5}
        bridge = LanBridge()
        try:
            bridge.start(payload, host="127.0.0.1", port=0)
            status, view = host_call(bridge, "GET", "/api/paint/lan/document?since=-1")
            self.assertEqual(status, 200)
            self.assertEqual(view["document"]["fillSettings"], {"referenceMode": "layer", "referenceLayerId": "ink", "closeGap": 5})
            omitted = json.loads(json.dumps(view["document"]))
            del omitted["fillSettings"]
            omitted["title"] = "旧客户端"
            status, posted = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": view["sessionId"], "baseVersion": 0, "writeId": "old-1", "document": omitted,
            })
            self.assertEqual(status, 200)
            self.assertEqual(posted["document"]["title"], "旧客户端")
            self.assertEqual(posted["document"]["fillSettings"], view["document"]["fillSettings"])
            removed = json.loads(json.dumps(posted["document"]))
            del removed["fillSettings"]
            removed["layers"] = [layer for layer in removed["layers"] if layer["id"] != "ink"]
            status, fallen = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": view["sessionId"], "baseVersion": 1, "writeId": "old-2", "document": removed,
            })
            self.assertEqual(status, 200)
            self.assertEqual(fallen["document"]["fillSettings"], {"referenceMode": "visible", "referenceLayerId": "", "closeGap": 5})
            updated = json.loads(json.dumps(fallen["document"]))
            updated["fillSettings"] = {"referenceMode": "active", "referenceLayerId": "layer-1", "closeGap": 8}
            status, active = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": view["sessionId"], "baseVersion": 2, "writeId": "new-3", "document": updated,
            })
            self.assertEqual(status, 200)
            self.assertEqual(active["document"]["fillSettings"], {"referenceMode": "active", "referenceLayerId": "", "closeGap": 8})
            zero = json.loads(json.dumps(active["document"]))
            zero["fillSettings"] = {"referenceMode": "visible", "referenceLayerId": "", "closeGap": 0}
            status, closed = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": view["sessionId"], "baseVersion": 3, "writeId": "new-4", "document": zero,
            })
            self.assertEqual(status, 200)
            self.assertEqual(closed["document"]["fillSettings"]["closeGap"], 0)
            status, retried = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": view["sessionId"], "baseVersion": 0, "writeId": "old-1", "document": omitted,
            })
            self.assertEqual(status, 200)
            self.assertEqual(retried["version"], 1)
            self.assertIsNone(retried["document"])
            for bad_settings in (
                {"referenceMode": "visible", "referenceLayerId": "", "closeGap": 9},
                {"referenceMode": "layer", "referenceLayerId": "../ink", "closeGap": 1},
                {"referenceMode": "nope", "referenceLayerId": "", "closeGap": 1},
                {"referenceMode": "visible", "referenceLayerId": "", "closeGap": True},
            ):
                bad = json.loads(json.dumps(closed["document"]))
                bad["fillSettings"] = bad_settings
                status, rejected = host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": view["sessionId"], "baseVersion": 4, "writeId": "bad", "document": bad,
                })
                self.assertEqual(status, 400, bad_settings)
                self.assertIn("填色", rejected["message"])
            self.assertEqual(bridge.document_view(-1)["document"]["fillSettings"]["closeGap"], 0)
        finally:
            bridge.stop()
        plain = LanBridge()
        try:
            plain.start(session(), host="127.0.0.1", port=0)
            _status, view = host_call(plain, "GET", "/api/paint/lan/document?since=-1")
            self.assertEqual(view["document"]["fillSettings"], {"referenceMode": "visible", "referenceLayerId": "", "closeGap": 0})
        finally:
            plain.stop()

    def test_layer_groups_survive_old_clients_and_can_be_cleared(self):
        payload = session()
        payload["layers"].append({**payload["layers"][0], "id": "ink"})
        payload["layerGroups"] = [{"id": "group-1", "name": "组", "layerIds": ["layer-1", "ink"]}]
        bridge = LanBridge()
        try:
            bridge.start(payload, host="127.0.0.1", port=0)
            view = bridge.document_view(-1)
            self.assertEqual(view["document"]["layerGroups"], payload["layerGroups"])

            def post(version, document, write_id):
                return host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": view["sessionId"], "baseVersion": version,
                    "writeId": write_id, "document": document,
                })

            old = dict(view["document"])
            del old["layerGroups"]
            status, kept = post(0, old, "old")
            self.assertEqual(status, 200)
            self.assertEqual(kept["document"]["layerGroups"], payload["layerGroups"])

            bad = {**old, "layerGroups": [{**payload["layerGroups"][0], "layerIds": ["ink", "ink"]}]}
            status, _body = post(1, bad, "bad")
            self.assertEqual(status, 400)

            status, cleared = post(1, {**old, "layerGroups": []}, "clear")
            self.assertEqual(status, 200)
            self.assertEqual(cleared["document"]["layerGroups"], [])
        finally:
            bridge.stop()

    def test_group_flags_are_strict_and_survive_older_wire_clients(self):
        payload = session()
        payload["layerGroups"] = [
            {"id": "ink", "name": "线稿", "layerIds": ["layer-1"], "visible": False, "locked": True}
        ]
        bridge = LanBridge()
        try:
            bridge.start(payload, host="127.0.0.1", port=0)
            initial = bridge.document_view(-1)
            group = initial["document"]["layerGroups"][0]
            self.assertEqual(group, payload["layerGroups"][0])

            def post(version, item):
                return host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": initial["sessionId"], "baseVersion": version, "writeId": f"flag-{version}",
                    "document": {**initial["document"], "layerGroups": [item]},
                })

            status, old = post(0, {"id": "ink", "name": "服装", "layerIds": ["layer-1"]})
            self.assertEqual(status, 200)
            self.assertEqual(old["document"]["layerGroups"][0], {**group, "name": "服装"})
            for key in ("visible", "locked"):
                status, _invalid = post(1, {**group, key: 1})
                self.assertEqual(status, 400)
            status, cleared = post(1, {**group, "visible": True, "locked": False})
            self.assertEqual(status, 200)
            self.assertEqual(cleared["document"]["layerGroups"], [{"id": "ink", "name": "线稿", "layerIds": ["layer-1"]}])
        finally:
            bridge.stop()

    def test_nested_groups_exchange_parent_links_and_reject_invalid_hierarchies(self):
        payload = session()
        payload["layers"].extend([{**payload["layers"][0], "id": name} for name in ("ink", "fold")])
        outer = {"id": "outer", "name": "服装", "layerIds": ["layer-1", "ink", "fold"]}
        inner = {"id": "inner", "name": "线稿", "parentId": "outer", "layerIds": ["ink", "fold"], "locked": True}
        deep = {"id": "deep", "name": "细节", "parentId": "inner", "layerIds": ["ink", "fold"], "visible": False}
        payload["layerGroups"] = [deep, inner, outer]
        bridge = LanBridge()
        try:
            bridge.start(payload, host="127.0.0.1", port=0)
            initial = bridge.document_view(-1)
            self.assertEqual(initial["document"]["layerGroups"], [outer, inner, deep])

            def post(groups, tag):
                return host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": initial["sessionId"], "baseVersion": 0, "writeId": tag,
                    "document": {**initial["document"], "layerGroups": groups},
                })

            for number, groups in enumerate((
                [{**outer, "parentId": "deep"}, inner, deep],
                [outer, {**inner, "parentId": "missing"}, deep],
                [outer, inner, {**deep, "parentId": "outer"}],
                [{**outer, "layerIds": ["layer-1", "ink"]}, inner, deep],
            )):
                status, _error = post(groups, f"nested-bad-{number}")
                self.assertEqual(status, 400)
            exit_subgroup = {**deep, "parentId": "outer"}
            status, applied = post([outer, exit_subgroup], "nested-ok")
            self.assertEqual(status, 200)
            self.assertEqual(applied["document"]["layerGroups"], [outer, exit_subgroup])
        finally:
            bridge.stop()

    def test_group_composite_options_roundtrip_and_defaults_reset(self):
        payload = session()
        outer = {"id": "parent", "name": "父组", "layerIds": ["layer-1"], "blendMode": "multiply", "opacity": 40}
        inner = {"id": "child", "name": "子组", "layerIds": ["layer-1"], "parentId": "parent", "blendMode": "screen", "opacity": 0}
        payload["layerGroups"] = [outer, inner]
        bridge = LanBridge()
        try:
            bridge.start(payload, host="127.0.0.1", port=0)
            initial = bridge.document_view(-1)
            self.assertEqual(initial["document"]["layerGroups"], [outer, inner])

            def post(version, group, write_id):
                return host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": initial["sessionId"], "baseVersion": version, "writeId": write_id,
                    "document": {**initial["document"], "layerGroups": [outer, group]},
                })

            legacy = {key: value for key, value in inner.items() if key not in ("opacity", "blendMode")}
            status, kept = post(0, legacy, "legacy")
            self.assertEqual(status, 200)
            self.assertEqual(kept["document"]["layerGroups"], [outer, inner])
            for index, invalid in enumerate(({"opacity": True}, {"opacity": -1}, {"opacity": 20.5}, {"blendMode": []}, {"blendMode": "unknown"})):
                status, _error = post(1, {**inner, **invalid}, f"invalid-{index}")
                self.assertEqual(status, 400)
            status, reset = post(1, {**inner, "opacity": 100, "blendMode": "passthrough"}, "reset")
            self.assertEqual(status, 200)
            self.assertEqual(reset["document"]["layerGroups"], [outer, legacy])
        finally:
            bridge.stop()

    def test_lost_write_id_is_bounded_and_base_image_is_not_replaced(self):
        bridge = LanBridge()
        try:
            bridge.start(session(), host="127.0.0.1", port=0)
            status, view = host_call(bridge, "GET", "/api/paint/lan/document")
            self.assertIsNotNone(view["document"])
            document = view["document"]
            for index in range(65):
                edited = json.loads(json.dumps(document))
                edited["title"] = f"版本{index}"
                status, body = host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": view["sessionId"], "baseVersion": index, "writeId": f"w-{index}", "document": edited,
                })
                self.assertEqual(status, 200, body)
                self.assertEqual(body["version"], index + 1)
                document = body["document"]
            status, replay = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": view["sessionId"], "baseVersion": 64, "writeId": "w-64", "document": document,
            })
            self.assertEqual(status, 200)
            self.assertEqual(replay["version"], 65)
            status, expired = host_call(bridge, "POST", "/api/paint/lan/document", {
                "sessionId": view["sessionId"], "baseVersion": 0, "writeId": "w-0", "document": view["document"],
            })
            self.assertEqual(status, 409)
            self.assertEqual(bridge.doc_version, 65)
        finally:
            bridge.stop()

    def test_disconnect_requires_current_durable_document(self):
        bridge = LanBridge(None)
        state = bridge.start(session(), host="127.0.0.1")
        try:
            expected = {"sessionId": state["sessionId"], "savedVersion": 0}
            self.assertEqual(host_call(bridge, "POST", "/api/paint/lan/stop", expected)[0], 409)
            self.assertTrue(bridge.running)
            bridge.mark_document_saved({"sessionId": state["sessionId"], "version": 0})
            self.assertEqual(host_call(bridge, "POST", "/api/paint/lan/stop", expected)[0], 200)
            self.assertFalse(bridge.running)
        finally:
            bridge.stop()

    def test_compare_and_swap_is_atomic(self):
        bridge = LanBridge()
        try:
            bridge.start(session(), host="127.0.0.1", port=0)
            _status, view = host_call(bridge, "GET", "/api/paint/lan/document")
            barrier = threading.Barrier(2)
            outcomes = []

            def attempt(write_id, title):
                document = json.loads(json.dumps(view["document"]))
                document["title"] = title
                barrier.wait(timeout=2)
                status, body = host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": view["sessionId"], "baseVersion": 0, "writeId": write_id, "document": document,
                })
                outcomes.append((status, body.get("version"), body.get("code")))

            threads = [threading.Thread(target=attempt, args=(f"race-{index}", f"标题{index}")) for index in (1, 2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
            self.assertEqual(sorted(item[0] for item in outcomes), [200, 409])
            self.assertEqual(bridge.doc_version, 1)
        finally:
            bridge.stop()

    def test_static_allowlist_follows_companion_module_imports(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            assets = root / "assets"
            assets.mkdir()
            (root / "companion.html").write_text(
                '<!doctype html><script type="module" src="/assets/companion.js"></script>\n',
                encoding="utf-8",
            )
            (assets / "companion.js").write_text(
                'import { paint } from "./paint-shared.js";\nexport const app = paint;\n',
                encoding="utf-8",
            )
            (assets / "paint-shared.js").write_text("export const paint = 1;\n", encoding="utf-8")
            (assets / "secret.js").write_text("export const secret = 1;\n", encoding="utf-8")
            before = sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())
            bridge = LanBridge(static_root=root)
            try:
                started = bridge.start(session(), host="127.0.0.1", port=0)
                port = started["port"]
                status, shared, _cookie = request(port, "GET", "/assets/paint-shared.js")
                self.assertEqual(status, 200)
                self.assertIn(b"export const paint", shared)
                status, entry, _cookie = request(port, "GET", "/assets/companion.js")
                self.assertEqual(status, 200)
                self.assertIn(b"paint-shared.js", entry)
                for blocked in ("/assets/secret.js", "/outside.js", "/assets/../paint-shared.js"):
                    status, _body, _cookie = request(port, "GET", blocked)
                    self.assertEqual(status, 404, blocked)
                _status, view = host_call(bridge, "GET", "/api/paint/lan/document")
                status, _posted = host_call(bridge, "POST", "/api/paint/lan/document", {
                    "sessionId": view["sessionId"], "baseVersion": 0, "writeId": "static-1", "document": view["document"],
                })
                self.assertEqual(status, 200)
            finally:
                bridge.stop()
            after = sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())
            self.assertEqual(after, before)
        dist = Path("dist")
        html_path = dist / "companion.html"
        if not html_path.is_file():
            return
        html = html_path.read_text(encoding="utf-8")
        entry_match = re.search(r'src="([^"]+\.js)"', html)
        if not entry_match:
            return
        bridge = LanBridge(static_root=dist)
        try:
            started = bridge.start(session(), host="127.0.0.1", port=0)
            port = started["port"]
            status, entry, _cookie = request(port, "GET", entry_match.group(1))
            self.assertEqual(status, 200)
            specs = re.findall(r'from"(\./[^"]+\.js)"', entry.decode("utf-8", errors="ignore"))
            self.assertTrue(specs)
            for spec in specs:
                status, shared, _cookie = request(port, "GET", "/assets/" + spec[2:])
                self.assertEqual(status, 200, spec)
                self.assertGreater(len(shared), 1000)
            for main in dist.glob("assets/main-*.js"):
                status, _body, _cookie = request(port, "GET", "/assets/" + main.name)
                self.assertEqual(status, 404, main.name)
        finally:
            bridge.stop()


if __name__ == "__main__":
    unittest.main()
