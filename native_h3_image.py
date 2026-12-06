"""Project and queue adapter for the original independent image worker."""
import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

from PIL import Image

import native_image_receipt
import native_krea_turbo as krea
from image_benchmark_capture import cached_sha256, current as benchmark_capture, stat_key, timed_parent
from gpu_lease import job_owner
from native_image_daemon import NativeImageDaemonClient, persistent_worker_enabled
from native_worker_process import run_worker
from native_qwen_recipe import ENCODER, NATIVE_PROFILE, REALISM, STANDARD, VAE, WEIGHT_BYTES, read_recipe, reference_size
from native_qwen_paint_mask import composite_paint_mask, saved_paint_mask, validate_mask
from project_store import StoreError
from workbench_lifecycle import atomic_write_json

CONFIG = ("REFMUSE_H3_IMAGE_PYTHON", "REFMUSE_H3_IMAGE_ENGINE", "REFMUSE_H3_IMAGE_MODELS")


def configured_native_image(store, scratch, *, comfy_enabled, native3d_only, env=None):
    env = os.environ if env is None else env
    qwen_enabled = env.get("REFMUSE_QWEN_IMAGE") == "1"
    krea_enabled = env.get("REFMUSE_KREA2_TURBO") == "1"
    if comfy_enabled or native3d_only or not (qwen_enabled or krea_enabled):
        return None
    return NativeImageAdapter(store, *(env.get(key) for key in CONFIG), scratch,
                              text_root=env.get("REFMUSE_H3_IMAGE_TEXT_ENCODERS"),
                              qwen_enabled=qwen_enabled,
                              krea_models=env.get("REFMUSE_KREA2_TURBO_MODELS", "") if krea_enabled else None,
                              krea_proof=env.get("REFMUSE_KREA2_TURBO_PROOF"))


def saved_references(canvas, node, project):
    # The built-in editor orders explicitly ranked nodes first, then legacy slots.
    order = node["data"].get("qwenReferenceOrder")
    if not isinstance(order, list):
        order = []
    by_id = {item["id"]: item for item in canvas["nodes"]}
    slots = ("guide", "identity", "references")
    refs = []
    for edge in canvas.get("edges", []):
        if edge.get("target") != node["id"]:
            continue
        slot = edge.get("targetHandle")
        if slot in ("prompt", "mask"):
            continue
        source = by_id.get(edge.get("source"))
        if slot not in slots or not source:
            raise ValueError("独立 Qwen 不支持此参考连线或遮罩。")
        data = source["data"]
        if not (source["type"] == "paint" or source["type"] == "media" and data.get("kind") == "image"):
            raise ValueError("Qwen 参考必须是项目中的图片。")
        index = order.index(source["id"]) if source["id"] in order else len(order)
        prefix = f"/api/projects/{project}/"
        asset = data.get("assetPath")
        if not asset and str(data.get("url", "")).startswith(prefix):
            asset = data["url"][len(prefix):]
        refs.append((index, slots.index(slot), source["id"], asset))
    return [(entry[2], entry[3]) for entry in sorted(refs, key=lambda item: item[:2])]


