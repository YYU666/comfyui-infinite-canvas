"""Local H3 and Pika video recipes for the unified device queue."""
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
import native_h3_pika as pika
from native_pih3_admission import RECIPE as PI_H3_RECIPE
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
MANIFEST = json.loads((HERE / "models/manifest.json").read_bytes())["files"]
WEIGHT_BYTES = {row["path"]: row["bytes"] for row in MANIFEST}
MODEL_DIGESTS = {row["path"]: row.get("sha256") for row in MANIFEST}
ENGINE_DIGESTS = {
    "src/pipelines/pipes/generator/video_minimax_h3/main.py": "07b67000ed9359ee6a3c0d6e4551538a212354bbb2e9cfbce367e6a4b2f7e343",
    "src/pipelines/pipes/model_loader/minimax_h3/main.py": "0f941e03964e901901c07b0b5523b59680db3518ddf3181458f505ec702bf976",
}


def video_weight_paths(models, plan=None):
    names = plan["weights"] if plan else {}
    return {key: models / group / names.get(key, name) for key, (group, name) in WEIGHTS.items()}


def recipe(graph, prompt_dialect=None):
    if prompt_dialect != COMPAT:
        raise ValueError("未知 H3 视频提示词版本。")
    if "nativeVideoRecipe" in graph:
        from native_pih3_admission import plan
        prompt, seed = graph.get("prompt"), graph.get("seed")
        validate_prompt(prompt, seed)
        if graph["nativeVideoRecipe"] == PI_H3_RECIPE:
            return plan(graph)
        return {**pika.parse(graph, {key: value[1] for key, value in WEIGHTS.items()}),
                "promptDialect": prompt_dialect}
    try:
        prompt, seed = graph["7"]["inputs"]["prompt"], graph["9"]["inputs"]["noise_seed"]
    except (TypeError, KeyError) as error:
        raise ValueError("独立 H3 文生视频配方无效。") from error
    validate_prompt(prompt, seed)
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


def validate_prompt(prompt, seed):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000 or type(seed) is not int or not 0 <= seed <= 2**53-1:
        raise ValueError("视频提示词或种子无效。")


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


