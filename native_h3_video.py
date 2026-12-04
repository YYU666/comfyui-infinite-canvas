"""Independent executor for the original H3 text-only, 480P/5s/Turbo graph."""
import hashlib
import json
import os
import re
import shutil
import subprocess

import uuid
from pathlib import Path

from native_worker_process import run_worker

from gpu_lease import job_owner
from project_store import StoreError
from native_h3_video_prompt import COMPAT
from workbench_lifecycle import atomic_write_json, runtime_dir

HERE = Path(__file__).resolve().parent
TEMPLATE = json.loads((HERE / "native_h3_video_recipe.json").read_bytes())
WEIGHTS = {key: (directory, TEMPLATE[node]["inputs"][field]) for key, directory, node, field in (
    ("model", "diffusion_models", "1", "unet_name"), ("text_encoder", "text_encoders", "4", "clip_name"),
    ("video_vae", "vae", "5", "vae_name"), ("audio_vae", "vae", "6", "vae_name"), ("lora", "loras", "2", "lora_name"),
)}
PROFILE_FILE = "native-h3-video.json"
WORKER = HERE / "native_h3_video_worker.py"
RECIPE_ID = "h3-fl2va-text-480p-8step-v1"
WEIGHT_BYTES = {row["path"]: row["bytes"] for row in json.loads(
    (HERE / "models/manifest.json").read_bytes())["files"]}


def video_weight_paths(models):
    return {key: models / group / name for key, (group, name) in WEIGHTS.items()}


