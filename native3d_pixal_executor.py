"""Pixal3D six-view executor and readback for the standalone unified queue."""
import copy
import json
import re
import threading
from pathlib import Path

from gpu_lease import job_owner
from native3d_jobs import Native3DJobs
import native3d_pixal_unified as pixal
from project_store import StoreError
from workbench_lifecycle import atomic_write_json


class PixalExecutor:
    backend_id = "native3d"

    def __init__(self, root, store):
        self.root = Path(root)
        self._store = store
        self.pixal_worker_path = Path(__file__).with_name("native3d_pixal_worker.py")
        self.readiness = self._worker(self.root / "capabilities")

    @property
    def store(self):
        return self._store

    @store.setter
    def store(self, store):
        self._store = store
        self.readiness.store = store

    def _worker(self, root):
        return Native3DJobs(root, self.store, config_path=self.root.parent / "native3d-config.json",
                            engine_path=self.pixal_worker_path, autostart=False)

    def requires_gpu(self, job):
        return True

    def capabilities(self, project=None):
        spec = pixal.capability(self.readiness, project)
        if not self.pixal_worker_path.is_file():
            spec.update(ready=False, reason="缺少本地 Pixal3D 执行入口。")
        spec.update(operation=pixal.OPERATION, title="Pixal3D · 校准六视角（实验）")
        return dict(operations={pixal.OPERATION: spec}, adapters=[spec])

    def _input(self, job):
        if job["workflow"].get("operation") != pixal.OPERATION:
            raise ValueError("独立测试版当前仅接入 Pixal3D 校准六视角图生 3D。")
        if not self.pixal_worker_path.is_file():
            raise ValueError("缺少本地 Pixal3D 执行入口。")
        try:
            return pixal.bound_input(self.readiness, self.store, job)
        except (StoreError, OSError) as exc:
            raise ValueError(str(exc)) from exc

    def preflight(self, job):
        self._input(job)

    def run(self, job, grant, cancel, report):
        if cancel.is_set():
            return {}
        attempt = job.get("executionId")
        if not isinstance(attempt, str) or not re.fullmatch("[a-f0-9]{32}", attempt):
            raise ValueError("缺少统一队列执行标识。")
        if not grant or grant.owner != dict(job_owner(self.backend_id, job), run=attempt, attempt=job["attempts"]):
            raise ValueError("Pixal3D 作业与统一租约归属不符。")
        source, params, runtime, calibration = self._input(job)
        directory = self.root / attempt
        directory.mkdir(parents=True, exist_ok=False)
        worker = self._worker(directory)
        worker.unified_grant = grant
        accepted = pixal.stage(worker, self.store, job, source, params, runtime, calibration)
        worker_id = accepted["id"]
        finished = threading.Event()

        def supervise():
            previous = None
            while not finished.wait(0.2):
                if cancel.is_set():
                    (directory / worker_id / "cancel.requested").touch()
                    return
                state = worker.get(worker_id)
                current = state["stage"], int(state["progress"] * 100)
                if current != previous and state["status"] in ("queued", "running"):
                    report(*current)
                    previous = current

        monitor = threading.Thread(target=supervise, daemon=True)
        monitor.start()
        try:
            worker._run(worker.jobs[worker_id])  # The unified queue owns the only lease.
        finally:
            try:
                grant.wait_for_worker_exit(lambda: report("等待 Pixal3D 子进程退出并归还显卡", 0))
            finally:
                finished.set()
                monitor.join()
                worker.close()
        if cancel.is_set():
            return {}
        receipt = worker.get(worker_id)
        if receipt["status"] != "succeeded" or not receipt.get("result"):
            raise ValueError(receipt.get("error") or "Pixal3D 计算未完成。")
        result = receipt["result"]
        self._input(job)  # Recheck the saved graph before exposing any files.
        files = {f["name"]: f for f in result["files"]}
        pixal.verify_result(result, source, files)
        if cancel.is_set():
            return {}
        atomic_write_json(directory / "delivery.json", dict(
            worker=worker_id, job=job["id"], project=job["projectId"], run=attempt,
            node=job["nodeId"], request=job["requestId"], result=result,
        ))
        return {"native3d": {"files": [
            dict(filename=f["name"], native3dJob=job["id"], projectId=job["projectId"])
            for f in files.values()
        ]}}

    def delivery(self, job):
        run = job.get("executionId") or ""
        if job["status"] != "done" or not re.fullmatch("[a-f0-9]{32}", run):
            raise StoreError("NOT_FOUND", "Pixal3D 结果尚未完成。", 404)
        archive = self.root / run / "delivery.json"
        if archive.is_symlink() or not archive.is_file() or archive.stat().st_size > 4 * 1024**2:
            raise StoreError("NOT_FOUND", "找不到已完成的 Pixal3D 回执。", 404)
        try:
            receipt = json.loads(archive.read_bytes())
            expected = (job["id"], job["projectId"], job["nodeId"], job["requestId"], run)
            if tuple(receipt[k] for k in ("job", "project", "node", "request", "run")) != expected:
                raise ValueError("Wrong receipt identity")
            if not re.fullmatch("n3d_[a-f0-9]{32}", receipt["worker"]):
                raise ValueError("Wrong worker identity")
        except (TypeError, KeyError, ValueError, OSError) as exc:
            raise StoreError("IDENTITY_CHANGED", "Pixal3D 回执归属与原提交不符。", 409) from exc
        return receipt


