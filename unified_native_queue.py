"""Queue substrate for the opt-in independent host. Model drivers are host-owned."""
from contextlib import nullcontext
import copy
import inspect
import json
import re
import threading
import time
import uuid

from image_benchmark_capture import Capture, benchmark_root
from gpu_lease import GpuLeases, job_owner, physical_device
from workbench_lifecycle import runtime_dir, utc_now
from workbench_queue import ACTIVE, TERMINAL, QueueManager, _public, compact_outputs
from native_seedvr2_image import (BACKEND as SEEDVR2, read_source as seedvr2_read_source,
                                  scope as seedvr2_scope, verify_delivery as seedvr2_verify_delivery)
from project_store import StoreError


EXECUTORS = ("native-h3-image", "native-h3-video", "native3d", SEEDVR2)


class UnifiedNativeQueue(QueueManager):
    """A driver declares requires_gpu, preflight(job) and run(job, grant, cancel, report).

    run returns project-owned outputs only after its work has stopped. A subprocess
    must adopt grant.worker_environment(env) before using the GPU, not claim it twice.
    """
    requires_canvas_generation = True

    def __init__(self, path=None, *, drivers=None, leases=None, device=physical_device,
                 concurrency=1, poll_interval=0.1):
        self.drivers = dict.fromkeys(EXECUTORS)
        self.unavailable = {}
        for name, driver in (drivers or {}).items():
            if name not in self.drivers:
                raise ValueError(f"未知独立执行器：{name}")
            self.drivers[name] = driver
        self.leases = leases or GpuLeases(probe_legacy_comfy=False)
        self.device = device
        self._running = {}
        self._admitting = False
        self._benchmark_root = benchmark_root(path or runtime_dir() / "unified-queue.json")
        self._closing = False
        super().__init__(path or runtime_dir() / "unified-queue.json", adapter=self.drivers,
                         concurrency=concurrency, poll_interval=poll_interval)
        recover = getattr(self.drivers["native-h3-video"], "recover_interrupted", None)
        if recover:
            for job in self.jobs:
                if job.get("backend") == "native-h3-video" and (job.get("error") or {}).get("code") == "NATIVE_INTERRUPTED":
                    recover(job, self.leases)

    def capabilities(self):
        capabilities = {name: {"registered": driver is not None,
                       **({"recipe": driver.recipe_id} if getattr(driver, "recipe_id", None) else {}),
                       "reason": None if driver is not None else self.unavailable.get(name, f"尚未接入本地执行器 {name}"),
                       **(driver.image_capabilities() if name == "native-h3-image"
                          and hasattr(driver, "image_capabilities") else {})}
                for name, driver in self.drivers.items()}
        seedvr2_status = getattr(self.drivers[SEEDVR2], "capability", None)
        if seedvr2_status:
            capabilities[SEEDVR2].update(seedvr2_status())
        video = getattr(self.drivers["native-h3-video"], "video_capabilities", None)
        if video:
            capabilities["native-h3-video"].update(video())
        return capabilities

    def gpu_allocation(self):
        try:
            return self.leases.status(self.device())
        except (OSError, RuntimeError, ValueError) as exc:
            return {"device": None, "state": "unavailable", "owner": None, "reason": str(exc)[:500]}

    def _driver(self, name):
        if not isinstance(name, str) or name not in self.drivers:
            raise ValueError("统一独立模式需要显式指定已支持的本地执行器。")
        if self.drivers[name] is None:
            raise ValueError(self.unavailable.get(name, f"尚未接入本地执行器 {name}；未入队。"))
        return self.drivers[name]

    def _job_device(self, driver, job):
        requirement = driver.requires_gpu
        needs_gpu = requirement(copy.deepcopy(job)) if callable(requirement) else requirement
        if not isinstance(needs_gpu, bool):
            raise ValueError("本地执行器未声明本次操作是否需要 GPU。")
        if needs_gpu:
            try:
                return self.device()
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"无法确认本机 GPU 设备或驱动：{exc}") from exc
        return None

    def _preflight(self, job):
        driver = self._driver(job["backend"])
        if job["backend"] == SEEDVR2:
            try:
                source = seedvr2_read_source(driver.store, job)
                job["seedvr2SourceSha256"] = source["sourceSha256"]
            except (StoreError, OSError) as exc:
                raise ValueError(f"无法核对独立二采原图：{exc}") from exc
        driver.preflight(copy.deepcopy(job))
        return self._job_device(driver, job)

    def _new_job(self, payload):
        name = payload.get("executor")
        if (payload.get("plan") is not None or not isinstance(payload.get("workflow"), dict)
                or not payload["workflow"] or not all(isinstance(payload.get(k), str) and payload[k].strip()
                                                     for k in ("projectId", "nodeId"))):
            raise ValueError("本地任务需要项目、原节点和明确的本地配方。")
        if payload.get("shotId"):
            raise ValueError("统一模式的镜头归档尚未接入，请从项目原节点提交。")
        if name == SEEDVR2:
            seedvr2_scope(payload)
        dialect = payload.get("promptDialect")
        if dialect is not None and (name != "native-h3-video" or dialect != "h3-video-v2"):
            raise ValueError("本地任务的提示词配方版本不受支持。")
        job = {**super()._new_job(payload), "backend": name, "executionId": None, "device": None,
               "requestId": self._request_id(payload), "promptDialect": dialect}
        job["device"] = self._preflight(job)
        return job

    @staticmethod
    def _request_id(payload):
        request = payload.get("requestId")
        image_request = payload.get("nativeQwenRequestId")
        if image_request is not None:
            if (payload.get("executor") != "native-h3-image" or (request is not None and request != image_request)
                    or not isinstance(image_request, str) or not re.fullmatch(r"[0-9a-f]{32}", image_request)):
                raise ValueError("已保存的图像提交标识与本次申请不匹配。")
            request = image_request
        if request is not None and (not isinstance(request, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request)):
            raise ValueError("独立提交标识无效。")
        return request

    def _matching_request(self, payload):
        if self._closing:
            raise ValueError("统一队列正在关闭，请在工作台就绪后重试。")
        client = payload.get("clientId")
        request = self._request_id(payload)
        agent = isinstance(client, str) and client.startswith("agent:")
        if request is None and not agent:
            return None
        for job in self.jobs:
            same_request = request is not None and job.get("requestId") == request
            same_agent = agent and job.get("clientId") == client
            if job.get("projectId") != payload.get("projectId") or not (same_request or same_agent):
                continue
            if job.get("cancelledBeforeAdmission"):
                raise ValueError("这次请求已取消，未进入计算队列。")
            if (job.get("backend") != payload.get("executor") or job.get("nodeId") != payload.get("nodeId")
                    or job.get("workflow") != payload.get("workflow") or job.get("requestId") != request
                    or job.get("promptDialect") != payload.get("promptDialect")
                    or payload.get("plan") is not None or payload.get("shotId")):
                raise ValueError("这个提交标识已经绑定到另一个节点或配方。")
            return _public(job)
        return None

    def enqueue(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("队列请求必须是对象。")
        with self._lock:
            existing = self._matching_request(payload)
            if existing:
                return existing
        job = self._new_job(payload)
        with self._lock:
            existing = self._matching_request(payload)
            if existing:
                return existing
            self.jobs.append(job)
            try:
                self._changed_locked("job.queued", job)
            except OSError:
                self.jobs.remove(job)
                raise
            return _public(job)

    def snapshot(self):
        snapshot = super().snapshot()
        snapshot["jobs"] = [job for job in snapshot["jobs"] if not job.get("seedvr2Archived")
                            and not job.get("cancelledBeforeAdmission")]
        return snapshot

    def clear_completed(self):
        with self._lock:
            previous = self.jobs
            archived = []
            retained = []
            removed = 0
            for job in previous:
                if job["status"] not in TERMINAL or job.get("seedvr2Archived") or job.get("cancelledBeforeAdmission"):
                    retained.append(job)
                    continue
                removed += 1
                if job.get("backend") == SEEDVR2:
                    job["seedvr2Archived"] = True
                    archived.append(job)
                    retained.append(job)
            if removed:
                self.jobs = retained
                try:
                    self._changed_locked("queue.cleared", None)
                except OSError:
                    self.jobs = previous
                    for job in archived:
                        del job["seedvr2Archived"]
                    raise
            return removed

    def seedvr2_request(self, payload, *, cancel=False):
        project, node, request = seedvr2_scope(payload)
        with self._lock:
            job = next((item for item in self.jobs if item.get("backend") == SEEDVR2
                        and item.get("projectId") == project and item.get("requestId") == request), None)
            if job is not None and job["nodeId"] != node:
                raise ValueError("二采请求已绑定另一个原节点。")
            if not cancel:
                return {"job": _public(job) if job else None}
            if job is None:
                # A cancellation may arrive while another thread is preflighting.
                # Keeping this tombstone in the same queue transaction prevents late admission.
                job = {"id": f"job_{uuid.uuid4().hex}", "backend": SEEDVR2, "projectId": project,
                       "nodeId": node, "requestId": request, "status": "cancelled", "executionId": None,
                       "stage": "提交前已取消", "finishedAt": utc_now(), "cancelledBeforeAdmission": True,
                       "seedvr2Archived": True, "deliveryCancelled": True}
                self.jobs.append(job)
                try:
                    self._changed_locked("job.cancelled", job)
                except OSError:
                    self.jobs.remove(job)
                    raise
                return {"job": _public(job)}
            if not job.get("deliveryCancelled"):
                job["deliveryCancelled"] = True
                try:
                    if job["status"] in TERMINAL:
                        self._changed_locked("job.cancel_requested", job)
                    else:
                        self.cancel(job["id"])
                except OSError:
                    # The worker may already have stopped. Require persisted
                    # delivery suppression before acknowledging a retry.
                    job.pop("deliveryCancelled", None)
                    raise
            return {"job": _public(job)}

    def cancel_video_request(self, payload):
        project, node, request = (payload.get(key) for key in ("projectId", "nodeId", "requestId"))
        if (not all(isinstance(value, str) and 0 < len(value) <= 200 for value in (project, node))
                or not isinstance(request, str) or not re.fullmatch(r"[a-f0-9]{32}", request)):
            raise ValueError("视频取消需要原项目、节点和提交标识。")
        with self._lock:
            job = next((item for item in self.jobs if item.get("projectId") == project
                        and item.get("requestId") == request), None)
            if job is not None:
                if job["backend"] != "native-h3-video" or job["nodeId"] != node:
                    raise ValueError("视频请求已绑定到其他执行器或节点。")
                return self.cancel(job["id"])
            job = {"id": f"job_{uuid.uuid4().hex}", "backend": "native-h3-video", "projectId": project,
                   "nodeId": node, "requestId": request, "status": "cancelled",
                   "stage": "提交前已取消", "finishedAt": utc_now(), "cancelledBeforeAdmission": True}
            self.jobs.append(job)
            try:
                self._persist_locked()
            except OSError:
                self.jobs.remove(job)
                raise
            return _public(job)

    def _restore_job(self, job):
        if job.get("status") in ACTIVE:
            job.update(status="error", stage="中断任务待核对", finishedAt=utc_now(),
                       error={"code": "NATIVE_INTERRUPTED", "message": "保留原执行标识；未重新提交。"})
        elif job.get("status") == "queued" and self.drivers.get(job.get("backend")) is None:
            job["stage"] = "等待原执行器恢复"

    def retry(self, job_id):
        with self._lock:
            job = self._find_locked(job_id)
            if job.get("backend") == SEEDVR2:
                raise ValueError("请从原图片高清节点确认或发起新的请求。")
            if job.get("cancelledBeforeAdmission"):
                raise ValueError("请从原视频节点发起新的生成请求。")
            if job["status"] not in {"error", "cancelled"}:
                raise ValueError("只能重试失败或已取消的本地作业。")
            snapshot = copy.deepcopy(job)
        device = self._preflight(snapshot)
        with self._lock:
            job = self._find_locked(job_id)
            if self._closing or job != snapshot:
                raise ValueError("作业状态已改变，未再次入队。")
            job.update(queueVersion=job.get("queueVersion", 0) + 1, status="queued", stage="后台队列等待中", executionId=None, leaseOwner=None, device=device,
                       cancelRequested=False, waitingForGpu=False, gpuHolder=None, startedAt=None, finishedAt=None, progress=0, error=None)
            if self._benchmark_root and job["backend"] == "native-h3-image":
                job["benchmarkQueuedAt"] = utc_now()
            self._changed_locked("job.retry", job)
            return _public(job)

    def cancel(self, job_id):
        with self._lock:
            job = self._find_locked(job_id)
            if job["status"] in TERMINAL:
                return _public(job)
            job["cancelRequested"] = True
            if job_id in self._running:
                self._running[job_id][1].set()
                job["stage"] = "正在取消本地作业"
                self._changed_locked("job.cancel_requested", job)
            else:
                job.update(status="cancelled", stage="已取消", finishedAt=utc_now(), waitingForGpu=False, gpuHolder=None)
                self._changed_locked("job.cancelled", job)
                capture = self._image_benchmark(job)
                if capture:
                    capture.finish(job)
            return _public(job)

    def _image_benchmark(self, job):
        if self._benchmark_root and job["backend"] == "native-h3-image":
            return Capture(job, self._benchmark_root)
        return None

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                waiting = sorted((j for j in self.jobs if j["status"] == "queued"),
                                 key=lambda j: -j["priority"])
            for job in waiting:
                with self._lock:
                    if self.paused or self._stop.is_set() or self._closing:
                        break
                    if job["status"] != "queued" or self.drivers.get(job.get("backend")) is None:
                        continue
                    if len(self._running) >= self.concurrency:
                        for _, _, grant in self._running.values():
                            if grant is not None and grant.device == job.get("device"):
                                self._waiting(job, grant.owner)
                                break
                        else:
                            if job.get("waitingForGpu"):
                                job.update(stage="后台队列等待中", waitingForGpu=False, gpuHolder=None)
                                self._changed_locked("job.waiting", job)
                        continue
                    self._admitting = True
                    snapshot = copy.deepcopy(job)
                try:
                    self._dispatch(job, snapshot)
                finally:
                    with self._lock:
                        self._admitting = False
            self._stop.wait(self.poll_interval)

    def _waiting(self, job, holder):
        if not job.get("waitingForGpu") or job.get("gpuHolder") != holder:
            job.update(stage="等待显卡租约", waitingForGpu=True, gpuHolder=holder)
            self._changed_locked("job.waiting", job)

    def _dispatch(self, job, snapshot):
        # This scheduler is the only dispatcher. Cancellation, pause and retry may
        # interleave while a driver or an on-disk lease is being checked.
        def current():
            return (job["status"] == "queued" and job.get("queueVersion") == snapshot.get("queueVersion")
                    and not self.paused and not self._closing and not self._stop.is_set()
                    and len(self._running) < self.concurrency)

        grant = None
        try:
            run_id = uuid.uuid4().hex
            driver = self._driver(snapshot["backend"])
            before_lease = snapshot["backend"] in {SEEDVR2, "native-h3-video"}
            if before_lease:
                driver.preflight(snapshot)
            device = self._job_device(driver, snapshot)
            if device != snapshot.get("device"):
                raise ValueError("设备与提交时不一致，请核对执行器后重试。")
            if device:
                owner = {**job_owner(snapshot["backend"], snapshot), "run": run_id, "attempt": snapshot["attempts"] + 1}
                grant, holder = self.leases.claim(device, owner, probe_legacy_comfy=False)
                if grant is None:
                    with self._lock:
                        if current():
                            self._waiting(job, holder)
                    return
                self._release_other_gpu_drivers(snapshot["backend"], device)
            if not before_lease:
                driver.preflight(snapshot)
            with self._lock:
                if not current():
                    return
                job.update(status="running", stage="本地执行中", startedAt=utc_now(), executionId=run_id,
                           leaseOwner=grant.owner if grant else None, attempts=job["attempts"] + 1,
                           waitingForGpu=False, gpuHolder=None)
                self._changed_locked("job.running", job)
                cancel = threading.Event()
                thread = threading.Thread(target=self._execute, args=(job, grant, cancel), daemon=True)
                self._running[job["id"]] = thread, cancel, grant
                thread.start()
                grant = None  # The execution thread now owns release.
        except Exception as exc:
            with self._lock:
                if current() or (job.get("executionId") == run_id and job["status"] == "running"):
                    self._running.pop(job["id"], None)
                    self._fail(job, exc)
                    capture = self._image_benchmark(job)
                    if capture:
                        capture.finish(job)
        finally:
            if grant is not None:
                grant.release()

    def _fail(self, job, exc):
        job.update(status="error", stage="本地执行失败", finishedAt=utc_now(), waitingForGpu=False,
                   gpuHolder=None, error={"code": "NATIVE_EXECUTION_FAILED", "message": str(exc)[:1000]})
        self._changed_locked("job.error", job)

    def _execute(self, job, grant, cancel):
        execution = job["executionId"]

        def report(stage, percent):
            with self._lock:
                if not cancel.is_set() and job["status"] == "running" and job.get("executionId") == execution:
                    job.update(stage=str(stage)[:160], progress=max(job["progress"], min(99, int(percent))))
                    self._changed_locked("job.progress", job)
        failure = release_failure = None
        outputs = None
        driver = self.drivers[job["backend"]]
        capture = self._image_benchmark(job)
        try:
            with capture.activate() if capture else nullcontext():
                outputs = driver.run(copy.deepcopy(job), grant, cancel, report)
            if not cancel.is_set():
                if job["backend"] == SEEDVR2:
                    seedvr2_verify_delivery(driver.store, job, outputs)
                if not compact_outputs(outputs, native_project=job["projectId"],
                                       native3d_job=job["id"] if job["backend"] == "native3d" else None):
                    raise ValueError("本地执行器没有返回项目内的结果记录。")
                # Fail the attempt before assigning outputs if its receipt cannot be persisted.
                json.dumps(outputs, allow_nan=False)
        except BaseException as exc:
            failure = exc
            if not isinstance(exc, Exception):
                raise
        finally:
            try:
                if (grant is not None and not grant.release()
                        and not self.leases.reconcile_worker_release(grant.device, grant.owner, token=grant.token)):
                    raise RuntimeError("执行器未释放已移交给子进程的 GPU 租约；保留占用。")
            except Exception as exc:
                release_failure = exc
            with self._lock:
                self._running.pop(job["id"], None)
                if job["backend"] in {SEEDVR2, "native-h3-video"} and outputs and (failure or release_failure or cancel.is_set()):
                    discard = getattr(driver, "discard_published", None)
                    if discard:
                        try:
                            discard(job, outputs)
                        except (OSError, ValueError, StoreError) as exc:
                            failure = RuntimeError(f"{failure or '结果未交付'}；清理成品失败：{exc}")
                if release_failure is not None:
                    self._fail(job, release_failure)
                elif failure is not None and not cancel.is_set():
                    self._fail(job, failure)
                elif cancel.is_set():
                    job.update(status="cancelled", stage="已取消", finishedAt=utc_now())
                    self._changed_locked("job.cancelled", job)
                else:
                    job.update(status="done", stage="生成完成", progress=100, finishedAt=utc_now(),
                               outputs=copy.deepcopy(outputs), history={"outputs": copy.deepcopy(outputs)})
                    self._changed_locked("job.done", job)
                if capture:
                    capture.finish(job)

    def _release_other_gpu_drivers(self, active_backend, device):
        for name, driver in self.drivers.items():
            if name == active_backend or driver is None:
                continue
            release_fn = getattr(driver, "release_gpu_resources", None)
            if callable(release_fn):
                release_fn(reason=f"preempted_by:{active_backend}", device=device)

    def _release_all_gpu_drivers(self, reason="queue_shutdown", *, timeout=None):
        for driver in self.drivers.values():
            if driver is None:
                continue
            release_fn = getattr(driver, "release_gpu_resources", None)
            if callable(release_fn):
                try:
                    kwargs = {"reason": reason}
                    if timeout is not None:
                        try:
                            sig = inspect.signature(release_fn)
                            params = sig.parameters
                            if "timeout" in params or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                            ):
                                kwargs["timeout"] = max(0.1, float(timeout))
                        except (TypeError, ValueError):
                            pass
                    release_fn(**kwargs)
                except Exception:
                    pass

    def begin_shutdown(self):
        with self._lock:
            if self._admitting or self._running or any(job["status"] == "queued" for job in self.jobs):
                return False
            self._closing = True
        self._release_all_gpu_drivers("queue_begin_shutdown")
        return True

    def stop(self, timeout=5):
        budget = max(0.05, float(timeout))
        deadline = time.monotonic() + budget
        with self._lock:
            self._stop.set()
            active = list(self._running.values())
            for _, cancel, _ in active:
                cancel.set()
        super().stop(max(0.05, deadline - time.monotonic()))
        timed_out_threads = []
        for thread, _, _ in active:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(remaining)
            if thread.is_alive():
                timed_out_threads.append(thread)
        release_reason = "queue_stop_timeout" if timed_out_threads else "queue_stop"
        driver_timeout = max(0.2, min(budget, max(0.2, deadline - time.monotonic())))
        self._release_all_gpu_drivers(release_reason, timeout=driver_timeout)
        if timed_out_threads:
            grace_deadline = time.monotonic() + min(0.5, budget)
            for thread in timed_out_threads:
                remaining = max(0.0, grace_deadline - time.monotonic())
                if remaining > 0:
                    thread.join(remaining)
