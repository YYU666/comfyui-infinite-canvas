"""Portable local image receipts. Verification requires only files in the saved project."""

import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path

from native_qwen_recipe import PROJECT_IMAGE
import native_krea_turbo as krea

HEX = re.compile(r"[0-9a-f]{64}")
RUN = re.compile(r"[0-9a-f]{32}")
ID = re.compile(r"[a-zA-Z0-9_-]{1,160}")
OUTPUT = re.compile(r"(?:H3_Image|Qwen21_Image)_([a-f0-9]{32})\.png")
MAX_BYTES = 16384
# Keep the on-disk v1 vocabulary independent of future runner defaults.
V1_WEIGHTS = {
    krea.MODEL: [Path(name).name for name, _, _ in krea.FILES.values()],
    "h3_image": [
        "minimax_h3_image_pruned_int8_convrot.safetensors",
        "qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
        "minimax_h3_image_vae_fp16.safetensors",
    ],
    "standard": [
        "qwen_image_2.1_int8_convrot.safetensors",
        "qwen3vl_8b_int8_convrot.safetensors",
        "qwen_image_2.1_vae_bf16.safetensors",
    ],
    "turbo": [
        "qwen_image_2.1_turbo_int8_convrot.safetensors",
        "qwen3vl_8b_int8_convrot.safetensors",
        "qwen_image_2.1_vae_bf16.safetensors",
    ],
}
V1_REALISM = "Qwen2.1_Anything2RealCharacters.safetensors"


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_hash(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def make_recipe(job, opts, run, refs, pictures):
    """Project only known fields from the frozen, validated workflow before dispatch."""
    graph = job["workflow"]
    variant = opts.get("qwenVariant")
    if opts.get("imageFamily") == krea.MODEL:
        return dict(schema=1, executor="native-krea2-turbo", family=krea.MODEL,
                    node=job["nodeId"], job=job["id"], run=run, seed=opts["seed"], steps=krea.STEPS,
                    sampler="euler", schedule=krea.SCHEDULE, cfg=krea.CFG, width=opts["width"], height=opts["height"],
                    promptSha256=hashlib.sha256(opts["prompt"].encode()).hexdigest(), workflowSha256=digest(graph),
                    weights=V1_WEIGHTS[krea.MODEL], weightsSha256=[sha for _, _, sha in krea.FILES.values()],
                    sigmasSha256=krea.SIGMAS_SHA256, lora=None, inputs=[])
    if opts.get("imageFamily") == "krea2" or not graph:
        return None
    recipe = dict(
        schema=1,
        executor="native-qwen21" if variant else "native-h3-image",
        family=variant or "h3_image",
        node=job["nodeId"],
        job=job["id"],
        run=run,
        seed=opts["seed"],
        steps=graph["sample"]["inputs"].get("steps", opts.get("steps", 6)),
        sampler="euler",
        schedule="qwen-turbo-8" if variant == "turbo" else "simple",
        cfg=1,
        width=opts["width"],
        height=opts["height"],
        promptSha256=hashlib.sha256(opts["prompt"].encode()).hexdigest(),
        workflowSha256=digest(graph),
        weights=[
            graph[key]["inputs"][field]
            for key, field in (
                ("model", "unet_name"),
                ("text", "clip_name"),
                ("vae", "vae_name"),
            )
        ],
        lora=None,
        inputs=[
            dict(asset=name, sha256=pic["sha256"])
            for name, pic in zip(refs, pictures, strict=True)
        ],
    )
    if "realism" in graph and opts.get("loraStrength"):
        recipe["lora"] = dict(
            weight=graph["realism"]["inputs"]["lora_name"],
            strength=opts["loraStrength"],
        )
    return recipe


def validate(body):
    keys = {
        "schema",
        "executor",
        "family",
        "node",
        "job",
        "run",
        "seed",
        "steps",
        "sampler",
        "schedule",
        "cfg",
        "width",
        "height",
        "promptSha256",
        "workflowSha256",
        "weights",
        "lora",
        "inputs",
        "outputSha256",
    }
    official = isinstance(body, dict) and body.get("family") == krea.MODEL
    if official:
        keys.update(("weightsSha256", "sigmasSha256"))
    if (
        not isinstance(body, dict)
        or set(body) - {"paintMask"} != keys
        or type(body["schema"]) is not int
        or body["schema"] != 1
    ):
        raise ValueError("未知收据结构")
    family = body["family"]
    if family not in V1_WEIGHTS:
        raise ValueError("未知模型")
    executor = {krea.MODEL: "native-krea2-turbo", "h3_image": "native-h3-image"}.get(family, "native-qwen21")
    if body["weights"] != V1_WEIGHTS[family] or body["executor"] != executor:
        raise ValueError("模型与执行器不一致")
    if official and (body["weightsSha256"] != [sha for _, _, sha in krea.FILES.values()]
                     or body["sigmasSha256"] != krea.SIGMAS_SHA256 or body["lora"] is not None
                     or body["inputs"] != [] or body["steps"] != krea.STEPS
                     or (body["width"], body["height"]) != (krea.WIDTH, krea.HEIGHT)):
        raise ValueError("官方 Krea 模型身份、采样或参考输入与固定配方不符")
    if not all(ID.fullmatch(body[k]) for k in ("node", "job")) or not RUN.fullmatch(
        body["run"]
    ):
        raise ValueError("归属无效")
    if not all(
        HEX.fullmatch(body[k])
        for k in ("promptSha256", "workflowSha256", "outputSha256")
    ):
        raise ValueError("无效摘要")
    if (
        type(body["seed"]) is not int
        or not 0 <= body["seed"] < 2**53
        or type(body["steps"]) is not int
        or not 1 <= body["steps"] <= 100
    ):
        raise ValueError("无效参数")
    if (
        body["sampler"] != "euler"
        or body["cfg"] != 1
        or body["schedule"] != {krea.MODEL: krea.SCHEDULE, "turbo": "qwen-turbo-8"}.get(family, "simple")
    ):
        raise ValueError("无效采样配方")
    if any(
        type(body[k]) is not int or not 32 <= body[k] <= 8192
        for k in ("width", "height")
    ):
        raise ValueError("无效尺寸")
    if (
        family == "turbo"
        and body["steps"] != 8
        or family == "h3_image"
        and body["steps"] != 6
    ):
        raise ValueError("步数错误")
    lora = body["lora"]
    if lora is not None and (
        family == "h3_image"
        or not isinstance(lora, dict)
        or set(lora) != {"weight", "strength"}
        or lora["weight"] != V1_REALISM
        or type(lora["strength"]) not in (float, int)
        or not math.isfinite(lora["strength"])
    ):
        raise ValueError("无效 LoRA")
    if not isinstance(body["inputs"], list) or len(body["inputs"]) > 10:
        raise ValueError("无效参考列表")
    if "paintMask" in body:
        mask = body["paintMask"]
        if (family != "standard" or not isinstance(mask, dict) or set(mask) != {"asset", "sha256"}
                or not re.fullmatch(r"assets/[a-f0-9]{64}\.png", mask["asset"])
                or not HEX.fullmatch(mask["sha256"]) or Path(mask["asset"]).stem != mask["sha256"]):
            raise ValueError("无效局部遮罩")
    for ref in body["inputs"]:
        if (
            not isinstance(ref, dict)
            or set(ref) != {"asset", "sha256"}
            or not PROJECT_IMAGE.fullmatch(ref["asset"])
            or not HEX.fullmatch(ref["sha256"])
        ):
            raise ValueError("无效参考")


def publish(folder, filename, recipe, output_hash, owner):
    body = dict(recipe, outputSha256=output_hash)
    validate(body)
    if (body["node"], body["job"], body["run"]) != (
        owner["nodeId"],
        owner["jobId"],
        owner["run"],
    ) or OUTPUT.fullmatch(filename)[1] != body["run"]:
        raise ValueError("收据归属冲突")
    target = folder / (filename + ".receipt.json")
    payload = canonical(body)
    # The completed image is visible first. Publish the receipt without replacing
    # a conflicting one, and expose its ID to the queue only after this succeeds.
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        try:
            if os.name == "nt":
                os.rename(
                    tmp, target
                )  # Windows refuses to replace an existing destination.
            else:
                os.link(tmp, target)
        except FileExistsError:
            if (
                target.is_symlink()
                or target.stat().st_size != len(payload)
                or target.read_bytes() != payload
            ):
                raise ValueError("已有历史收据与本次输出不符")
    finally:
        tmp.unlink(missing_ok=True)
    return digest(body)


def inspect(store, project, node_id):
    from project_store import StoreError

    node = next(
        (n for n in store.get(project)["canvas"]["nodes"] if n["id"] == node_id), None
    )
    if not node:
        raise StoreError("NOT_FOUND", "找不到结果节点。", 404)
    data = node.get("data", {})
    marker = data.get("nativeReceiptId")
    if "nativeReceiptId" not in data:
        return {"status": "legacy_unknown"}
    try:
        name = data["name"]
        match = OUTPUT.fullmatch(name)
        if (
            not HEX.fullmatch(marker)
            or not match
            or node["type"] != "media"
            or not data.get("output")
            or data.get("nativeProjectId") != project
            or data.get("filename") != name
            or data.get("url") != f"/api/projects/{project}/outputs/{name}"
            or (data.get("assetPath") and data["assetPath"] != "outputs/" + name)
        ):
            return {"status": "mismatch"}
        folder = store.native_output_folder(project)
        side = folder / (name + ".receipt.json")
        if side.is_symlink() or side.resolve().parent != folder.resolve():
            return {"status": "invalid"}
        if not side.is_file():
            return {"status": "receipt_missing"}
        if side.stat().st_size > MAX_BYTES:
            return {"status": "invalid"}
        body = json.loads(side.read_bytes())
        if body.get("schema") != 1:
            return {"status": "unsupported"}
        validate(body)
        if (
            digest(body) != marker
            or (body["run"], body["node"], body["job"])
            != (
                data.get("sourcePromptId"),
                data.get("sourceGeneratorId"),
                data.get("sourceQueueJobId"),
            )
            or body["run"] != match[1]
        ):
            return {"status": "mismatch"}

        def check(relative, sha):
            path = folder.parent / relative
            if (
                path.is_symlink()
                or path.resolve() != folder.parent.resolve() / relative
            ):
                return "mismatch"
            if not path.is_file():
                return "missing"
            return "matched" if file_hash(path) == sha else "mismatch"

        output = check("outputs/" + name, body["outputSha256"])
        inputs = [check(entry["asset"], entry["sha256"]) for entry in body["inputs"]]
        mask = body.get("paintMask")
        mask_status = check(mask["asset"], mask["sha256"]) if mask else None
        states = [output, *inputs, *([mask_status] if mask else [])]
        status = "matched" if all(state == "matched" for state in states) else "mismatch" if "mismatch" in states else "incomplete"
        return dict(status=status, output=output, inputs=inputs, recipe=body,
                    **({"paintMask": mask_status} if mask else {}))
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        OSError,
        RuntimeError,
        RecursionError,
    ):
        return {"status": "invalid"}