def missing_runtime(python, engine, models, recipe_id=None, *, verify=False, check_dependencies=True):
    if recipe_id == PI_H3_RECIPE:
        from native_pih3_admission import missing as missing_pi
        return missing_pi(python, models, verify=verify)
    has_python = python.is_file()
    missing = [] if has_python else [str(python)]
    for name, expected in ENGINE_DIGESTS.items():
        path = engine / name
        try:
            if not path.is_file() or (recipe_id in pika.RECIPES and
                    hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != expected):
                missing.append(str(path))
        except OSError:
            missing.append(str(path))
    paths = video_weight_paths(models)
    adapter = pika.ADAPTERS.get(recipe_id)
    if adapter:
        paths["lora"] = paths["lora"].with_name(adapter[0])
    if recipe_id == pika.MOTION:
        paths["model"] = paths["model"].with_name("minimax_h3_ref2va_pruned_int8_convrot.safetensors")
    for key, path in paths.items():
        relative = path.relative_to(models).as_posix()
        expected_size = pika.SIZE if adapter and key == "lora" else WEIGHT_BYTES[relative]
        try:
            valid = path.is_file() and path.stat().st_size == expected_size
            if valid and verify:
                digest = adapter[1] if adapter and key == "lora" else MODEL_DIGESTS.get(relative)
                valid = bool(digest) and pika.verified_digest(path) == digest
        except (OSError, ValueError):
            valid = False
        if not valid:
            missing.append(f"{path}（需要 {expected_size} 字节及正确版本）")
    # Recheck in the launcher's registration and in queue preflight before admission.
    if not missing and check_dependencies:
        missing.extend(f"{python}（{problem}）" for problem in worker_dependency_problems(python))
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
            return None, [str(runtime_dir() / PROFILE_FILE)]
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

    def video_capabilities(self):
        recipes = {}
        dependencies = None
        for name in (RECIPE_ID, *pika.RECIPES, PI_H3_RECIPE):
            problems = missing_runtime(self.python, self.engine, self.models, name, check_dependencies=False)
            if not problems:
                if dependencies is None:
                    dependencies = [f"{self.python}（{problem}）" for problem in worker_dependency_problems(self.python)]
                problems = dependencies
            recipes[name] = {"ready": not problems, "reason": "；".join(problems) if problems else None}
        registered = any(status["ready"] for status in recipes.values())
        return {"recipes": recipes, "registered": registered,
                "reason": None if registered else recipes[RECIPE_ID]["reason"]}

    def recover_interrupted(self, job, leases):
        run = job.get("executionId")
        owner = job.get("leaseOwner")
        if (not isinstance(run, str) or not re.fullmatch(r"[a-f0-9]{32}", run)
                or not owner or owner.get("run") != run or not job.get("device")):
            return
        if not leases.reconcile_worker_release(job["device"], owner):
            return
        folder = self.scratch / run
        if folder.is_dir() and not folder.is_symlink():
            self._clean_attempt(folder)

    def preflight(self, job):
        settings = recipe(job["workflow"], job.get("promptDialect"))
        recipe_id = settings.get("recipeId")
        self._check_runtime(recipe_id, verify=recipe_id == PI_H3_RECIPE)
        revision = self._check_project(job, settings)
        self._check_runtime(recipe_id, verify=True, check_dependencies=False)
        try:
            current = self.store.get(job["projectId"])
        except StoreError as error:
            raise ValueError(str(error)) from error
        if current["revision"] != revision:
            self._check_project(job, settings)

    def _check_runtime(self, recipe_id, **kwargs):
        missing = missing_runtime(self.python, self.engine, self.models, recipe_id, **kwargs)
        if missing:
            raise ValueError("独立视频运行环境缺失或文件大小不符：" + "、".join(missing))

    def _check_project(self, job, settings):
        try:
            self.store.video_output_folder(job["projectId"], check_writable=True)
            doc = self.store.get(job["projectId"])
        except StoreError as error:
            raise ValueError(str(error)) from error
        canvas = doc["canvas"]
        source = next((n for n in canvas["nodes"] if n["id"] == job["nodeId"] and n["type"] == "generator"), None)
        data = source["data"] if source else {}
        mode = settings.get("mode", "text")
        current_edges = [edge for edge in canvas.get("edges", [])
                         if edge.get("target") == job["nodeId"] and edge.get("targetHandle") != "prompt"]
        if (data.get("mode") != mode or data.get("shotId") or data.get("nativeVideoRequestId") != job.get("requestId")
                or not re.fullmatch(r"[0-9a-f]{32}", str(job.get("requestId")))
                or str(data.get("prompt", "")).strip() != settings["prompt"] or data.get("seed") != settings["seed"]
                or data.get("resolution") != "480P" or data.get("ratio") != settings.get("ratio", "16:9")
                or data.get("duration") not in (5, "5") or data.get("turbo") is not (mode == "text")
                or data.get("nativeVideoRecipe", RECIPE_ID) != settings.get("recipeId", RECIPE_ID)
                or len(current_edges) != len(settings.get("inputs", {}))):
            raise ValueError("本次视频申请与已保存的生成节点不匹配。")
        slot = "first" if mode == "frames" else "references"
        for kind, binding in settings.get("inputs", {}).items():
            media = next((node for node in canvas["nodes"] if node["type"] == "media"
                          and node["id"] == binding["sourceNodeId"]), None)
            if (not media or media["data"].get("kind") != kind or media["data"].get("assetPath") != binding["assetPath"]
                    or sum(edge.get("source") == media["id"] and edge.get("targetHandle") == slot for edge in current_edges) != 1):
                raise ValueError(f"已保存画布缺少对应的 {kind} 素材连线。")
            try:
                path = self.store.asset_file(job["projectId"], binding["assetPath"])
            except StoreError as error:
                raise ValueError(f"无法读取素材 {binding['assetPath']}：{error}") from error
            try:
                pika.check_media(path, kind, binding["sha256"])
            except (OSError, ValueError, RuntimeError) as error:
                raise ValueError(f"无法校验素材 {path}：{error}") from error
        return doc["revision"]

    def run(self, job, grant, cancel, report):
        run = job["executionId"]
        owner = dict(job_owner(self.backend_id, job), run=run, attempt=job["attempts"])
        if not grant or grant.owner != owner or not re.fullmatch(r"[a-f0-9]{32}", run):
            raise ValueError("视频作业与已授予的设备租约不匹配。")
        settings = recipe(job["workflow"], job.get("promptDialect"))
        folder = self.scratch / run
        folder.mkdir(parents=True, exist_ok=False)
        try:
            return self._run_attempt(job, grant, cancel, report, folder, owner, settings)
        finally:
            self._clean_attempt(folder)

    @staticmethod
    def _clean_attempt(folder):
        for path in folder.iterdir():
            if path.name in {"worker.log", "stage-events.jsonl", "error.json", "artifact.json"}:
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)

    def _run_attempt(self, job, grant, cancel, report, folder, owner, settings):
        run = owner["run"]
        if settings.get("recipeId") == pika.MOTION:
            doc = self.store.get(job["projectId"])
            settings = {**settings, "sourcePrompt": settings["prompt"],
                        "prompt": pika.reference_prompt(settings, doc["canvas"])}
        pika.stage_inputs(self.store, job["projectId"], settings, folder, cancel)
        if cancel.is_set():
            return None
        request = {"owner": owner, "recipe": settings}
        atomic_write_json(folder / "request.json", request)
        env = dict(os.environ)
        if os.name == "nt":
            env.setdefault("REFMUSE_H3_VIDEO_HEADROOM_MIB", "5120")
        command = [str(self.python), "-I", "-B", "-X", "utf8", str(self.worker), str(self.engine), str(self.models), str(os.getpid())]
        if not run_worker(command, folder, grant, cancel, report, "视频", env):
            return None
        if not grant.release() and not grant.manager.reconcile_worker_release(grant.device, grant.owner, token=grant.token):
            raise RuntimeError("视频进程结束后显卡租约仍未归还。")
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

    def discard_published(self, job, outputs):
        run = job["executionId"]
        record, = outputs["save"]["videos"]
        target = self.store.video_output_folder(job["projectId"]) / ("H3_Video_" + run + ".mp4")
        digest = record["videoReceipt"]["sha256"]
        if target.is_file() and not target.is_symlink() and sha(target) == digest:
            target.unlink()

    def _publish(self, folder, run, request, cancel):
        record = json.loads((folder / "artifact.json").read_bytes())
        media = record["media"]
        plan = request["recipe"]
        if (record["owner"] != request["owner"] or record["recipe"] != plan
                or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
                or (media["width"], media["height"], media["frameCount"]) != (plan["width"], plan["height"], plan["frames"])
                or media["fps"] != {"num": 24, "den": 1} or media["hasAudio"] is not True):
            raise ValueError("视频回执的归属、配方或音视频规格不匹配。")
        if plan.get("recipeId") in pika.RECIPES:
            applications = record.get("flexAdapterApplication")
            if not applications or any(type(row.get("matched")) is not int or row["matched"] < 1 for row in applications):
                raise ValueError("视频回执缺少本次 Pika 适配器的命中记录。")
        if plan.get("recipeId") == pika.MOTION and not re.fullmatch(
                r"SHA256=[a-f0-9]{64}", record.get("audioPacketDigest", "")):
            raise ValueError("视频回执缺少原曲的压缩音频摘要。")
        project = request["owner"]["projectId"]
        target = self.store.video_output_folder(project, writable=True) / ("H3_Video_" + run + ".mp4")
        source = folder / "result.mp4"
        if source.is_symlink() or target.is_symlink():
            raise ValueError("视频文件身份无效。")
        if target.exists():
            if sha(target) != record["sha256"]:
                raise ValueError("项目中已有同名但摘要不同的成片。")
        else:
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
        result = dict(filename=target.name, type="output", subfolder="", nativeProjectId=project,
                      assetPath="outputs/" + target.name, videoReceipt=record)
        return {"save": {"videos": [result]}}
