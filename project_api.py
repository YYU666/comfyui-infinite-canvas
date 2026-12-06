from __future__ import annotations

import json
import logging
import re
import stat
import subprocess
import urllib.parse
import uuid
from pathlib import Path

from delivery_export import export_delivery
from project_domain import ProjectDomain
from project_store import ProjectStore, StoreError, default_projects_root, update_handoff


logger = logging.getLogger(__name__)


def reveal_asset_in_windows(file_path):
    """Select the validated item with Unicode Shell APIs, without command parsing."""
    import ctypes
    from ctypes import wintypes

    if not hasattr(ctypes, "WinDLL"):
        raise StoreError("REVEAL_UNAVAILABLE", "当前系统不支持 Windows 文件定位。", 503)
    ole = ctypes.WinDLL("ole32")
    shell = ctypes.WinDLL("shell32")
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole.CoInitializeEx.restype = ctypes.c_long
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.restype = None
    shell.SHParseDisplayName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD, ctypes.c_void_p]
    shell.SHParseDisplayName.restype = ctypes.c_long
    shell.SHOpenFolderAndSelectItems.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD]
    shell.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    initialized = ole.CoInitializeEx(None, 2)
    if initialized < 0 and initialized != -2147417850:  # RPC_E_CHANGED_MODE
        raise StoreError("REVEAL_FAILED", "无法初始化 Windows 文件定位服务。", 500)
    pidl = ctypes.c_void_p()
    try:
        if shell.SHParseDisplayName(str(file_path), None, ctypes.byref(pidl), 0, None) < 0:
            raise StoreError("REVEAL_FAILED", "Windows 无法解析素材位置。", 500)
        if shell.SHOpenFolderAndSelectItems(pidl, 0, None, 0) < 0:
            raise StoreError("REVEAL_FAILED", "Windows 无法打开素材所在文件夹。", 500)
    finally:
        if pidl.value:
            ole.CoTaskMemFree(pidl)
        if initialized >= 0:
            ole.CoUninitialize()


