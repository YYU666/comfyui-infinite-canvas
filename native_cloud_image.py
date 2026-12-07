"""Cloud image generation and review, using project-local image assets only."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import tempfile
import time
import uuid

from PIL import Image, ImageOps

from cloud_provider_secrets import CloudError, provider_config, redact, request_json
from project_store import CLOUD_OUTPUT, StoreError, plain_project_path


MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,100}")
PROJECT = re.compile(r"prj_[A-Za-z0-9_-]{1,100}")
IMAGE_ASSET = re.compile(r"assets/[a-f0-9]{64}\.(?:png|jpe?g|webp)|" + CLOUD_OUTPUT.pattern)
OPENAI_ALIASES = {"gpt-image-2.6": "gpt-image-2.6-sunburst", "gpt-image-2.5": "gpt-image-2.5-sunburst"}
VISION = {"openai": "gpt-5.4-mini", "gemini": "gemini-3.1-flash-lite"}
OPENAI_SIZES = {"auto", "1024x1024", "1536x1024", "1024x1536", "1536x864", "864x1536"}
SUNBURST_26_SIZES = {"auto", "1024x1024", "1536x1024", "1024x1536"}
GEMINI_RATIOS = {"1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"}
GEMINI_WIDE = {"1:4", "4:1", "1:8", "8:1"}
GEMINI_WIDE_MODELS = {"gemini-nano-banana-2.1", "gemini-3.1-flash-image"}
MAX_REFERENCES = 10
MAX_INPUT_BYTES = 14 * 1024 * 1024
MAX_IMAGE_PIXELS = 20 * 1024 * 1024
REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "pass": {"type": "boolean"}, "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "issues": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "suggestedPromptFix": {"type": "string"}, "summary": {"type": "string"},
    },
    "required": ["pass", "score", "issues", "suggestedPromptFix", "summary"],
}


def invalid(message="云图像请求参数无效。"):
    return CloudError("CLOUD_INPUT", message)


def response_error():
    return CloudError("CLOUD_RESULT", "云服务没有返回可验证的结果。", 502)


def check_text(text, maximum, *, pattern=None):
    if (not isinstance(text, str) or not 1 <= len(text) <= maximum or not text.strip()
            or (pattern and not pattern.fullmatch(text))):
        raise invalid()
    return text


def safe_fields(fields, keys):
    for value in fields:
        if isinstance(value, str) and redact(value, keys) != value:
            raise invalid("云服务凭据只能在设置中输入。")


def _image(raw, *, result=False):
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as source:
            if source.width * source.height > MAX_IMAGE_PIXELS or getattr(source, "n_frames", 1) != 1:
                raise ValueError()
            source.load()
            oriented = ImageOps.exif_transpose(source)
            mode = "RGBA" if "A" in oriented.getbands() or "transparency" in oriented.info else "RGB"
            # Copy pixels into a fresh image. Encoder metadata must never come from the provider.
            image = Image.new(mode, oriented.size)
            image.paste(oriented.convert(mode))
            return image
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise (response_error() if result else invalid("项目图片无法读取、为动画或超过尺寸上限。")) from None


def png_bytes(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def project_image(store, project_id, path):
    check_text(path, 120, pattern=IMAGE_ASSET)
    try:
        asset = store.cloud_image_file(project_id, path)
        with asset.open("rb") as stream:
            raw = stream.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise invalid("项目参考图片超过大小上限。")
        image = _image(raw)
        clean = png_bytes(image)
        if len(clean) > MAX_INPUT_BYTES:
            raise invalid("项目参考图片超过大小上限。")
        return clean
    except (OSError, StoreError):
        raise invalid("项目图片不存在或路径不受支持。") from None


def inline(image):
    return {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(image).decode("ascii")}}


def provider_parts(response):
    for candidate in response["candidates"]:
        for part in candidate.get("content", {}).get("parts", []):
            if not part.get("thought"):
                yield part


def multipart(fields, images):
    boundary = "refmuse-" + uuid.uuid4().hex
    body = io.BytesIO()
    for name, value in fields.items():
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8"))
    for index, image in enumerate(images, 1):
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="image[]"; filename="reference-{index}.png"\r\n'
                   'Content-Type: image/png\r\n\r\n'.encode("ascii"))
        body.write(image)
        body.write(b"\r\n")
    body.write(f"--{boundary}--\r\n".encode("ascii"))
    return body.getvalue(), "multipart/form-data; boundary=" + boundary


class CloudImage:
    def __init__(self, store, secrets, http=request_json, *, timeout=150, review_timeout=45):
        self.store, self.secrets, self.http = store, secrets, http
        self.timeout, self.review_timeout = timeout, review_timeout

    def _canvas(self, project_id):
        check_text(project_id, 104, pattern=PROJECT)
        try:
            self.store.cloud_project(project_id)
            return self.store.get(project_id)["canvas"]
        except (OSError, StoreError):
            raise invalid("找不到当前项目。") from None

    def _writable(self, project_id):
        try:
            project = self.store.cloud_project(project_id, writable=True)
            folder = project / "outputs"
            folder.mkdir(exist_ok=True)
            return plain_project_path(folder, directory=True)
        except (OSError, StoreError):
            raise invalid("当前项目没有可写的画布页面。") from None

    @staticmethod
    def _node(canvas, node_id):
        check_text(node_id, 100, pattern=IDENTIFIER)
        return next((node for node in canvas["nodes"] if node["id"] == node_id), {})

    @staticmethod
    def _asset(node):
        data = node.get("data", {})
        if node.get("type") == "paint":
            return data.get("assetPath")
        if node.get("type") == "generator" and data.get("mode") == "cloudImage":
            return data.get("cloudAssetPath")
        if node.get("type") == "media" and data.get("kind") == "image" and data.get("mediaRole") != "mask":
            return data.get("assetPath")
        return None

    def workflow(self, project_id, node_id):
        canvas = self._canvas(project_id)
        node = self._node(canvas, node_id)
        settings = node.get("data", {})
        if node.get("type") != "generator" or settings.get("mode") != "cloudImage" or settings.get("shotId"):
            raise invalid("请从云端图片生成节点提交。")
        provider = settings.get("cloudProvider", "openai")
        provider_config(provider)
        default_model = "gpt-image-2.6" if provider == "openai" else "gemini-nano-banana-2.1"
        refs = []
        for edge in canvas["edges"]:
            if edge.get("target") == node_id and edge.get("targetHandle") == "references":
                refs.append(self._asset(self._node(canvas, edge.get("source"))))
        workflow = {"provider": provider, "model": settings.get("cloudModel", default_model),
                    "prompt": settings.get("prompt"), "references": refs}
        if provider == "openai":
            workflow.update(size=settings.get("cloudSize", "1024x1024"), quality=settings.get("cloudQuality", "medium"))
        else:
            workflow.update(size=settings.get("cloudGeminiSize", "1K"), ratio=settings.get("cloudRatio", "1:1"))
        return workflow

    def preflight(self, job):
        workflow = job["workflow"]
        provider = workflow.get("provider")
        provider_config(provider)
        model = check_text(workflow.get("model"), 128, pattern=MODEL)
        prompt = check_text(workflow.get("prompt"), 12000)
        refs = workflow.get("references")
        if not isinstance(refs, list) or len(refs) > MAX_REFERENCES:
            raise invalid("最多支持 10 张项目参考图。")
        fields = {"provider", "model", "prompt", "references", "size", "quality" if provider == "openai" else "ratio"}
        if set(workflow) != fields:
            raise invalid()
        for path in refs:
            check_text(path, 120, pattern=IMAGE_ASSET)
        size = check_text(workflow.get("size"), 20)
        if provider == "openai":
            if size not in OPENAI_SIZES or workflow.get("quality") not in ("low", "medium", "high"):
                raise invalid("OpenAI 图片尺寸或质量无效。")
        else:
            sizes = {"1K"} if model == "gemini-3.1-flash-lite-image" else {"1K", "2K", "4K"}
            if model == "gemini-3.1-flash-image":
                sizes.add("512")
            ratios = GEMINI_RATIOS | GEMINI_WIDE if model in GEMINI_WIDE_MODELS else GEMINI_RATIOS
            if size not in sizes or check_text(workflow.get("ratio"), 10) not in ratios:
                raise invalid("Gemini 图片尺寸或比例无效。")
        _, base = self.secrets.credentials(provider)
        if provider == "openai" and model in {"gpt-image-2.6", "gpt-image-2.6-sunburst", "gpt-image-2.6-flare"} and size not in SUNBURST_26_SIZES:
            if base.hostname == "api.openai.com":
                raise invalid("此 OpenAI 模型仅支持标准预设尺寸。")
        safe_fields([model, prompt, job["projectId"], job["nodeId"], job.get("requestId")], self.secrets.keys())
        self._writable(job["projectId"])

    def run(self, job, cancel, report, publish):
        workflow, project_id = job["workflow"], job["projectId"]
        provider, model = workflow["provider"], workflow["model"]
        key, base = self.secrets.credentials(provider)
        official_openai = (provider == "openai" and base.hostname == "api.openai.com"
                           and base.port in {None, 443} and base.path.rstrip("/") in {"", "/v1"})
        actual_model = OPENAI_ALIASES.get(model, model) if official_openai else model
        safe_fields([actual_model, workflow["prompt"]], self.secrets.keys() | {key})
        images, total = [], 0
        for path in workflow["references"]:
            image = project_image(self.store, project_id, path)
            total += len(image)
            if total > MAX_INPUT_BYTES:
                raise invalid("项目参考图片总大小超过上限。")
            images.append(image)
        if cancel.is_set():
            return {}
        report("正在请求云端图片", 15)
        start = time.monotonic()
        if provider == "openai":
            fields = {"model": actual_model, "prompt": workflow["prompt"], "size": workflow["size"],
                      "quality": workflow["quality"], "output_format": "png"}
            payload, content_type = multipart(fields, images) if images else (fields, "application/json")
            suffix = "/v1/images/edits" if images else "/v1/images/generations"
        else:
            suffix, content_type = f"/v1beta/models/{actual_model}:generateContent", "application/json"
            payload = {"contents": [{"parts": [{"text": workflow["prompt"]}, *map(inline, images)]}],
                       "generationConfig": {"responseModalities": ["IMAGE", "TEXT"],
                                            "imageConfig": {"aspectRatio": workflow["ratio"], "imageSize": workflow["size"]}}}
        response = self.http(base, suffix, provider, key, data=payload, content_type=content_type,
                             timeout=self.timeout, cancel=cancel)
        if cancel.is_set():
            return {}
        try:
            if provider == "openai":
                encoded = response["data"][0]["b64_json"]
            else:
                encoded = next(blob["data"] for part in provider_parts(response)
                               if (blob := part.get("inlineData") or part.get("inline_data"))
                               and (blob.get("mimeType") or blob.get("mime_type")) in {"image/png", "image/jpeg", "image/webp"})
            image = _image(base64.b64decode(encoded, validate=True), result=True)
        except CloudError:
            raise
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, StopIteration):
            raise response_error() from None
        report("正在保存云端图片", 90)
        folder = self._writable(project_id)
        filename = f"Cloud_Image_{job['id']}.png"
        temporary = None
        try:
            # Save outside the exported outputs directory until the PNG is complete.
            with tempfile.NamedTemporaryFile(dir=folder.parent, prefix=".cloud-image-", delete=False) as stream:
                temporary = stream.name
                image.save(stream, format="PNG")
                stream.flush()
                os.fsync(stream.fileno())
            target = self._writable(project_id) / filename
            try:
                plain_project_path(target)
            except FileNotFoundError:
                pass
            if not publish(temporary, target):
                return {}
            temporary = None
        except (OSError, StoreError):
            raise CloudError("CLOUD_OUTPUT", "无法保存云端图片。", 500) from None
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        receipt = {"provider": provider, "model": actual_model, "size": workflow["size"],
                   "width": image.width, "height": image.height, "referenceCount": len(images),
                   "elapsedMs": round((time.monotonic() - start) * 1000)}
        if provider == "openai":
            receipt["quality"] = workflow["quality"]
        else:
            receipt["ratio"] = workflow["ratio"]
        return {"filename": filename, "assetPath": f"outputs/{filename}", "receipt": receipt}

    def review(self, payload):
        if set(payload) - {"projectId", "nodeId", "assetPath", "requirements", "provider", "model"}:
            raise invalid()
        project_id = payload.get("projectId")
        canvas = self._canvas(project_id)
        if ("nodeId" in payload) == ("assetPath" in payload):
            raise invalid("请提供一个图片节点或一条项目素材路径。")
        path = self._asset(self._node(canvas, payload["nodeId"])) if "nodeId" in payload else payload["assetPath"]
        provider = payload.get("provider", "openai")
        provider_config(provider)
        model = check_text(payload.get("model", VISION[provider]), 128, pattern=MODEL)
        requirements = check_text(payload.get("requirements"), 8000)
        key, base = self.secrets.credentials(provider)
        keys = self.secrets.keys() | {key}
        safe_fields([requirements, model], keys)
        image = project_image(self.store, project_id, path)
        prompt = "按提供的要求审查图片。score 为 0–100 整数，issues 为字符串列表；用中文输出符合指定结构的 JSON。审图要求：\n" + requirements
        if provider == "openai":
            suffix = "/v1/responses"
            data = {"model": model, "store": False, "max_output_tokens": 4096, "input": [{"role": "user", "content": [
                {"type": "input_text", "text": prompt},
                {"type": "input_image", "image_url": "data:image/png;base64," + inline(image)["inlineData"]["data"]}]}],
                "text": {"format": {"type": "json_schema", "name": "image_review", "strict": True, "schema": REVIEW_SCHEMA}}}
        else:
            suffix = f"/v1beta/models/{model}:generateContent"
            data = {"contents": [{"parts": [{"text": prompt}, inline(image)]}],
                    "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": REVIEW_SCHEMA,
                                         "maxOutputTokens": 4096}}
        response = self.http(base, suffix, provider, key, data=data, timeout=self.review_timeout, limit=256 * 1024)
        try:
            if provider == "openai":
                strings = [part["text"] for item in response["output"] if item.get("type") == "message"
                           for part in item["content"] if part.get("type") == "output_text"]
            else:
                strings = [part["text"] for part in provider_parts(response) if "text" in part]
            result = json.loads("".join(strings))
            if (not isinstance(result, dict) or set(result) != set(REVIEW_SCHEMA["required"])
                    or type(result["pass"]) is not bool or type(result["score"]) is not int or not 0 <= result["score"] <= 100
                    or not isinstance(result["issues"], list) or len(result["issues"]) > 20):
                raise ValueError()
            for field, limit in [("summary", 2000), ("suggestedPromptFix", 4000)]:
                value = result[field]
                if not isinstance(value, str) or len(value) > limit:
                    raise ValueError()
                result[field] = redact(value, keys)
            if any(not isinstance(issue, str) or len(issue) > 1000 for issue in result["issues"]):
                raise ValueError()
            result["issues"] = [redact(issue, keys) for issue in result["issues"]]
            return result
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise response_error() from None
