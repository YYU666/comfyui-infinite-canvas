"""Loopback HTTP routes and execution slots for cloud image requests."""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import threading
import uuid

from cloud_provider_secrets import CloudCancellation, CloudError, environment_keys, redact
from native_cloud_image import IDENTIFIER, invalid, check_text
from project_store import StoreError


ACTIVE_CLOUD_STATES = {"queued", "running"}


def strict_local_request(handler):
    headers, port = handler.headers, handler.server.server_port
    host = rf"(?:localhost|127\.0\.0\.1):{port}"
    hosts, origins = headers.get_all("Host", []), headers.get_all("Origin", [])
    return (len(hosts) == 1 and re.fullmatch(host, hosts[0], re.I) is not None
            and (not origins or [origin.lower() for origin in origins] == ["http://" + hosts[0].lower()]))


class CloudJobs:
    """In-memory HTTP jobs owned by the current server and independent of ComfyUI."""

    def __init__(self, driver, slots=2):
        self.driver = driver
        self.slots = slots
        self.jobs = {}
        self.lock = threading.Lock()

    def busy(self):
        with self.lock:
            return any(row[0]["status"] in ACTIVE_CLOUD_STATES for row in self.jobs.values())

    def submit(self, project_id, node_id, request_id):
        with self.lock:
            active = 0
            for state, owner, _ in self.jobs.values():
                if owner == (project_id, node_id, request_id):
                    return dict(state)
                if state["status"] in ACTIVE_CLOUD_STATES:
                    if owner[:2] == (project_id, node_id):
                        raise CloudError("CLOUD_BUSY", "此节点已有云端图片任务。", 429)
                    active += 1
            if active >= self.slots:
                raise CloudError("CLOUD_BUSY", "云端图片任务繁忙，请稍后重试。", 429)
            workflow = self.driver.workflow(project_id, node_id)
            self.driver.preflight({"workflow": workflow, "projectId": project_id, "nodeId": node_id, "requestId": request_id})
            if len(self.jobs) >= 256:
                oldest = next(key for key, row in self.jobs.items() if row[0]["status"] not in ACTIVE_CLOUD_STATES)
                del self.jobs[oldest]
            job_id = uuid.uuid4().hex
            cancel = CloudCancellation()
            state = {"id": job_id, "status": "queued", "stage": "等待启动云端任务", "progress": 0}
            self.jobs[job_id] = (state, (project_id, node_id, request_id), cancel)
            try:
                threading.Thread(target=self._run, args=(state, project_id, workflow, cancel), daemon=True).start()
            except RuntimeError:
                del self.jobs[job_id]
                raise
            return dict(state)

    def _run(self, state, project_id, workflow, cancel):
        with self.lock:
            if state["status"] != "queued":
                return
            state.update(status="running", stage="正在准备云端图片")
        published = False

        def report(stage, progress):
            with self.lock:
                if not cancel.is_set():
                    state.update(stage=stage, progress=progress)

        def publish(source, target):
            nonlocal published
            with self.lock:
                if cancel.is_set():
                    return False
                os.replace(source, target)
                published = True
                return True

        try:
            result = self.driver.run({"id": state["id"], "projectId": project_id, "workflow": workflow}, cancel, report, publish)
            finished = {"status": "done", "stage": "云端图片已保存", "progress": 100, "result": result}
        except CloudError as error:
            finished = {"status": "error", "stage": "云端图片未完成", "code": error.code, "error": str(error)}
        except Exception:
            finished = {"status": "error", "stage": "云端图片未完成", "code": "CLOUD_INTERNAL", "error": "云服务操作未完成。"}
        with self.lock:
            if cancel.is_set() and not published:
                finished = {"status": "cancelled", "stage": "已取消", "progress": 0}
            state.update(finished)

    def state(self, job_id, *, cancel=False):
        with self.lock:
            if job_id not in self.jobs:
                raise CloudError("CLOUD_JOB_MISSING", "云端任务已不存在，请重新提交。", 404)
            state, _, signal = self.jobs[job_id]
            if cancel and state["status"] == "queued":
                state.update(status="cancelled", stage="已取消", progress=0)
            elif cancel and state["status"] == "running":
                signal.set()
                state["stage"] = "正在取消云端任务"
            return dict(state)