def project_asset_to_reveal(store, project_id, relative):
    """Validate the lexical path before resolving, so links cannot hide aliases."""
    if not isinstance(relative, str) or not re.fullmatch(r"assets/[a-f0-9]{64}\.[a-z0-9]+|outputs/(?:H3_Image|Qwen21_Image|H3_SeedVR2_Image)_[a-f0-9]{32}\.png", relative):
        raise StoreError("BAD_REQUEST", "素材路径无效。")
    try:
        project = store._project_path(project_id)
        candidate = project.parent / relative
        for component in (project, *project.parents, candidate.parent, candidate):
            info = component.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                raise StoreError("BAD_REQUEST", "素材定位不支持链接或重解析目录。")
        if project.stat().st_size > 32 * 1024 * 1024:
            raise StoreError("BAD_REQUEST", "项目文件无效。")
        document = json.loads(project.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("id") != project_id:
            raise StoreError("NOT_FOUND", "项目不存在或尚未打开。", 404)
        return store.asset_file(project_id, relative)
    except FileNotFoundError as error:
        raise StoreError("NOT_FOUND", "素材或项目不存在。", 404) from error
    except (OSError, ValueError) as error:
        raise StoreError("REVEAL_FAILED", "无法核对素材位置。", 400) from error


class LimitedStream:
    def __init__(self, stream, remaining):
        self.stream = stream
        self.remaining = remaining

    def read(self, size=-1):
        if self.remaining <= 0:
            return b""
        if size is None or size < 0:
            size = self.remaining
        chunk = self.stream.read(min(size, self.remaining))
        self.remaining -= len(chunk)
        return chunk


class ProjectAPI:
    def __init__(self, store):
        self.store = store
        self.domain = ProjectDomain(store)

    @staticmethod
    def _revision(handler, payload=None):
        raw = handler.headers.get("If-Match", "").strip().strip('"')
        if raw.startswith("W/"):
            raw = raw[2:].strip('"')
        raw = raw or (payload or {}).get("revision")
        try:
            revision = int(raw)
        except (TypeError, ValueError) as exc:
            raise StoreError("BAD_REQUEST", "写操作必须提供有效的 revision 或 If-Match。") from exc
        if revision < 1:
            raise StoreError("BAD_REQUEST", "revision 必须大于 0。")
        return revision

    @staticmethod
    def _error(handler, error):
        handler.send_json(error.status, {"code": error.code, "message": error.message, "details": error.details})

    def _json(self, handler, maximum=128 * 1024 * 1024):
        length = int(handler.headers.get("Content-Length", "0"))
        if length <= 0 or length > maximum:
            raise StoreError("BAD_REQUEST", "请求内容无效或过大。")
        try:
            value = json.loads(handler.rfile.read(length).decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise StoreError("BAD_REQUEST", "JSON 请求格式无效。") from exc
        if not isinstance(value, dict):
            raise StoreError("BAD_REQUEST", "JSON 请求必须是对象。")
        return value

    def handle_get(self, handler, path):
        if not path.startswith("/api/projects"):
            return False
        try:
            return self._handle_get(handler, path)
        except StoreError as error:
            self._error(handler, error)
            return True

    def _handle_get(self, handler, path):
        if path == "/api/projects":
            handler.send_json(200, {"projects": self.store.list()})
            return True
        if path == "/api/projects/trash":
            handler.send_json(200, {"projects": self.store.list_trash()})
            return True
        receipt = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/nodes/([A-Za-z0-9_-]+)/image-receipt", path)
        if receipt:
            from native_image_receipt import inspect
            handler.send_json(200, inspect(self.store, *receipt.groups()))
            return True
        match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/search", path)
        if match:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
            try:
                limit = int(query.get("limit", ["50"])[0])
            except ValueError as exc:
                raise StoreError("BAD_REQUEST", "搜索 limit 必须是整数。") from exc
            results = self.domain.search(self.store.get(match.group(1)), query.get("q", [""])[0], query.get("kind", [None])[0], limit)
            handler.send_json(200, {"results": results, "count": len(results)})
            return True
        match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)", path)
        if match:
            handler.send_json(200, self.store.get(match.group(1)))
            return True
        match = re.fullmatch(r'/api/projects/(prj_[A-Za-z0-9_-]+)/native3d-backup/([1-9][0-9]{0,8})', path)
        if match:
            handler.send_json(200, self.store.native3d_backup_fragment(match.group(1), int(match.group(2))))
            return True
        match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/(?:assets/(.+)|(outputs/(?:H3_Video_[a-f0-9]{32}\.mp4|(?:H3_Image|Qwen21_Image|H3_SeedVR2_Image)_[a-f0-9]{32}\.png)))", path)
        if match:
            relative = match.group(3) or urllib.parse.unquote(match.group(2))
            if not match.group(3) and not relative.startswith("assets/"):
                relative = f"assets/{relative}"
            file_path = self.store.asset_file(match.group(1), relative)
            status, headers, start, length = self.store.range_response(file_path, handler.headers.get("Range"))
            handler.send_response(status)
            for name, value in headers.items():
                handler.send_header(name, value)
            handler.end_headers()
            with file_path.open("rb") as source:
                source.seek(start)
                remaining = length
                while remaining:
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    remaining -= len(chunk)
            return True
        if path.startswith("/api/projects"):
            handler.send_json(404, {"code": "NOT_FOUND", "message": "项目接口不存在。", "details": {}})
            return True
        return False

    def handle_post(self, handler, path):
        if not path.startswith("/api/projects"):
            return False
        try:
            if path == "/api/projects":
                payload = self._json(handler)
                directory = payload.get("directory")
                if directory:
                    directory = Path(directory).expanduser().resolve()
                    root = self.store.root
                    if root != directory.parent:
                        raise StoreError("FORBIDDEN", "通过网页新建的项目必须位于默认项目根目录。", 403)
                document = self.store.create(payload.get("name"), payload.get("canvas"), payload.get("template", "blank"), directory)
                handler.send_json(201, document)
                return True
            if path == "/api/projects/open":
                payload = self._json(handler)
                read_only = bool(payload.get("readOnly"))
                if payload.get("path"):
                    if getattr(getattr(handler, "server", None), "standalone_preview", False) is True:
                        raise StoreError("FORBIDDEN", "独立测试版只打开其项目列表内的项目。", 403)
                    document = self.store.open_path(payload["path"], read_only=read_only)
                else:
                    document = self.store.open(payload.get("id"), read_only=read_only)
                handler.send_json(200, document)
                return True
            if path == "/api/projects/migration-backup":
                length = int(handler.headers.get("Content-Length", "0"))
                if length <= 0 or length > 8 * 1024 * 1024 * 1024:
                    raise StoreError("BAD_REQUEST", "迁移备份为空或超过大小限制。")
                backups = self.store.root / ".migration-backups"
                backups.mkdir(parents=True, exist_ok=True)
                target = backups / f"indexeddb-{uuid.uuid4().hex}.zip"
                with target.open("wb") as output:
                    source = LimitedStream(handler.rfile, length)
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                handler.send_json(201, {"path": str(target), "bytes": target.stat().st_size})
                return True
            if path == "/api/projects/import":
                if handler.headers.get("Content-Type", "").split(";")[0] in {"application/zip", "application/x-zip-compressed", "application/octet-stream"}:
                    length = int(handler.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 8 * 1024 * 1024 * 1024:
                        raise StoreError("BAD_REQUEST", "项目包为空或超过导入限制。")
                    self.store.root.mkdir(parents=True, exist_ok=True)
                    temporary = self.store.root / f".upload-{uuid.uuid4().hex}.zip"
                    try:
                        with temporary.open("wb") as output:
                            source = LimitedStream(handler.rfile, length)
                            while True:
                                chunk = source.read(1024 * 1024)
                                if not chunk:
                                    break
                                output.write(chunk)
                        document = self.store.import_zip(temporary)
                    finally:
                        temporary.unlink(missing_ok=True)
                else:
                    payload = self._json(handler)
                    document = self.store.import_zip(payload.get("path"))
                handler.send_json(201, document)
                return True
            if path == "/api/projects/restore":
                payload = self._json(handler)
                handler.send_json(200, self.store.restore(payload.get("name")))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/shots/(s[1-9][0-9]*)/takes", path)
            if match:
                payload = self._json(handler, maximum=1024 * 1024)
                handler.send_json(201, self.domain.create_take(match.group(1), match.group(2), payload, self._revision(handler, payload)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/(characters|outfits|locations|shots)", path)
            if match:
                payload = self._json(handler, maximum=1024 * 1024)
                handler.send_json(201, self.domain.create(match.group(1), match.group(2), payload, self._revision(handler, payload)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/assets/collect", path)
            if match:
                payload = self._json(handler, maximum=4096)
                dry_run = payload.get("dryRun", True) is not False
                if not dry_run and payload.get("confirm") != "DELETE_ORPHANS":
                    raise StoreError("BAD_REQUEST", "实际清理必须显式提供 confirm=DELETE_ORPHANS；请先使用 dryRun=true 预览。")
                handler.send_json(200, self.store.collect_orphans(match.group(1), dry_run=dry_run, min_age_days=payload.get("minAgeDays", 30)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/delivery-export", path)
            if match:
                payload = self._json(handler)
                take_ids = payload.get("takeIds")
                if take_ids is not None and (not isinstance(take_ids, list) or not all(isinstance(value, str) for value in take_ids)):
                    raise StoreError("BAD_REQUEST", "takeIds 必须是 Take ID 字符串数组。")
                handler.send_json(201, export_delivery(self.store, match.group(1), take_ids))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/(duplicate|export)", path)
            if match:
                if match.group(2) == "duplicate":
                    handler.send_json(201, self.store.duplicate(match.group(1)))
                else:
                    archive = self.store.export(match.group(1))
                    handler.send_json(200, {"path": str(archive), "name": archive.name, "bytes": archive.stat().st_size})
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/close", path)
            if match:
                handler.send_json(200, self.store.release(match.group(1)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/assets/reveal", path)
            if match:
                try:
                    payload = self._json(handler, maximum=4096)
                    if set(payload) != {"assetPath"}:
                        raise StoreError("BAD_REQUEST", "素材定位请求字段无效。")
                    file_path = project_asset_to_reveal(self.store, match.group(1), payload["assetPath"])
                    reveal_asset_in_windows(file_path)
                except (OSError, ValueError, AttributeError) as error:
                    raise StoreError("REVEAL_FAILED", "无法打开素材所在文件夹。", 400) from error
                handler.send_json(200, {"ok": True})
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/reveal", path)
            if match:
                project_file = self.store._project_path(match.group(1))
                subprocess.Popen(["explorer.exe", f"/select,{project_file}"], close_fds=True)
                handler.send_json(200, {"ok": True})
                return True
            handler.send_json(404, {"code": "NOT_FOUND", "message": "项目接口不存在。", "details": {}})
            return True
        except StoreError as error:
            self._error(handler, error)
            return True

    def handle_put(self, handler, path):
        if not path.startswith("/api/projects"):
            return False
        operation = "project_put"
        try:
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)", path)
            if match:
                document = self._json(handler)
                handler.send_json(200, self.store.save(match.group(1), document, self._revision(handler, document)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/metadata", path)
            if match:
                payload = self._json(handler, maximum=16384)
                handler.send_json(200, self.domain.metadata(match.group(1), payload, self._revision(handler, payload)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/handoff", path)
            if match:
                payload = self._json(handler, maximum=16384)
                revision = self._revision(handler, payload)
                changes = {key: value for key, value in payload.items() if key != "revision"}
                document = self.store.get(match.group(1))
                update_handoff(document, changes)
                handler.send_json(200, self.store.save(match.group(1), document, revision))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/shots/(s[1-9][0-9]*)/takes/(t[1-9][0-9]*)", path)
            if match:
                payload = self._json(handler, maximum=1024 * 1024)
                handler.send_json(200, self.domain.update_take(*match.groups(), payload, self._revision(handler, payload)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/(characters|outfits|locations|shots)/([cols][1-9][0-9]*)", path)
            if match:
                payload = self._json(handler, maximum=1024 * 1024)
                handler.send_json(200, self.domain.update(match.group(1), match.group(2), match.group(3), payload, self._revision(handler, payload)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/assets/(.+)", path)
            if match:
                operation = "asset_put"
                length = int(handler.headers.get("Content-Length", "0"))
                if length <= 0 or length > 2 * 1024 * 1024 * 1024:
                    raise StoreError("BAD_REQUEST", "素材为空或超过 2 GB。")
                filename = Path(urllib.parse.unquote(match.group(2))).name
                revision = self._revision(handler) if handler.headers.get("If-Match") is not None else None
                result = self.store.put_asset(match.group(1), filename, LimitedStream(handler.rfile, length), handler.headers.get("Content-Type"), expected_revision=revision)
                handler.send_json(201, result)
                return True
            handler.send_json(404, {"code": "NOT_FOUND", "message": "项目接口不存在。", "details": {}})
            return True
        except OSError as error:
            incident = uuid.uuid4().hex
            # Exception messages/filenames can contain local paths or user data.
            # Keep only diagnostic types/codes and source locations in the log.
            frames = []
            trace = error.__traceback__
            while trace:
                frames.append(f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}:{trace.tb_frame.f_code.co_name}")
                trace = trace.tb_next
            logger.error("Project PUT IO failure incident=%s operation=%s type=%s errno=%s winerror=%s frames=%s",
                         incident, operation, type(error).__name__, error.errno, getattr(error, "winerror", None), " > ".join(frames))
            handler.send_json(503, {"code": "PROJECT_IO_ERROR", "message": "项目写入遇到文件系统错误，尚未确认保存成功；请保留本页修改。",
                                    "details": {"incidentId": incident, "operation": operation}})
            return True
        except (ValueError, StoreError) as error:
            if isinstance(error, StoreError):
                self._error(handler, error)
            else:
                handler.send_json(400, {"code": "BAD_REQUEST", "message": "revision 或 Content-Length 无效。", "details": {}})
            return True

    def handle_delete(self, handler, path):
        if not path.startswith("/api/projects"):
            return False
        try:
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)", path)
            if match:
                handler.send_json(200, self.store.delete(match.group(1)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/shots/(s[1-9][0-9]*)/takes/(t[1-9][0-9]*)", path)
            if match:
                handler.send_json(200, self.domain.delete_take(*match.groups(), self._revision(handler)))
                return True
            match = re.fullmatch(r"/api/projects/(prj_[A-Za-z0-9_-]+)/(characters|outfits|locations|shots)/([cols][1-9][0-9]*)", path)
            if match:
                handler.send_json(200, self.domain.delete(match.group(1), match.group(2), match.group(3), self._revision(handler)))
                return True
            handler.send_json(404, {"code": "NOT_FOUND", "message": "项目接口不存在。", "details": {}})
            return True
        except StoreError as error:
            self._error(handler, error)
            return True
