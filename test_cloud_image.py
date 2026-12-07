from __future__ import annotations

import base64
import http.client
import io
import json
import os
import secrets
import socket
import tempfile
import threading
import time
import unittest
import zipfile
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, PngImagePlugin

from canvas_page_bridge import CanvasPageBridge
from cloud_api import CloudAPI
from cloud_provider_secrets import CloudError, CloudSecrets, parse_base, request_json, resolve_target
from native_cloud_image import CloudImage
from project_api import ProjectAPI
from project_store import ProjectStore, StoreError
from thumbnail_cache import ThumbnailCache
from video_workbench_launcher import WorkbenchHandler


def png(color, size=(8, 8), metadata=None):
    stream = io.BytesIO()
    options = PngImagePlugin.PngInfo()
    if metadata:
        options.add_text("Comment", metadata)
    Image.new("RGB", size, color).save(stream, "PNG", pnginfo=options)
    return stream.getvalue()


def inline(data):
    return {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(data).decode()}}


class MockProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path.endswith("/v1/models"):
            self.reply(200, {"data": []})
        else:
            self.reply(200, {"models": []})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        auth = self.headers.get("Authorization") or self.headers.get("x-goog-api-key")
        self.server.calls.append((self.path, self.headers["Content-Type"], auth, body))
        if self.server.provider_status:
            status = self.server.provider_status
            if status == 302:
                self.send_response(status)
                self.send_header("Location", self.server.base + "/must-not-follow")
                self.end_headers()
            else:
                self.reply(status, {"error": auth})
            return
        self.server.started.set()
        self.server.release.wait(4)
        final = base64.b64encode(self.server.image).decode()
        review = json.dumps({"pass": True, "score": 92, "issues": [auth], "suggestedPromptFix": "调整背景", "summary": auth})
        if self.path.endswith("/responses"):
            response = {"output": [{"type": "message", "content": [{"type": "output_text", "text": review}]}]}
        elif ":generateContent" not in self.path:
            response = {"data": [{"b64_json": final, "revised_prompt": auth}]}
        elif "responseJsonSchema" in json.loads(body)["generationConfig"]:
            response = {"candidates": [{"content": {"parts": [{"text": "discard", "thought": True}, {"text": review}]}}]}
        else:
            response = {"candidates": [{"content": {"parts": [
                {**inline(png("magenta")), "thought": True}, {"text": auth}, inline(self.server.image),
            ]}}]}
        self.reply(200, response)

    def reply(self, status, data):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(json.dumps(data).encode())
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass


class CloudTest(unittest.TestCase):
    def setUp(self):
        local = tempfile.TemporaryDirectory()
        self.addCleanup(local.cleanup)
        self.root = Path(local.name)
        self.key = secrets.token_urlsafe(28)
        self.variables = patch.dict(os.environ, {"OPENAI_API_KEY": "", "GEMINI_API_KEY": ""})
        self.variables.start()
        self.addCleanup(self.variables.stop)
        self.provider = self.server(MockProvider)
        self.provider.image = png("green", metadata=self.key)
        self.provider.calls = []
        self.provider.provider_status = 0
        self.provider.started = threading.Event()
        self.provider.release = threading.Event()
        self.provider.release.set()
        self.secrets = CloudSecrets(self.root / "runtime")
        self.store = ProjectStore(self.root / "projects")
        self.addCleanup(self.store.close)
        self.driver = CloudImage(self.store, self.secrets, timeout=2)
        self.service = CloudAPI(self.secrets, self.driver)
        self.store.validate_document = self.service.validate_project_data
        self.workbench = self.server(WorkbenchHandler)
        self.workbench.token = secrets.token_urlsafe(32)
        self.workbench.cloud_api = self.service
        self.workbench.project_api = ProjectAPI(self.store)
        self.workbench.thumbnail_cache = ThumbnailCache(self.root / "thumbs", self.store, "http://127.0.0.1:1")
        # Submission has no reason to read a local scheduler, including if all its slots are busy.
        self.workbench.queue_manager = Mock()
        self.workbench.queue_manager.enqueue.side_effect = AssertionError("must never call ComfyUI queue")
        self.workbench.queue_manager.snapshot.return_value = {"jobs": [{"status": "running"}]}
        self.workbench.queue_api = Mock()
        self.workbench.queue_api.handle_get.return_value = False
        self.workbench.queue_api.handle_post.return_value = False
        document = self.store.create("Cloud test", {"nodes": [], "edges": [], "viewport": {"x": 0, "y": 0, "zoom": 1}})
        self.project = document["id"]
        self.store.open(self.project)

    def server(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.base = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def api(self, route, data=None, *, headers=None, token=True):
        connection = http.client.HTTPConnection("127.0.0.1", self.workbench.server_port, timeout=5)
        actual = {"X-H3-Token": self.workbench.token} if token else {}
        if data is not None:
            actual["Content-Type"] = "application/json"
        actual.update(headers or {})
        try:
            connection.request("GET" if data is None else "POST", route, json.dumps(data) if data is not None else None, actual)
            response = connection.getresponse()
            payload = response.read()
            self.assertNotIn(self.key.encode(), payload, "a response contained the generated fixture credential")
            if response.getheader("Content-Type", "").startswith("application/json"):
                payload = json.loads(payload)
            return response.status, payload
        finally:
            connection.close()

    def configure(self, provider, version=""):
        status, result = self.api("/api/cloud/settings/save", {"provider": provider, "apiKey": self.key, "baseUrl": self.provider.base + version})
        self.assertEqual(status, 200)
        self.assertEqual((result["source"], result["configured"]), ("saved", True))

    def prepare(self, provider, references=False, **settings):
        nodes, edges = [], []
        if references:
            for index, color in enumerate(("red", "blue")):
                asset = self.store.put_asset(self.project, "reference.png", io.BytesIO(png(color)), "image/png")["asset"]["path"]
                nodes.append({"id": color, "type": "media", "position": {"x": 0, "y": index},
                              "data": {"kind": "image", "assetPath": asset}})
                edges.append({"id": f"edge-{index}", "source": color, "target": "cloud", "sourceHandle": "ref", "targetHandle": "references"})
        nodes.append({"id": "cloud", "type": "generator", "position": {"x": 40, "y": 0},
                      "data": {"mode": "cloudImage", "cloudProvider": provider, "prompt": "Make an image.", **settings}})
        current = self.store.get(self.project)
        current["canvas"].update(nodes=nodes, edges=edges)
        self.store.save(self.project, current, current["revision"])
        return nodes

    def submit(self, request_id=None):
        return self.api("/api/cloud/generate-image", {"projectId": self.project, "nodeId": "cloud", "requestId": request_id or secrets.token_hex(16)})

    def wait(self, job):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status, state = self.api("/api/cloud/job", {"jobId": job["id"]})
            self.assertEqual(status, 200)
            if state["status"] != "running":
                return state
            time.sleep(0.02)
        self.fail("fixture cloud job did not reach terminal state")

    def test_settings_mask_dpapi_clear_and_env_fallback(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": secrets.token_urlsafe(30)}):
            self.assertEqual(self.api("/api/cloud/settings")[1]["openai"]["source"], "env")
            self.configure("openai", "/v1")
            state = self.api("/api/cloud/settings")[1]
            self.assertEqual(state["openai"]["masked"], "••••••••")
            self.assertEqual(state["gemini"]["source"], "none")
            if os.name == "nt":
                self.assertNotIn(base64.b64encode(self.key.encode()), self.secrets.path.read_bytes())
            self.assertNotIn(self.key.encode(), self.secrets.path.read_bytes())
            self.assertEqual(self.api("/api/cloud/settings/test", {"provider": "openai"})[1]["ok"], True)
            self.assertEqual(self.api("/api/cloud/settings/clear", {"provider": "openai"})[1]["source"], "env")
            self.assertEqual(self.api("/api/cloud/settings")[1]["openai"]["baseUrl"], "https://api.openai.com")
        self.configure("gemini", "/v1beta")
        self.assertEqual(self.api("/api/cloud/settings/test", {"provider": "gemini"})[0], 200)

    def test_auth_same_origin_and_explicit_token(self):
        route = "/api/cloud/settings"
        origin = self.workbench.base
        cookie = {"Cookie": f"h3_session_{self.workbench.server_port}={self.workbench.token}"}
        self.assertEqual(self.api(route, token=False)[0], 401)
        self.assertEqual(self.api(route, headers=cookie, token=False)[0], 401)
        self.assertEqual(self.api(route, headers={"Origin": "https://invalid.example"})[0], 403)
        self.assertEqual(self.api(route, headers={"Origin": origin.replace("127.0.0.1", "localhost")})[0], 403)
        self.assertEqual(self.api(route, headers={"Host": "invalid.example"})[0], 403)
        self.assertEqual(self.api("/api/cloud/session", token=False, headers=cookie)[0], 401)
        status, session = self.api("/api/cloud/session", token=False, headers={**cookie, "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200)
        self.assertNotEqual(session["token"], self.workbench.token)
        self.assertEqual(self.api(route, token=False, headers={"X-H3-Token": session["token"], "Origin": origin})[0], 200)

    def test_outbound_dns_and_tls_pin(self):
        for value in ("http://public.example", "http://127.1", "https://localhost", "https://127.0.0.1", "https://10.1.2.3", "https://public.example/x/..", "https://public.example?secret=x"):
            with self.subTest(value=value), self.assertRaises(CloudError):
                parse_base(value)
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))
        base = parse_base("https://example.invalid")
        with patch("socket.getaddrinfo", return_value=[public, private]), self.assertRaises(CloudError):
            resolve_target(base)
        with patch("socket.getaddrinfo", side_effect=AssertionError("mock must never use DNS")):
            self.assertEqual(resolve_target(parse_base("http://localhost:9"))[0][4], ("127.0.0.1", 9))
        upstream = Mock()
        upstream.__enter__ = Mock(return_value=upstream)
        upstream.__exit__ = Mock()
        upstream.status = 200
        upstream.read.return_value = b'{}'
        with patch("socket.getaddrinfo", side_effect=[[public], [private]]) as dns, patch("socket.socket") as transport, \
                patch("ssl.create_default_context") as tls, patch("http.client.HTTPConnection") as client:
            client.return_value.getresponse.return_value = upstream
            self.assertEqual(request_json(base, "/v1/models", "openai", self.key), {})
            dns.assert_called_once()
            transport.return_value.connect.assert_called_once_with(("8.8.8.8", 443))
            tls.return_value.wrap_socket.assert_called_once_with(transport.return_value, server_hostname="example.invalid")
            self.assertEqual(client.return_value.request.call_args.args[3]["Host"], "example.invalid")

    def test_openai_generation_and_ordered_multipart(self):
        self.configure("openai", "/v1")
        for refs in (False, True):
            self.prepare("openai", references=refs, cloudModel="custom-image", cloudQuality="high")
            status, queued = self.submit()
            self.assertEqual(status, 202)
            state = self.wait(queued)
            path, media_type, auth, body = self.provider.calls[-1]
            self.assertTrue(auth == "Bearer " + self.key, "fixture Authorization header was incorrect")
            if refs:
                self.assertEqual(path, "/v1/images/edits")
                message = BytesParser(policy=default).parsebytes(b"Content-Type: " + media_type.encode() + b"\r\n\r\n" + body)
                parts = list(message.iter_parts())
                images = [p.get_payload(decode=True) for p in parts if p.get_param("name", header="content-disposition") == "image[]"]
                self.assertEqual([Image.open(io.BytesIO(i)).getpixel((0, 0)) for i in images], [(255, 0, 0), (0, 0, 255)])
            else:
                self.assertEqual(path, "/v1/images/generations")
                self.assertEqual(json.loads(body), {"model": "custom-image", "prompt": "Make an image.", "quality": "high", "size": "1024x1024", "output_format": "png"})
            self.assertEqual(state["status"], "done")
            self.assertEqual(state["result"]["receipt"]["referenceCount"], 2 if refs else 0)
            self.assert_png(state, (8, 8))

    def assert_png(self, state, size):
        path = state["result"]["assetPath"]
        status, payload = self.api(f"/api/projects/{self.project}/{path}")
        self.assertEqual(status, 200)
        with Image.open(io.BytesIO(payload)) as image:
            self.assertEqual((image.format, image.size, image.getpixel((0, 0))), ("PNG", size, (0, 128, 0)))
            self.assertFalse(image.info)
        status, thumb = self.api(f"/api/thumbnails?project={self.project}&asset={path}")
        self.assertEqual(status, 200)
        self.assertGreater(len(thumb), 0)

    def test_gemini_generation_4k_skips_thought_and_preserves_order(self):
        self.configure("gemini", "/v1beta")
        self.provider.image = png("green", (4800, 3584), metadata=self.key)
        self.prepare("gemini", references=True, cloudModel="gemini-nano-banana-2.1", cloudGeminiSize="4K", cloudRatio="4:3")
        status, job = self.submit()
        self.assertEqual(status, 202)
        state = self.wait(job)
        path, _, auth, raw = self.provider.calls[-1]
        self.assertTrue(auth == self.key, "fixture Gemini key header was incorrect")
        self.assertEqual(path, "/v1beta/models/gemini-nano-banana-2.1:generateContent")
        data = json.loads(raw)
        self.assertEqual(data["generationConfig"], {"responseModalities": ["IMAGE", "TEXT"], "imageConfig": {"aspectRatio": "4:3", "imageSize": "4K"}})
        parts = data["contents"][0]["parts"]
        images = [base64.b64decode(p["inlineData"]["data"]) for p in parts[1:]]
        self.assertEqual([Image.open(io.BytesIO(i)).getpixel((0, 0)) for i in images], [(255, 0, 0), (0, 0, 255)])
        self.assert_png(state, (4800, 3584))

    def test_http_errors_cancel_and_idempotent_independent_slot(self):
        self.configure("openai")
        self.prepare("openai")
        for upstream, expected in [(401, "CLOUD_AUTH"), (429, "CLOUD_RATE_LIMIT"), (302, "CLOUD_UPSTREAM")]:
            self.provider.provider_status = upstream
            before = len(self.provider.calls)
            status, job = self.submit()
            self.assertEqual(status, 202)
            self.assertEqual(self.wait(job)["code"], expected)
            self.assertEqual(len(self.provider.calls), before + 1)
        self.provider.provider_status = 0
        self.provider.release.clear()
        self.provider.started.clear()
        self.driver.timeout = 0.2
        status, job = self.submit("one-request")
        self.assertEqual(status, 202)
        self.assertTrue(self.provider.started.wait(1))
        self.assertEqual(self.submit("one-request")[1]["id"], job["id"])
        self.assertEqual(self.submit()[0], 429)
        self.assertEqual(self.wait(job)["code"], "CLOUD_TIMEOUT")
        self.assertFalse(self.workbench.queue_manager.mock_calls)
        self.driver.timeout = 2
        status, job = self.submit()
        self.assertEqual(status, 202)
        self.api("/api/cloud/cancel", {"jobId": job["id"]})
        self.provider.release.set()
        self.assertEqual(self.wait(job)["status"], "cancelled")
        self.assertEqual(list((self.store.cloud_project(self.project) / "outputs").iterdir()), [])

    def test_visual_review_and_project_bridge_export_boundaries(self):
        for provider in ("openai", "gemini"):
            self.configure(provider)
            nodes = self.prepare(provider, references=True)
            target = {"nodeId": "red"} if provider == "openai" else {"assetPath": nodes[0]["data"]["assetPath"]}
            status, result = self.api("/api/cloud/review-image", {"provider": provider, "projectId": self.project, "requirements": "检查轮廓", **target})
            self.assertEqual((status, result["pass"], result["score"]), (200, True, 92))
            self.assertIn("[已隐藏]", result["issues"][0])
        bad = self.api("/api/cloud/review-image", {"projectId": self.project, "assetPath": "assets/../instance.json", "requirements": "检查"})
        self.assertEqual(bad[0], 400)
        _, job = self.submit()
        self.assertEqual(self.wait(job)["status"], "done")
        current = self.store.get(self.project)
        current["canvas"]["nodes"][-1]["data"]["prompt"] = self.key
        with self.assertRaisesRegex(StoreError, "只能在设置"):
            self.store.save(self.project, current, current["revision"] - 1)
        bridge = CanvasPageBridge()
        bridge.validate_cloud_values = self.service.validate_project_data
        with self.assertRaises(StoreError):
            bridge.submit({"args": {"prompt": self.key}})
        with zipfile.ZipFile(self.store.export(self.project)) as archive:
            self.assertTrue(any(name.startswith("outputs/Cloud_Image_") for name in archive.namelist()))
            for name in archive.namelist():
                self.assertNotIn(self.key.encode(), archive.read(name))
        project = self.store.cloud_project(self.project)
        for file in project.rglob("*"):
            if file.is_file():
                self.assertNotIn(self.key.encode(), file.read_bytes())

    def test_official_alias_mapping_without_external_request(self):
        self.secrets.update("openai", key=self.key)
        for version in ("2.5", "2.6"):
            model = f"gpt-image-{version}"
            self.prepare("openai", cloudModel=model)
            with patch.object(self.driver, "http", return_value={"data": [{"b64_json": base64.b64encode(png("green")).decode()}]}) as http:
                status, job = self.submit()
                self.assertEqual(status, 202)
                self.assertEqual(self.wait(job)["result"]["receipt"]["model"], model + "-sunburst")
                self.assertEqual(http.call_args.kwargs["data"]["model"], model + "-sunburst")


if __name__ == "__main__":
    unittest.main()
