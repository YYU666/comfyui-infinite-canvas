"""Deliver bounded canvas commands to an already-open page; never launch a browser."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid

from project_store import StoreError

TOOLS = frozenset({"canvas_native3d_sync_task", "canvas_native3d_retry_lod", "canvas_native3d_repair_lod", "canvas_native3d_create_resolution", "canvas_native3d_next_step", "canvas_native3d_retry_stage", "canvas_native3d_diagnostic_preview", "canvas_link_native3d_process", "canvas_link_native3d_diagnostic", "canvas_native3d_uv_preview", "canvas_recover_native3d", "canvas_native3d_capabilities", "canvas_native3d_stage", "canvas_move_nodes", "canvas_retry_save", "canvas_get_state", "canvas_create_node", "canvas_update_node", "canvas_connect_nodes",
                   "canvas_generate_node", "canvas_retry_generation", "canvas_delete_node", "canvas_focus_node", "canvas_tidy", "canvas_import_asset", "canvas_download_video",
                   "canvas_create_project", "canvas_open_project", "canvas_inspect_node", "canvas_open_reference_library",
                   "canvas_create_extension", "canvas_wait_for_node", "canvas_cancel_node", "canvas_cancel_video",
                   "canvas_image_compact", "canvas_publish_extension", "canvas_get_extension_publish_status",
                   "canvas_start_video_analysis", "canvas_get_video_analysis", "canvas_cancel_video_analysis",
                   "canvas_set_video_presentation", "canvas_set_motion_canvas_preview", "canvas_native3d_plan_review", "canvas_native3d_plan_confirm", "canvas_native3d_viewer_close", "canvas_native3d_create_resolution", "canvas_native3d_capabilities"})
LAUNCHER_TOOLS = frozenset({"canvas_get_state", "canvas_create_project", "canvas_open_project"})
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,100}")
# A page-bridge wait holds the single command slot (heartbeats still run). Cap it
# so a long read cannot stall later commands for the tool's 25 minute maximum.
PAGE_BRIDGE_WAIT_MS = 20000


class CanvasPageBridge:
    def __init__(self, *, now=time.monotonic, ttl=15, capacity=512):
        self.epoch = uuid.uuid4().hex
        self.now, self.ttl, self.capacity = now, ttl, capacity
        self.sessions, self.commands = {}, {}
        self.lock = threading.RLock()

    @staticmethod
    def _id(payload, key):
        value = payload.get(key)
        if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
            raise StoreError("BAD_REQUEST", f"Invalid {key}.")
        return value

    def _epoch(self, payload):
        if payload.get("epoch") != self.epoch:
            raise StoreError("CANVAS_EPOCH_CHANGED", "工作台已重启，请重新读取当前页面；旧命令不会重放。", 409)

    def _expire(self):
        for key, session in list(self.sessions.items()):
            if self.now() - session["seen"] > self.ttl:
                del self.sessions[key]
        for command in self.commands.values():
            if command["status"] in {"queued", "dispatched"} and command["sessionId"] not in self.sessions:
                command["status"] = "expired" if command["status"] == "queued" else "unknown"

    def current(self, project_id=None):
        with self.lock:
            self._expire()
            pages = [page for page in self.sessions.values() if page["visible"] and (
                page["projectId"] == project_id if project_id else page["projectId"] != "legacy"
            )]
            if not pages:
                raise StoreError("NO_VISIBLE_CANVAS", "没有连接到目标画布。请确认对应项目页已打开且可写；切换到其他窗口后可继续操作。", 409)
            if len(pages) != 1:
                raise StoreError("AMBIGUOUS_CANVAS", "多个画布匹配。不同项目请指定 projectId；同一项目请只保留一个可写页面。", 409)
            page = pages[0]
            return {"epoch": self.epoch, "sessionId": page["sessionId"], "projectId": page["projectId"]}

    def heartbeat(self, payload):
        with self.lock:
            session_id, project_id = self._id(payload, "sessionId"), self._id(payload, "projectId")
            if (project_id not in ("launcher", "legacy") and not project_id.startswith("prj_")) or not isinstance(payload.get("visible"), bool) or not isinstance(payload.get("busy", False), bool):
                raise StoreError("BAD_REQUEST", "Invalid canvas heartbeat.")
            self._expire()
            previous = self.sessions.get(session_id)
            if previous and previous["projectId"] != project_id:
                raise StoreError("CANVAS_SESSION_CHANGED", "页面已切换项目，请使用新的页面会话。", 409)
            if session_id not in self.sessions and len(self.sessions) >= 32:
                raise StoreError("CANVAS_CAPACITY", "页面会话数量已达上限。", 429)
            self.sessions[session_id] = {"sessionId": session_id, "projectId": project_id, "visible": payload["visible"], "seen": self.now()}
            response = {"epoch": self.epoch, "command": None}
            try:
                active = self.current(project_id)
            except StoreError:
                return response
            if payload.get("busy") or active["sessionId"] != session_id:
                return response
            for command in self.commands.values():
                if command["status"] == "queued" and command["sessionId"] == session_id:
                    command["status"] = "dispatched"  # Never redeliver, including a lost HTTP response.
                    response["command"] = {key: command[key] for key in ("opId", "epoch", "sessionId", "projectId", "tool", "args")}
                    break
            return response

    def submit(self, payload):
        with self.lock:
            self._epoch(payload)
            op_id = self._id(payload, "opId")
            session_id, project_id = self._id(payload, "sessionId"), self._id(payload, "projectId")
            tool, args = payload.get("tool"), payload.get("args", {})
            if not isinstance(tool, str) or tool not in TOOLS or not isinstance(args, dict):
                raise StoreError("BAD_REQUEST", "Unsupported canvas tool or arguments.")
            if tool in {"canvas_native3d_capabilities", "canvas_native3d_viewer_close"} and args:
                raise StoreError("BAD_REQUEST", "Native3D query/viewer close takes no arguments.")
            if project_id == "legacy":
                raise StoreError("NO_VISIBLE_CANVAS", "简易模式仅供人工操作，Agent 生成需要打开项目画布。", 409)
            if project_id == "launcher" and tool not in LAUNCHER_TOOLS:
                raise StoreError("BAD_REQUEST", "请先在当前页面打开项目，再操作画布节点。")
            if tool == "canvas_generate_node" and args.get("wait", False) is not False:
                raise StoreError("BAD_REQUEST", "当前页通道只提交生成（wait:false），请用 canvas_get_state 或完成事件查询结果。")
            if tool == "canvas_wait_for_node":
                args = self._bounded_wait_args(args)
            if tool == "canvas_cancel_video" and (set(args) != {"nodeId", "jobId"}
                    or not isinstance(args.get("nodeId"), str) or not IDENTIFIER.fullmatch(args["nodeId"])
                    or not isinstance(args.get("jobId"), str) or not re.fullmatch(r"(?:ved|vry|vck|vwp|vrp)_[a-f0-9]{32}", args["jobId"])):
                raise StoreError("BAD_REQUEST", "必须提供节点和要取消的视频作业 ID。")
            if tool == "canvas_image_compact":
                ids = args.get("nodeIds")
                if (set(args) - {"nodeIds", "dryRun"} or not isinstance(ids, list) or not 1 <= len(ids) <= 100
                        or any(not isinstance(node_id, str) or not IDENTIFIER.fullmatch(node_id) for node_id in ids)
                        or type(args.get("dryRun", True)) is not bool):
                    raise StoreError("BAD_REQUEST", "Image compact accepts 1–100 safe nodeIds and optional boolean dryRun only.")
                args = {"nodeIds": list(ids), "dryRun": args.get("dryRun", True)}
            if tool in {"canvas_publish_extension", "canvas_get_extension_publish_status"}:
                publishing = tool == "canvas_publish_extension"
                expected = {"requestId", "digest", "packageId", "version"} if publishing else {"requestId"}
                if set(args) - ({"mode"} if publishing else set()) != expected:
                    raise StoreError("BAD_REQUEST", "Invalid publication request fields.")
                self._id(args, "requestId")
                if publishing:
                    if (not isinstance(args["digest"], str) or not re.fullmatch(r"[a-f0-9]{64}", args["digest"])
                            or not isinstance(args["packageId"], str) or len(args["packageId"]) > 128
                            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*", args["packageId"])
                            or not isinstance(args["version"], str) or len(args["version"]) > 128
                            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?", args["version"])
                            or not isinstance(args.get("mode", "update"), str) or args.get("mode", "update") not in ("update", "publish")):
                        raise StoreError("BAD_REQUEST", "Invalid publication package identity.")
                    args = {**args, "mode": args.get("mode", "update")}
            if tool == "canvas_native3d_retry_stage" and (set(args) != {"nodeId"} or not isinstance(args.get("nodeId"), str) or not IDENTIFIER.fullmatch(args["nodeId"])):
                raise StoreError("BAD_REQUEST", "Stage retry accepts only a nodeId.")
            identity = {"sessionId": session_id, "projectId": project_id, "tool": tool, "args": args}
            encoded = json.dumps(identity, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
            settings = args.get("settings")
            edit_document = settings.get("editDocument") if isinstance(settings, dict) else None
            has_presentation = tool == "canvas_set_video_presentation" or (
                tool == "canvas_update_node" and isinstance(edit_document, dict) and "presentation" in edit_document
            )
            if len(encoded) > (128 * 1024 if has_presentation else 32 * 1024):
                raise StoreError("BAD_REQUEST", "画布命令过大。")
            fingerprint = hashlib.sha256(encoded).hexdigest()
            existing = self.commands.get(op_id)
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise StoreError("CANVAS_OP_CONFLICT", "同一 opId 已用于不同命令。", 409)
                return self.get(op_id)
            active = self.current(project_id)
            if active["sessionId"] != session_id:
                raise StoreError("CANVAS_SESSION_CHANGED", "目标页面已失效，请重新读取当前画布。", 409)
            if len(self.commands) >= self.capacity:
                raise StoreError("CANVAS_CAPACITY", "当前页命令记录已满；不会删除去重记录或重放生成。", 429)
            self.commands[op_id] = {**identity, "opId": op_id, "epoch": self.epoch, "fingerprint": fingerprint, "status": "queued"}
            return self.get(op_id)

    def assert_generation_page(self, proof, project_id, node_id, request_id, *, tool="canvas_generate_node"):
        """Caller holds lock through queue admission so release and enqueue are ordered."""
        if not isinstance(proof, dict):
            raise StoreError("VISIBLE_CANVAS_REQUIRED", "生成需要当前可写画布的提交记录。", 409)
        self._epoch(proof)
        session_id = self._id(proof, "sessionId")
        if self.current(project_id)["sessionId"] != session_id:
            raise StoreError("CANVAS_SESSION_CHANGED", "准备生成的页面已经失效。", 409)
        if "opId" in proof:
            op_id = self._id(proof, "opId")
            command = self.commands.get(op_id)
            if (request_id != op_id or not command or command["status"] != "dispatched"
                    or command["tool"] != tool or command["projectId"] != project_id
                    or command["sessionId"] != session_id or command["args"].get("nodeId") != node_id):
                raise StoreError("CANVAS_OP_CONFLICT", "生成命令与当前页面记录不符。", 409)

    def complete(self, payload):
        with self.lock:
            self._epoch(payload)
            op_id = self._id(payload, "opId")
            command = self.commands.get(op_id)
            if not command:
                raise StoreError("NOT_FOUND", "Canvas command not found.", 404)
            if any(payload.get(key) != command[key] for key in ("sessionId", "projectId")):
                raise StoreError("CANVAS_SESSION_CHANGED", "结果不属于派发页面。", 409)
            result = payload.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
                raise StoreError("BAD_REQUEST", "Invalid canvas result.")
            if len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")) > 131072:
                result = {"ok": False, "error": "结果过大；请按 nodeId 读取。命令已执行，不会重放。"}
            if command["status"] == "done":
                if result != command["result"]:
                    raise StoreError("CANVAS_OP_CONFLICT", "结果已登记，不能覆盖。", 409)
            elif command["status"] not in {"dispatched", "unknown"}:
                raise StoreError("BAD_REQUEST", "Command was not dispatched.")
            else:
                command.update(status="done", result=result)
            return self.get(op_id)

    def get(self, op_id):
        with self.lock:
            self._expire()
            command = self.commands.get(op_id)
            if not command:
                raise StoreError("NOT_FOUND", "Canvas command not found.", 404)
            return {key: command[key] for key in ("opId", "epoch", "sessionId", "projectId", "status", "result") if key in command}

    @staticmethod
    def _bounded_wait_args(args):
        """Copy args and force a short timeout. Omitted timeout becomes the cap, not 5 minutes."""
        timeout = args.get("timeoutMs", PAGE_BRIDGE_WAIT_MS)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1000 or timeout > PAGE_BRIDGE_WAIT_MS:
            raise StoreError("BAD_REQUEST", f"当前页通道的 canvas_wait_for_node 等待时间须在 1000–{PAGE_BRIDGE_WAIT_MS} 毫秒之间，避免占住页面命令。未结束时页面返回 pending，不会重新提交。")
        job_id = args.get("jobId")
        if "jobId" in args and (not isinstance(job_id, str) or not re.fullmatch(r"(?:n3d|job|ved|vry|vck|vwp|vrp)_[a-f0-9]{32}", job_id)):
            raise StoreError("BAD_REQUEST", "Invalid jobId.")
        bounded = dict(args)
        bounded["timeoutMs"] = timeout
        return bounded

    def release(self, payload):
        with self.lock:
            session_id = self._id(payload, "sessionId")
            self.sessions.pop(session_id, None)
            self._expire()
            return {"released": True}
