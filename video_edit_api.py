"""HTTP adapter for video edit jobs; the launcher applies its host/origin/token guard first."""
from __future__ import annotations

import json
import re

from project_store import StoreError
from video_openmotion import OpenMotionBridge

PREFIX = "/api/video-edit/"


def _send_jpeg(handler, body):
    handler.send_response(200)
    handler.send_header("Content-Type", "image/jpeg")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class VideoEditAPI:
    def __init__(self, jobs):
        self.jobs = jobs
        self.openmotion = OpenMotionBridge(jobs)

    @staticmethod
    def _json(handler, maximum=64 * 1024):
        try:
            length = int(handler.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise StoreError("BAD_REQUEST", "Content-Length 无效。") from error
        if length <= 0 or length > maximum:
            raise StoreError("BAD_REQUEST", "请求为空或过大。")
        try:
            value = json.loads(handler.rfile.read(length).decode("utf-8"), parse_constant=lambda name: (_ for _ in ()).throw(ValueError(name)))
        except (UnicodeError, ValueError) as error:
            raise StoreError("BAD_REQUEST", "JSON 请求格式无效。") from error
        if not isinstance(value, dict):
            raise StoreError("BAD_REQUEST", "JSON 请求必须是对象。")
        return value

    @staticmethod
    def _error(handler, error):
        handler.send_json(error.status, {"code": error.code, "message": error.message, "details": error.details})

    def handle_get(self, handler, path):
        if not path.startswith(PREFIX):
            return False
        try:
            if match := re.fullmatch(r"/api/video-edit/jobs/(ved_[a-f0-9]{32})/preview", path):
                _send_jpeg(handler, self.jobs.preview_jpeg(match[1]))
            elif match := re.fullmatch(r"/api/video-edit/jobs/(ved_[a-f0-9]{32})", path):
                handler.send_json(200, self.jobs.get(match[1]))
            else:
                handler.send_json(404, {"code": "NOT_FOUND", "message": "接口不存在。", "details": {}})
        except StoreError as error:
            self._error(handler, error)
        return True

    def handle_post(self, handler, path):
        if not path.startswith(PREFIX):
            return False
        try:
            if path == "/api/video-edit/probe":
                handler.send_json(200, self.jobs.probe_asset(self._json(handler, 4096)))
            elif path == "/api/video-edit/auto-cut":
                payload = self._json(handler, 4096)
                if getattr(getattr(handler, "server", None), "standalone_preview", False) and payload.get("mode") == "transcript":
                    raise StoreError("PREVIEW_UNAVAILABLE", "独立测试版仅支持 CPU 黑场和静音检测。", 409)
                handler.send_json(201, self.jobs.submit_auto_cut(payload))
            elif path == "/api/video-edit/jobs":
                handler.send_json(201, self.jobs.submit(self._json(handler, 128 * 1024)))
            elif match := re.fullmatch(r"/api/video-edit/openmotion/(create|link|inspect|render|import)", path):
                handler.send_json(200, self.openmotion.handle(match[1], self._json(handler, 4096)))
            elif match := re.fullmatch(r"/api/video-edit/jobs/(ved_[a-f0-9]{32})/cancel", path):
                payload = self._json(handler, 4096)
                if set(payload) != {"projectId"}:
                    raise StoreError("BAD_REQUEST", "cancel 只接受 projectId。")
                handler.send_json(200, self.jobs.cancel(match[1], payload["projectId"]))
            elif match := re.fullmatch(r"/api/video-edit/jobs/(ved_[a-f0-9]{32})/commit", path):
                handler.send_json(201, self.jobs.commit(match[1], self._json(handler, 4096)))
            else:
                handler.send_json(404, {"code": "NOT_FOUND", "message": "接口不存在。", "details": {}})
        except StoreError as error:
            self._error(handler, error)
        return True