def recipe(graph, prompt_dialect=None):
    if prompt_dialect != COMPAT:
        raise ValueError("未知 H3 视频提示词版本。")
    try:
        prompt, seed = graph["7"]["inputs"]["prompt"], graph["9"]["inputs"]["noise_seed"]
    except (TypeError, KeyError) as error:
        raise ValueError("独立 H3 文生视频配方无效。") from error
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000 or type(seed) is not int or not 0 <= seed <= 2**53-1:
        raise ValueError("视频提示词或种子无效。")
    expected = {**TEMPLATE}
    for node, key, value in (("7", "prompt", prompt), ("9", "noise_seed", seed)):
        expected[node] = {**TEMPLATE[node], "inputs": {**TEMPLATE[node]["inputs"], key: value}}
    weights = {key: value[1] for key, value in WEIGHTS.items()}
    if json.dumps(graph, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("独立视频仅支持已配置的纯文本、480P、16:9、5 秒 Turbo 八步配方。")
    return dict(prompt=prompt, seed=seed, width=832, height=480, frames=124, fps=24, steps=expected["11"]["inputs"]["steps"],
                sampler="res_multistep", scheduler=expected["11"]["inputs"]["scheduler"], shiftVideo=12, shiftAudio=3,
                weights=weights, loraStrength=expected["2"]["inputs"]["strength_model"],
                **({"promptDialect": prompt_dialect} if prompt_dialect is not None else {}))


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def worker_dependency_problems(python):
    try:
        result = subprocess.run(
            [str(python), "-I", "-B", "-X", "utf8", str(WORKER), "--probe-dependencies"],
            cwd=HERE, capture_output=True, check=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(result.stdout)
        missing, issue = data["missing"], data["importError"]
        if not isinstance(missing, list) or not all(isinstance(name, str) and name for name in missing):
            raise ValueError("invalid dependency report")
        if issue is not None and (not isinstance(issue, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", issue)):
            raise ValueError("invalid dependency issue")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return ["执行器 Python 依赖探测未通过"]
    if missing:
        return ["执行器 Python 运行依赖（" + "、".join(missing) + "）"]
    return ["执行器 Python 无法导入 " + issue] if issue else []


def missing_runtime(python, engine, models):
    required = ("src/pipelines/pipes/generator/video_minimax_h3/main.py",
                "src/pipelines/pipes/model_loader/minimax_h3/main.py")
    has_python = python.is_file()
    missing = [] if has_python else ["执行器 Python"]
    missing.extend(name for name in required if not (engine / name).is_file())
    for group, name in WEIGHTS.values():
        relative = f"{group}/{name}"
        try:
            valid = (models / relative).is_file() and (models / relative).stat().st_size == WEIGHT_BYTES[relative]
        except OSError:
            valid = False
        if not valid:
            missing.append(relative)
    # Recheck in the launcher's registration and in queue preflight before admission.
    if not missing:
        missing.extend(worker_dependency_problems(python))
    return missing


def video_configuration():
    keys = ("REFMUSE_H3_VIDEO_PYTHON", "REFMUSE_H3_VIDEO_ENGINE", "REFMUSE_H3_VIDEO_MODELS")
    if any(key in os.environ for key in keys):
        missing = [key for key in keys if not os.environ.get(key)]
        if missing:
            return None, missing
        locations = tuple(Path(os.environ[key]) for key in keys)
        if not all(path.is_absolute() for path in locations):
            return None, ["独立视频引擎配置需要绝对路径"]
    else:
        try:
            profile = json.loads((runtime_dir() / PROFILE_FILE).read_text(encoding="utf-8-sig"))
            if set(profile) != {"python", "engine", "models"}:
                raise ValueError()
            locations = tuple(Path(profile[key]) for key in ("python", "engine", "models"))
            if not all(path.is_absolute() for path in locations):
                raise ValueError()
        except FileNotFoundError:
            return None, []
        except (OSError, ValueError, TypeError):
            return None, [PROFILE_FILE + "（需要 python、engine 和 models 的本机绝对路径）"]
    return locations, missing_runtime(*locations)


class VideoAdapter:
    """Single CUDA worker. The unified scheduler owns its physical lease."""
    backend_id = "native-h3-video"
    recipe_id = RECIPE_ID
    requires_gpu = True
    worker = WORKER

    def __init__(self, store, scratch, python, engine, models):
        self.store, self.scratch = store, Path(scratch)
        self.python, self.engine, self.models = python, engine, models

    def preflight(self, job):
        settings = recipe(job["workflow"], job.get("promptDialect"))
        missing = missing_runtime(self.python, self.engine, self.models)
        if missing:
            raise ValueError("独立视频运行环境缺失或文件大小不符：" + "、".join(missing))
        try:
            self.store.video_output_folder(job["projectId"], check_writable=True)
            doc = self.store.get(job["projectId"])
        except StoreError as error:
            raise ValueError(str(error)) from error
        canvas = doc["canvas"]
        source = next((n for n in canvas["nodes"] if n["id"] == job["nodeId"] and n["type"] == "generator"), None)
        data = source["data"] if source else {}
        if (data.get("mode") != "text" or data.get("shotId") or data.get("nativeVideoRequestId") != job.get("requestId")
                or not re.fullmatch(r"[0-9a-f]{32}", str(job.get("requestId")))
                or str(data.get("prompt", "")).strip() != settings["prompt"] or data.get("seed") != settings["seed"]
                or data.get("resolution") != "480P" or data.get("ratio") != "16:9"
                or data.get("duration") not in (5, "5") or data.get("turbo") is not True
                or any(edge.get("target") == job["nodeId"] and edge.get("targetHandle") != "prompt"
                       for edge in canvas.get("edges", []))):
            raise ValueError("本次八步申请与已保存的原文生视频节点不匹配。")

    def run(self, job, grant, cancel, report):
        run = job["executionId"]
        owner = dict(job_owner(self.backend_id, job), run=run, attempt=job["attempts"])
        if not grant or grant.owner != owner or not re.fullmatch(r"[a-f0-9]{32}", run):
            raise ValueError("视频作业与已授予的设备租约不匹配。")
        settings = recipe(job["workflow"], job.get("promptDialect"))
        folder = self.scratch / run
        folder.mkdir(parents=True, exist_ok=False)
        request = {"owner": owner, "recipe": settings}
        atomic_write_json(folder / "request.json", request)
        env = dict(os.environ)
        if os.name == "nt":
            env.setdefault("REFMUSE_H3_VIDEO_HEADROOM_MIB", "5120")
        command = [str(self.python), "-I", "-B", str(self.worker), str(self.engine), str(self.models), str(os.getpid())]
        if not run_worker(command, folder, grant, cancel, report, "视频", env):
            return None
        # A closed page may reopen with the same saved project. Retain the verified
        # artifact during that interval. The GPU subprocess is already gone.
        waiting_for_project = False
        while not cancel.is_set():
            try:
                return self._publish(folder, run, request, cancel)
            except StoreError as error:
                if error.code not in {"READ_ONLY", "LOCKED"}:
                    raise
                if not waiting_for_project:
                    report("等待项目恢复可写以登记成片", 99)
                    waiting_for_project = True
                cancel.wait(.25)
        return None

    def _publish(self, folder, run, request, cancel):
        record = json.loads((folder / "artifact.json").read_bytes())
        media = record["media"]
        if (record["owner"] != request["owner"] or record["recipe"] != request["recipe"]
                or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
                or (media["width"], media["height"], media["frameCount"]) != (832, 480, 124)
                or media["fps"] != {"num": 24, "den": 1} or media["hasAudio"] is not True):
            raise ValueError("视频回执的归属、配方或音视频规格不匹配。")
        project = request["owner"]["projectId"]
        target = self.store.video_output_folder(project, writable=True) / ("H3_Video_" + run + ".mp4")
        source = folder / "result.mp4"
        if source.is_symlink() or target.is_symlink():
            raise ValueError("视频文件身份无效。")
        if not target.exists():
            temp = target.with_name(target.name + "." + uuid.uuid4().hex + ".partial")
            try:
                shutil.copyfile(source, temp)
                if sha(temp) != record["sha256"]:
                    raise ValueError("视频文件与回执摘要不匹配。")
                if cancel.is_set():
                    return None
                os.link(temp, target)
            finally:
                temp.unlink(missing_ok=True)
        if sha(target) != record["sha256"]:
            raise ValueError("项目中已有同名但摘要不同的成片。")
        source.unlink(missing_ok=True)
        result = dict(filename=target.name, type="output", subfolder="", nativeProjectId=project,
                      assetPath="outputs/" + target.name, videoReceipt=record)
        return {"save": {"videos": [result]}}