class CloudAPI:
    def __init__(self, credentials, driver):
        self.credentials, self.driver = credentials, driver
        self.browser_token = secrets.token_urlsafe(32)
        self.review_slots = threading.BoundedSemaphore(2)
        self.jobs = CloudJobs(driver)

    def validate_project_data(self, document):
        try:
            keys = self.credentials.keys()
        except CloudError:
            keys = environment_keys()
        serialized = json.dumps(document, ensure_ascii=False)
        if redact(serialized, {json.dumps(key)[1:-1] for key in keys}) != serialized:
            raise StoreError("CLOUD_CREDENTIAL_IN_PROJECT", "云服务凭据只能在设置中输入。")

    def authorized(self, handler):
        supplied = handler.headers.get_all("X-H3-Token", [])
        return len(supplied) == 1 and supplied[0].isascii() and any(
            hmac.compare_digest(supplied[0], token) for token in (handler.server.token, self.browser_token))

    def authorize(self, handler, *, browser_session=False):
        if not strict_local_request(handler):
            handler.send_json(403, {"code": "CLOUD_ORIGIN", "message": "云服务接口仅允许本机地址和来源。"})
            return False
        if browser_session:
            allowed = handler.headers.get_all("Sec-Fetch-Site") == ["same-origin"]
        else:
            allowed = self.authorized(handler)
        if not allowed:
            handler.send_json(401, {"code": "UNAUTHORIZED", "message": "云服务接口需要有效的本地访问令牌。"})
        return allowed

    @staticmethod
    def _payload(handler):
        try:
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError()
            body = json.loads(handler.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError()
            return body
        except (ValueError, RecursionError):
            raise invalid() from None

    def _test(self, provider):
        key, base = self.credentials.credentials(provider)
        suffix = "/v1/models" if provider == "openai" else "/v1beta/models"
        response = self.driver.http(base, suffix, provider, key, timeout=12, limit=2 * 1024 * 1024)
        if not isinstance(response, dict) or not isinstance(response.get("data" if provider == "openai" else "models"), list):
            raise CloudError("CLOUD_RESULT", "云服务没有返回可验证的模型列表。", 502)
        return {"ok": True, **self.credentials.public()[provider]}

    def _post(self, handler, path):
        payload = self._payload(handler)
        if path in {"/api/cloud/job", "/api/cloud/cancel"}:
            if set(payload) != {"jobId"}:
                raise invalid()
            return 200, self.jobs.state(check_text(payload["jobId"], 32, pattern=IDENTIFIER), cancel=path.endswith("/cancel"))
        if path == "/api/cloud/review-image":
            if not self.review_slots.acquire(blocking=False):
                raise CloudError("CLOUD_BUSY", "云端审图任务繁忙，请稍后重试。", 429)
            try:
                return 200, self.driver.review(payload)
            finally:
                self.review_slots.release()
        if path == "/api/cloud/generate-image":
            if set(payload) != {"projectId", "nodeId", "requestId"}:
                raise invalid()
            request = check_text(payload["requestId"], 100, pattern=IDENTIFIER)
            project_id, node_id = payload["projectId"], payload["nodeId"]
            return 202, self.jobs.submit(project_id, node_id, request)
        allowed = {"provider", "apiKey", "baseUrl"} if path.endswith("/save") else {"provider"}
        if "provider" not in payload or set(payload) - allowed:
            raise invalid()
        provider = payload["provider"]
        if path.endswith("/test"):
            return 200, self._test(provider)
        if path.endswith("/clear"):
            return 200, self.credentials.update(provider, clear=True)
        if ((not {"apiKey", "baseUrl"} & payload.keys())
                or any(not isinstance(payload[field], str) for field in ("apiKey", "baseUrl") if field in payload)):
            raise invalid()
        return 200, self.credentials.update(provider, key=payload.get("apiKey"), base=payload.get("baseUrl"))

    def handle(self, handler, method, path):
        if path not in ROUTES.get(method, ()):
            return False
        browser_session = path == "/api/cloud/session"
        if not self.authorize(handler, browser_session=browser_session):
            return True
        try:
            if browser_session:
                result = (200, {"token": self.browser_token})
            elif method == "GET":
                result = (200, self.credentials.public())
            else:
                result = self._post(handler, path)
            handler.send_json(*result)
        except CloudError as error:
            handler.send_json(error.status, {"code": error.code, "message": str(error)})
        except (TypeError, ValueError):
            handler.send_json(400, {"code": "CLOUD_INPUT", "message": "云服务请求参数无效。"})
        except Exception:
            # The exception can contain request or response data from a provider.
            handler.send_json(500, {"code": "CLOUD_INTERNAL", "message": "云服务操作未完成。"})
        return True


ROUTES = {
    "GET": {"/api/cloud/session", "/api/cloud/settings"},
    "POST": {"/api/cloud/settings/save", "/api/cloud/settings/clear", "/api/cloud/settings/test",
             "/api/cloud/generate-image", "/api/cloud/job", "/api/cloud/cancel", "/api/cloud/review-image"},
}
