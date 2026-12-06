"""Opt-in SeedVR2 registration, child dispatch, and project result publication."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import NamedTemporaryFile
import uuid

from gpu_lease import job_owner
from native_seedvr2_embedded import ENGINE_FILES, PROBE
from native_seedvr2_image import (BACKEND, DIT, MODEL, RECIPE, REQUEST, VAE,
                                  file_sha256, png_size, read_workflow, source_digest, target_size)
from native_worker_process import run_worker
from workbench_lifecycle import atomic_write_json

ENABLE = "REFMUSE_SEEDVR2_IMAGE"
LOCATIONS = tuple(f"{ENABLE}_{role}" for role in ("PYTHON", "ENGINE", "MODELS"))


def configured_seedvr2(store, queue_path):
    if os.environ.get(ENABLE) != "1":
        return None, "独立 SeedVR2 3B 未启用。"
    try:
        paths = tuple(Path(os.environ.get(key) or ".") for key in LOCATIONS)
        missing = [key for key, path in zip(LOCATIONS, paths) if not path.is_absolute()]
        if missing:
            raise ValueError("请提供本机绝对路径：" + "、".join(missing))
        python, engine, models = paths
        if not python.is_file() or not engine.is_dir() or not models.is_dir():
            raise ValueError("SeedVR2 的 Worker Python、PotionUI 或模型目录缺失或不可访问。")
        driver = Seedvr2Adapter(store, store.root.resolve(), queue_path.resolve().parent / "seedvr2-worker", *paths)
        driver.prepare()
        return driver, None
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        return None, f"独立 SeedVR2 3B 预检失败：{exc}"[:800]


def _stamp(path):
    try:
        link = path.lstat()
    except FileNotFoundError:
        return None
    try:
        stat = path.stat()
    except FileNotFoundError:
        return ("dangling", link.st_ino, link.st_mtime_ns)
    return (str(path.resolve()), link.st_ino, link.st_mtime_ns, stat.st_dev, stat.st_ino,
            stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class Seedvr2Adapter:
    backend_id = BACKEND
    recipe_id = RECIPE
    requires_gpu = True
    worker = Path(__file__).with_name("native_seedvr2_queue_worker.py")

    def __init__(self, store, project_root, scratch, python, engine, models):
        self.store, self.project_root, self.scratch = store, project_root, scratch
        self.python, self.engine, self.models = python, engine, models
        self._verified = None
        self._watched = (self.python, self.worker, *(engine / item for item in ENGINE_FILES),
                         models / "diffusion_models" / DIT[0], models / "vae" / VAE[0],
                         models / "text_encoders" / "seedvr2_pos_emb.pt", models / "text_encoders" / "pos_emb.pt")

    def _command(self, mode, *extra):
        return [str(self.python), "-I", "-B", str(self.worker), mode, str(self.engine), str(self.models),
                str(os.getpid()), *extra]

    def _stamps(self):
        return tuple(_stamp(path) for path in self._watched)

    def _scratch_is_local(self):
        return self.scratch.resolve() == self.scratch

    def prepare(self):
        if not self._scratch_is_local():
            raise ValueError("SeedVR2 暂存目录超出隔离运行时目录。")
        before = self._stamps()
        folder = self.scratch / ("probe-" + uuid.uuid4().hex)
        folder.mkdir(parents=True, exist_ok=False)
        with (folder / "worker.log").open("wb") as log:
            probe = subprocess.run(self._command("probe"), cwd=folder, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   env={**os.environ, "CUDA_VISIBLE_DEVICES": "-1", "HF_HUB_OFFLINE": "1",
                                        "TRANSFORMERS_OFFLINE": "1"}, timeout=180,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if probe.returncode:
            error = folder / "error.json"
            detail = json.loads(error.read_bytes()).get("message") if error.is_file() else None
            raise ValueError(str(detail or f"CPU 预检进程退出码 {probe.returncode}")[:700])
        if json.loads((folder / "admission.json").read_bytes()) != PROBE or self._stamps() != before:
            raise ValueError("SeedVR2 预检回执不匹配或文件已变化。")
        self._verified = before

    def capability(self):
        try:
            valid = (self._verified is not None and self.store.root.resolve() == self.project_root
                     and self._scratch_is_local() and self._stamps() == self._verified)
        except (OSError, RuntimeError):
            valid = False
        return {"model": MODEL, "preflight": bool(valid),
                "reason": None if valid else "SeedVR2 的 Worker 或模型文件已变化，预检失效。请重启工作台。"}

    def _output_folder(self, project, *, writable=False):
        path = self.store.native_output_folder(project, check_writable=True)
        if not path.resolve().is_relative_to(self.project_root):
            raise ValueError("SeedVR2 输出超出本机项目目录。")
        if writable and self.store.native_output_folder(project, writable=True) != path:
            raise ValueError("SeedVR2 隔离项目的输出目录已改变。")
        return path

    def preflight(self, job):
        read_workflow(job["workflow"])
        status = self.capability()
        if not status["preflight"]:
            raise ValueError(status["reason"])
        self._output_folder(job["projectId"])

    def run(self, job, grant, cancel, report):
        self.preflight(job)
        execution = job["executionId"]
        owner = dict(job_owner(BACKEND, job), run=execution, attempt=job["attempts"])
        if not grant or grant.owner != owner or not REQUEST.fullmatch(execution):
            raise ValueError("SeedVR2 作业与设备租约不匹配。")
        recipe = read_workflow(job["workflow"])
        source = self.store.asset_file(job["projectId"], recipe["sourceAsset"])
        folder = self.scratch / execution
        folder.mkdir(parents=True, exist_ok=False)
        request = {"owner": owner, "workflow": recipe, "source": str(source),
                   "sourceSha256": source_digest(recipe, job.get("seedvr2SourceSha256"))}
        request_file = folder / "request.json"
        atomic_write_json(request_file, request)
        command = self._command("run", file_sha256(request_file))
        if not run_worker(command, folder, grant, cancel, report, "独立 SeedVR2 3B", dict(os.environ)):
            return None
        if cancel.is_set():
            return None
        return self._publish(job, folder, request, cancel)

    def _publish(self, job, folder, request, cancel):
        recipe = request["workflow"]
        input_file = Path(request["source"])
        source_sha = request["sourceSha256"]
        if file_sha256(input_file) != source_sha:
            raise ValueError("源图在独立 SeedVR2 执行后发生变化。")
        source_size = png_size(input_file, "二采来源")
        output_size = target_size(source_size, recipe["scale"])
        staged = folder / "result.png"
        record_path = folder / "artifact.json"
        if staged.is_symlink() or record_path.is_symlink() or not staged.is_file() or not record_path.is_file():
            raise ValueError("SeedVR2 Worker 缺少可回收的 PNG 或回执。")
        digest = file_sha256(staged)
        expected = {"owner": request["owner"], "recipe": recipe, "size": output_size, "sha256": digest, "admission": PROBE}
        if json.loads(record_path.read_bytes()) != expected or png_size(staged, "二采成品") != output_size:
            raise ValueError("SeedVR2 Worker 成品的归属、尺寸、配方或 SHA-256 不匹配。")
        if cancel.is_set():
            return None
        execution = job["executionId"]
        target = self._output_folder(job["projectId"], writable=True) / f"H3_SeedVR2_Image_{execution}.png"
        temporary = None
        try:
            with staged.open("rb") as source, NamedTemporaryFile(
                    prefix=target.stem + "-", suffix=".partial", dir=target.parent, delete=False) as output:
                temporary = Path(output.name)
                shutil.copyfileobj(source, output)
            if file_sha256(temporary) != digest:
                raise ValueError("SeedVR2 临时成品与 Worker 回执 SHA-256 不匹配。")
            if cancel.is_set():
                return None
            os.link(temporary, target)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
        receipt = dict(recipe, requestId=job["requestId"], jobId=job["id"], executionId=execution,
                       sourceSha256=source_sha, sourceSize=source_size, outputSize=output_size, outputSha256=digest)
        return {"seedvr2": {"images": [{"filename": target.name, "type": "output", "subfolder": "",
                                        "nativeProjectId": job["projectId"], "assetPath": "outputs/" + target.name,
                                        "seedvr2Receipt": receipt}]}}

    def discard_published(self, job, outputs):
        """Remove only a file newly published by this attempt after late rejection."""
        file, = outputs["seedvr2"]["images"]
        path = self.store.asset_file(job["projectId"], "outputs/H3_SeedVR2_Image_" + job["executionId"] + ".png")
        if not path.resolve().is_relative_to(self.project_root):
            raise ValueError("SeedVR2 待清理成品超出隔离项目目录。")
        if file_sha256(path) != file["seedvr2Receipt"]["outputSha256"]:
            raise ValueError("待清理的成品已改动，已保留文件。")
        path.unlink()