class NativeImageAdapter:
    backend_id = "native-h3-image"
    recipe_id = "qwen21-standard-edit-40-v1"
    requires_gpu = True
    worker = Path(__file__).with_name("native_h3_worker.py")

    def __init__(self, store, worker_python, engine_root, models_root, scratch, *, text_root=None,
                 qwen_enabled=True, krea_models=None, krea_proof=None):
        self.store = store
        self.python, self.engine, self.models, self.text_root = (
            Path(value) if value and Path(value).is_absolute() else None
            for value in (worker_python, engine_root, models_root, text_root))
        self.invalid_text_root = bool(text_root and not self.text_root)
        self.scratch = Path(scratch)
        self.qwen_enabled = qwen_enabled
        self.krea = krea.Admission(krea_models, krea_proof, self.engine, self.python) if krea_models is not None else None
        self._daemon = NativeImageDaemonClient(self.scratch / "daemon")

    def release_gpu_resources(self, *, reason="explicit", device=None, shutdown=True, timeout=5.0):
        """Release or shut down any resident image worker before another GPU executor runs.

        When `device` is specified, only release a resident daemon pinned to that device
        so multi-GPU environments do not preempt workers on unrelated devices.
        """
        if device is not None:
            active_device = self._daemon.device
            if not self._daemon.is_alive():
                return False
            if active_device is not None and str(active_device).lower() != str(device).lower():
                return False
        if shutdown:
            self._daemon.shutdown(timeout=timeout, reason=reason)
            return True
        return bool(self._daemon.release(timeout=timeout))

    def image_capabilities(self):
        missing = self.missing() if self.qwen_enabled else ["未启用独立 Qwen 标准版"]
        return {"standard": {"ready": not missing, "missing": missing},
                **({"kreaTurbo": self.krea.capability()} if self.krea is not None else {})}

    def read_workflow(self, workflow):
        if krea.KEY in workflow:
            if self.krea is None:
                raise ValueError("未启用独立官方 Krea 2 Turbo。")
            return krea.read_workflow(workflow)
        if not self.qwen_enabled:
            raise ValueError("未启用独立 Qwen 标准版。")
        return read_recipe(workflow)

    def weights(self):
        if self.models is None:
            return {name: None for name in WEIGHT_BYTES}
        encoder = self.models / "text_encoders" / ENCODER
        if not encoder.is_file() and self.text_root:
            encoder = self.text_root / ENCODER
        return {
            STANDARD: self.models / "diffusion_models" / STANDARD,
            ENCODER: encoder,
            VAE: self.models / "vae" / VAE,
            REALISM: self.models / "loras" / REALISM,
        }

    def missing(self, *, realism=False):
        missing = []
        if not self.python or not self.python.is_file():
            missing.append(CONFIG[0])
        for entry in ("src/platform/runtime/native/engine.py", "src/pipelines/pipes/model_loader/qwen_image21/qwen_image21_clip.py"):
            if not self.engine or not (self.engine / entry).is_file():
                missing.append(CONFIG[1] + "/" + entry)
        if not self.models:
            missing.append(CONFIG[2])
        if self.invalid_text_root:
            missing.append("REFMUSE_H3_IMAGE_TEXT_ENCODERS（需要绝对路径）")
        for name, path in self.weights().items():
            if name == REALISM and not realism:
                continue
            try:
                matches = path is not None and path.is_file() and path.stat().st_size == WEIGHT_BYTES[name]
            except OSError:
                matches = False
            if not matches:
                missing.append(f"{name}（需要 {WEIGHT_BYTES[name]} 字节）")
        return missing

    def preflight(self, job):
        options = self.read_workflow(job["workflow"])
        official = options.get("imageFamily") == krea.MODEL
        if official:
            self.krea.requested()
        else:
            missing = self.missing(realism=bool(options["loraStrength"]))
            if missing:
                raise ValueError("独立 Qwen 缺少配置或文件大小不符：" + "、".join(missing))
        try:
            self.store.native_output_folder(job["projectId"], check_writable=True)
            doc = self.store.get(job["projectId"])["canvas"]
            node = next((n for n in doc["nodes"] if n["id"] == job["nodeId"] and n["type"] == "generator"), None)
            data = node["data"] if node else {}
            if official:
                krea.validate_saved_node(job, doc, data, options)
                return
            marker = {"id": job.get("requestId"), "seed": options["seed"], "resolution": options["resolution"],
                      "references": options["referenceAssets"], "prompt": options["prompt"], "loraStrength": options["loraStrength"]}
            profile = options.get("qwenNativeProfile")
            if profile:
                marker["qwenNativeProfile"] = profile
            if options.get("maskAsset"):
                marker["maskAsset"] = options["maskAsset"]
            speed_mode = options.get("qwenSpeedMode") or "standard"
            if speed_mode != "standard":
                marker["qwenSpeedMode"] = speed_mode
            node_speed_mode = data.get("qwenSpeedMode") or "standard"
            if (not re.fullmatch(r"[a-f0-9]{32}", str(marker["id"])) or data.get("nativeQwenRun") != marker
                    or data.get("mode") != "qwenEdit" or data.get("qwenModel", "standard") != "standard"
                    or data.get("qwenNativeProfile") != profile
                    or node_speed_mode not in ("standard", "fast") or node_speed_mode != speed_mode
                    or data.get("qwenCacheDevice", "auto") != "auto" or data.get("qwenSteps", 40) not in (40, "40")
                    or data.get("shotId") or data.get("qwenMaskCrop") or data.get("qwenSourceCrop")):
                raise ValueError("已保存的原节点、参考缓存或 40 步标准版配方与申请不符。")
            references = saved_references(doc, node, job["projectId"])
            mask_asset = saved_paint_mask(doc, node, references)
            if mask_asset != options.get("maskAsset"):
                raise ValueError("已保存的局部遮罩与本次申请不符。")
            ids = [ref_id for ref_id, _ in references]
            if len(set(ids)) != len(ids):
                raise ValueError("参考图片重复，请移除重复连线。")
            prompt = str(data.get("prompt", "")).strip()
            if not prompt or any(bad in prompt for bad in ("【无效的图片引用】", "【已断开的图片引用】")):
                raise ValueError("提示词为空或引用无效，请先修改原节点。")
            def binding(match):
                from urllib.parse import unquote
                ref_id = unquote(match.group(1))
                if ref_id not in ids:
                    raise ValueError("提示词引用的图片已断开。")
                return f"<image{ids.index(ref_id) + 1}>"
            def numbered(match):
                number = next(v for v in match.groups() if v)
                if int(number) > len(ids):
                    raise ValueError(f"提示词中的图{number}未连接。")
                return f"<image{number}>"
            prompt = re.sub(r"\[\[qref:([^\]]+)\]\]", binding, prompt)
            prompt = re.sub(r"<(?:image|Picture\s+)([1-9]\d*)>|\b(?:Image|Picture)\s*([1-9]\d*)\b|图\s*([1-9]\d*)",
                            numbered, prompt, flags=re.I | re.ASCII)
            if "[[qref:" in prompt:
                raise ValueError("图片引用格式无效。")
            if "<image1>" not in prompt:
                prompt = "Edit <image1>: " + prompt
            lora = data.get("imageLora") or "none"
            strength = float(data.get("loraStrength", .6)) if lora == "qwen21Realism" else None
            if (lora not in ("none", "qwen21Realism") or strength != options["loraStrength"]
                    or (not data.get("randomSeed") and float(data.get("seed", 42)) != options["seed"])
                    or float(data.get("qwenRefResolution") or 1024) != options["resolution"]
                    or prompt != options["prompt"]):
                raise ValueError("已保存的提示词、种子、参考精度或 LoRA 与本次配方不符。")
            if [asset for _, asset in references] != options["referenceAssets"]:
                raise ValueError("已保存的参考图顺序与本次申请不符。")
            for _, relative in references:
                path = self.store.asset_file(job["projectId"], relative)
                with Image.open(path) as picture:
                    if picture.format not in ("PNG", "JPEG", "WEBP") or picture.n_frames != 1 or picture.width * picture.height > 64 * 1024**2:
                        raise ValueError("参考图需要是有效的单帧图片。")
                    reference_size(*picture.size, options["resolution"])
            if mask_asset:
                validate_mask(self.store.asset_file(job["projectId"], mask_asset),
                              self.store.asset_file(job["projectId"], references[0][1]))
        except (StoreError, OSError, TypeError) as error:
            raise ValueError(str(error)) from error

    def run(self, job, grant, cancel, report):
        run = job["executionId"]
        owner = dict(job_owner(self.backend_id, job), run=run, attempt=job["attempts"])
        if not grant or owner != grant.owner or not re.fullmatch(r"[a-f0-9]{32}", run):
            raise ValueError("Qwen 作业与队列租约不符。")
        options = self.read_workflow(job["workflow"])
        official = options.get("imageFamily") == krea.MODEL
        references = options.pop("referenceAssets")
        work = self.scratch / run
        pictures = []
        for relative in references:
            path = self.store.asset_file(job["projectId"], relative)
            with path.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
                source.seek(0)
                with Image.open(source) as picture:
                    if picture.format not in ("PNG", "JPEG", "WEBP") or getattr(picture, "n_frames", 1) != 1 or picture.width * picture.height > 64 * 1024**2:
                        raise ValueError("参考图需要是单帧 PNG、JPEG 或 WebP，最多 6400 万像素。")
                    if not pictures:
                        w, h = picture.size
                        if picture.getexif().get(274) in (5, 6, 7, 8):
                            w, h = h, w
                        options["width"], options["height"] = reference_size(w, h, options["resolution"])
            if relative.startswith("assets/") and path.stem != digest:
                raise ValueError("参考图的内容与项目保存的摘要不一致。")
            pictures.append({"path": str(path), "sha256": digest})
        mask_asset = options.pop("maskAsset", None)
        mask_path = self.store.asset_file(job["projectId"], mask_asset) if mask_asset else None
        mask_digest = validate_mask(mask_path, pictures[0]["path"]) if mask_path else None
        recipe = native_image_receipt.make_recipe(job, options, run, references, pictures)
        if mask_path:
            recipe["paintMask"] = {"asset": mask_asset, "sha256": mask_digest}
        if official:
            krea.verify_engine(self.engine, self.python)
            model_assets = self.krea.requested()
        else:
            weights = self.weights()
        capture = benchmark_capture()
        if capture:
            lora = options.get("loraStrength")
            files = ({role: Path(asset["path"]) for role, asset in model_assets.items()} if official else
                     {"dit": weights[STANDARD], "encoder": weights[ENCODER], "vae": weights[VAE]})
            if lora:
                files["lora"] = weights[REALISM]
            hashes = capture.fingerprint(files)
            if official and any(hashes[role] != asset["sha256"] for role, asset in model_assets.items()):
                raise ValueError("官方 Krea 权重的实际 SHA-256 与锁定配方不符。")
            capture.recipe = {
                "operation": "text-to-image" if official else "edit",
                "model": "krea-2-official-turbo-fp8" if official else "qwen-image-2.1-standard",
                "weights": [{"role": role, "sha256": hashes[role]} for role in ("dit", "encoder", "vae")],
                "loras": [{"sha256": hashes["lora"], "model_strength": lora, "text_strength": 0}] if lora else [],
                "source_size": None, "scale": None, "output_size": [options["width"], options["height"]],
                "settings": {"seed": options["seed"], "steps": options["steps"], "compute_dtype": None,
                             "cfg": 1, "sampler": "euler", "scheduler": krea.SCHEDULE if official else "simple", "denoise": 1,
                             "reference_resolution": options.get("resolution"),
                             "references": [picture["sha256"] for picture in pictures],
                             "prompt_sha256": hashlib.sha256(options["prompt"].encode()).hexdigest(),
                             "negative_sha256": hashlib.sha256(b"").hexdigest()},
            }
        work.mkdir(parents=True, exist_ok=False)
        request = dict(options, pictures=pictures, output=str(work / "result.png"), work=str(work),
                       owner=owner, attempt=job["attempts"], receiptRecipe=recipe)
        if official:
            request["modelAssets"] = model_assets
        else:
            request.update(models=str(self.models), encoder=str(weights[ENCODER]))
        if options.get("qwenNativeProfile") == NATIVE_PROFILE:
            vae_file = weights[VAE].resolve(strict=True)
            stamp = stat_key(vae_file)
            request["referenceCache"] = {
                "root": str((self.scratch / "reference-cache" / hashlib.sha256(job["projectId"].encode()).hexdigest()).absolute()),
                "vaeSha256": cached_sha256(vae_file, stamp), "vaeStamp": stamp,
            }
        atomic_write_json(work / "request.json", request)
        command = [str(self.python), "-I", "-B", "-X", "utf8", str(self.worker), str(self.engine), str(os.getpid())]
        env = dict(os.environ)
        if not official and persistent_worker_enabled(env):
            if not self._daemon.run_job(command, work, request, grant, cancel, report, "Qwen", env):
                return None
        else:
            if self._daemon.is_alive():
                self.release_gpu_resources(reason="switch_to_cold_worker")
            if not run_worker(command, work, grant, cancel, report, "Krea 2 Turbo" if official else "Qwen", env):
                return None
        with timed_parent(capture, "save_verify_ms"):
            size = options["width"], options["height"]
            manifest = work / "artifact.json"
            artifact = json.loads(manifest.read_bytes())
            if artifact.get("recipe") != recipe:
                raise ValueError("成图回执与已冻结的输入或配方不符。")
            digest = self._receipt_digest(manifest, owner, job["attempts"], size)
            if mask_path and not cancel.is_set():
                if (validate_mask(mask_path, pictures[0]["path"]) != mask_digest
                        or native_image_receipt.file_hash(Path(pictures[0]["path"])) != pictures[0]["sha256"]):
                    raise ValueError("局部遮罩或图1在生成期间已变化。")
                edited = work / "masked.png"
                digest = composite_paint_mask(mask_path, pictures[0]["path"], work / "result.png", edited, size, digest)
                os.replace(edited, work / "result.png")
            waiting = False
            while not cancel.is_set():
                try:
                    folder = self.store.native_output_folder(job["projectId"], writable=True)
                    outputs = self._finish_image(work, folder, f"H3_Image_{run}.png", job["projectId"], size, digest, owner, cancel, options["prompt"])
                    if capture and outputs:
                        capture.output = {"size": list(size), "sha256": digest, "verified": True}
                    return outputs
                except StoreError as error:
                    if error.code not in {"READ_ONLY", "LOCKED"}:
                        raise
                    if not waiting:
                        report("等待项目恢复可写以登记成图", 99)
                        waiting = True
                    cancel.wait(.25)
            return None

    @staticmethod
    def _receipt_digest(manifest, owner, attempt, size):
        receipt = json.loads(manifest.read_text("utf-8"))
        if not isinstance(receipt, dict) or receipt.get("owner") != owner or receipt.get("attempt") != attempt:
            raise ValueError("成图回执与当前项目、节点或尝试不符。")
        if (receipt.get("width"), receipt.get("height")) != size:
            raise ValueError("成图回执的尺寸与本次提交不符。")
        digest = receipt.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("成图回执缺少有效文件摘要。")
        return digest

    @staticmethod
    def _finish_image(work, folder, filename, project, size, digest, owner, cancel, prompt):
        source, target = work / "result.png", folder / filename
        if source.is_symlink() or target.is_symlink():
            raise ValueError("不能核对已有输出的身份。")
        pending = None
        try:
            path = target
            if not target.exists():
                # The scratch directory and project may be on different volumes.
                pending = folder / (filename + "." + uuid.uuid4().hex + ".partial")
                shutil.copyfile(source, pending)
                path = pending
            with Image.open(path) as image:
                if image.format != "PNG" or image.size != size:
                    raise ValueError("结果的文件格式或尺寸与本次提交不符。")
                image.verify()
            with path.open("rb") as saved:
                if hashlib.file_digest(saved, "sha256").hexdigest() != digest:
                    raise ValueError("结果文件摘要与原作业不符，已保留现有文件。")
            if pending:
                if cancel.is_set():
                    return None
                os.link(pending, target)
        finally:
            if pending:
                pending.unlink(missing_ok=True)
        file = dict(filename=filename, type="output", subfolder="", nativeProjectId=project, assetPath="outputs/" + filename,
                    sourceQueueJobId=owner["jobId"], sourcePromptId=owner["run"], prompt=prompt)
        artifact = json.loads((work / "artifact.json").read_text(encoding="utf8"))
        if artifact.get("recipe") is not None:
            file["nativeReceiptId"] = native_image_receipt.publish(folder, filename, artifact["recipe"], digest, owner)
        outputs = {"save": {"images": [file]}}
        source.unlink(missing_ok=True)
        return outputs