class PixalReadback:
    """Read-only projection onto the existing visible 3D node's result contract."""

    def __init__(self, driver, queue):
        self.driver, self.queue = driver, queue

    @property
    def store(self):
        return self.driver.store

    def capabilities(self, project=None):
        return self.driver.capabilities(project)

    def _row(self, job_id):
        with self.queue._lock:
            row = next((copy.deepcopy(r) for r in self.queue.jobs if r["id"] == job_id and self._pixal(r)), None)
        if not row:
            raise StoreError("NOT_FOUND", "找不到本地 Pixal3D 作业。已保存的项目模型仍可查看。", 404)
        return row

    @staticmethod
    def _pixal(row):
        return row.get("backend") == "native3d" and row.get("workflow", {}).get("operation") == pixal.OPERATION

    def _view(self, row, include_result=True):
        workflow = row["workflow"]
        source_path = workflow["sourceAssetPath"]
        view = {k: row[k] for k in ("id", "nodeId", "projectId", "stage", "error")}
        view.update(opId=row["requestId"], operation=pixal.OPERATION, parameters=workflow["parameters"],
                    source=dict(assetPath=source_path, sha256=pixal.ASSET.fullmatch(source_path)[1],
                                viewAssetPaths=workflow["viewAssetPaths"]),
                    progress=row["progress"] / 100,
                    status={"done": "succeeded", "error": "failed"}.get(row["status"], row["status"]))
        if row["status"] == "done" and include_result:
            result = self.driver.delivery(row)["result"]
            for f in result["files"]:
                f["url"] = "/api/native3d/jobs/" + row["id"] + "/files/" + f["name"]
            view["result"] = result
        return view

    def get(self, job_id):
        return self._view(self._row(job_id))

    def list(self, project):
        with self.queue._lock:
            return [self._view(r, False) for r in self.queue.jobs if r["projectId"] == project and self._pixal(r)]

    def output_file(self, job_id, name):
        receipt = self.driver.delivery(self._row(job_id))
        folder = self.driver.root / receipt["run"] / receipt["worker"] / "output"
        if name not in ("model.glb", "proxy.glb") or not any(f["name"] == name for f in receipt["result"]["files"]):
            raise StoreError("NOT_FOUND", "文件不属于此 Pixal3D 作业。", 404)
        path = folder / name
        if path.is_symlink() or not path.is_file() or path.resolve().parent != folder.resolve():
            raise StoreError("NOT_FOUND", "Pixal3D 产物文件不可用。", 404)
        return path
