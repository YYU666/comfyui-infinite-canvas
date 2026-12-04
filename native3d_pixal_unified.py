"""Server-owned contract for the previously verified local Pixal3D multiview route."""
import hashlib
import importlib.util
import io
import json
import math
from pathlib import Path
import re
import uuid

from native3d_pixal_glb import _checked_file
from workbench_lifecycle import atomic_write_json

ADAPTER = "pixal3d-official-local"
OPERATION = "image_to_3d"
PORTS = ("image", "viewRight", "viewRear", "viewLeft", "viewLid", "viewBase")
NAMES = ("front", "right", "rear", "left", "lid", "base")
ASSET = re.compile(r"assets/([a-f0-9]{64})\.png")
MAX_PNG = 8 * 1024**2
SOURCE_REVISION = "f7cf38429b0bd264f1995f0f8743a88b1c728b94"
MODEL_REVISION = "b0cb2e1b794cab9aa0ac38a95d794a4d9337437f"
ENTRY_SHA = "e19d81817fcc0e7fd8c4010b194f6d959265ecb0763162f9a1bf06255d72a275"
PIPELINE_SHA = "3bd8f005301423604aafbfab126639c675d7dc6968b8113271433f6593901715"
NAF_SHA = "c096c1ab2217a5c3ac136365f721685e2201379cb69d509cfb0261183847c98f"
DINO_REVISION = "3c276edd87d6f6e569ff0c4400e086807d0f3881"
DINO_BYTES = 1212559808
DINO_SHA = "dcb2e45127cccbf1601e5f42fef165eea275c8e5213197e8dcf3f48822718179"
GEOMETRY = {
    "slat_flow_img2shape_dit_1_3B_1024_bf16_mv": (5546764048, "37b75c8f0f089a7e3e825dec035ac83b9c989efd14d0c8ada6a620d2be561c71"),
    "slat_flow_img2shape_dit_1_3B_512_bf16_mv": (5546764048, "043a0d7fc7ee81792fcb22f836c91f5aaf69f4fda15e25c38488db13dd7b77ec"),
    "ss_flow_img_dit_1_3B_64_bf16_mv": (5359822584, "e7ce63050e317cff70ed2c6dfcc549e668cd948c47347f31985fd4996b4ce5a6"),
}
TEXTURE = {
    "slat_flow_imgshape2tex_dit_1_3B_1024_bf16_mv": (5546960656, "887fed6155fea44afbdab7130858984765d04a5b809b0993db0d3f0195060d86")
}
DECODERS = {
    "ss_dec_conv3d_16l8_fp16": (147591972, "1c76d4a40519aa2d711cc263a8404105231ac26db31d946bed48b84fee79009a"),
    "shape_dec_next_dc_f16c32_fp16": (948490494, "e3b718d3e43e4f8780e9a24ac6fff231811a67e3b058e336e10fe654c911d581"),
    "tex_dec_next_dc_f16c32_fp16": (948458812, "97ea69addea2ecd9312910f5f548234665eef51c088386180b7cd5b258645e3c"),
}
DEPENDENCIES = ("numpy", "torch", "torchvision", "PIL", "cv2", "trimesh", "natten", "utils3d", "moge",
                "cumesh", "o_voxel", "flex_gemm", "nvdiffrast", "transformers", "safetensors", "easydict",
                "huggingface_hub", "plyfile", "zstandard", "scipy", "psutil", "jsonschema")
PROPERTIES = {
    "multiView": {"type": "boolean", "default": True},
    "lowVRAM": {"type": "boolean", "default": True},
    "outputMode": {"type": "string", "enum": ["textured"], "default": "textured"},
    "fovRadians": {"type": "number", "default": -1},
    "preserveUpperDetails": {"type": "boolean", "default": False},
    "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647, "default": 42, "title": "种子"},
    "resolution": {"type": "integer", "enum": [1024, 1536], "default": 1024, "title": "生成分辨率"},
}
FIXED = {k: PROPERTIES[k]["default"] for k in ("multiView", "lowVRAM", "outputMode", "fovRadians", "preserveUpperDetails")}


def parameters(raw):
    if not isinstance(raw, dict) or raw.keys() - PROPERTIES.keys():
        raise ValueError("Pixal3D 六视角参数无效。")
    result = {k: raw.get(k, v["default"]) for k, v in PROPERTIES.items()}
    if any(type(result[k]) is not type(v) or result[k] != v for k, v in FIXED.items()):
        raise ValueError("统一独立节点仅支持校准六视角低显存材质输出。")
    if type(result["seed"]) is not int or not 0 <= result["seed"] <= 2147483647:
        raise ValueError("Pixal3D 种子超出范围。")
    if type(result["resolution"]) is not int or result["resolution"] not in (1024, 1536):
        raise ValueError("Pixal3D 分辨率须为 1024 或 1536。")
    return result


def _rows(weights):
    return [{"path": "ckpts/" + name + ".safetensors", "bytes": size, "sha256": digest}
            for name, (size, digest) in weights.items()]


def _path(configuration, key, *, file=False):
    raw = configuration.get(key)
    if not isinstance(raw, str) or not raw:
        raise ValueError("缺少 Pixal3D 本地配置 " + key + "。")
    path = Path(raw)
    if not path.is_absolute() or not (path.is_file() if file else path.is_dir()):
        raise ValueError("Pixal3D 本地配置路径不可用 " + key + "。")
    return path


def configuration(worker):
    """Check dependencies without executing imports or CUDA. The worker hashes large weights."""
    local = worker.config()
    common, setup = local.get("pixal3D"), local.get("pixal3DMV")
    if not isinstance(common, dict) or not isinstance(setup, dict):
        raise ValueError("请在 native3d-config.json 配置官方 Pixal3D 独立六视角运行时。")
    if importlib.util.find_spec("PIL") is None:
        raise ValueError("主程序缺少 Pillow，无法预检校准 PNG。")
    python = _path(common, "pythonExecutable", file=True)
    if worker._comfy_python(python):
        raise ValueError("Pixal3D 需要独立 Python 环境。")
    source, model = _path(common, "sourceDirectory"), _path(setup, "modelDirectory")
    hf, naf = _path(common, "hfHome"), _path(common, "nafDirectory")
    checkpoint = _path(common, "nafCheckpoint", file=True)
    if (common.get("sourceRevision") != SOURCE_REVISION or common.get("nafCheckpointSha256") != NAF_SHA
            or setup.get("modelRevision") != MODEL_REVISION or setup.get("inferenceSha256") != ENTRY_SHA
            or setup.get("pipelineSha256") != PIPELINE_SHA):
        raise ValueError("Pixal3D 官方源码、模型或 NAF 校验身份与已验版本不一致。")
    weights, texture, decoders = _rows(GEOMETRY), _rows(TEXTURE)[0], _rows(DECODERS)
    declared = setup.get("weights")
    if (not isinstance(declared, list) or len(declared) != len(weights)
            or any(row not in declared for row in weights) or setup.get("textureWeight") != texture):
        raise ValueError("缺少已验的三份多视角形体权重或官方纹理权重配置。")
    _checked_file(source / "inference_mv.py", ENTRY_SHA)
    _checked_file(model / "pipeline_mv.json", PIPELINE_SHA)
    if not (naf / "hubconf.py").is_file() or not (source / "pixal3d/pipelines/__init__.py").is_file():
        raise ValueError("缺少本地 Pixal3D pipeline 或 NAF 源码。")
    for row in [*weights, texture, *decoders]:
        path = model / row["path"]
        if not path.is_file() or path.stat().st_size != row["bytes"] or not path.with_suffix(".json").is_file():
            raise ValueError("缺少或不完整的 Pixal3D 权重或模型配置 " + path.name + "。")
    dino = hf / "hub/models--camenduru--dinov3-vitl16-pretrain-lvd1689m"
    ref = dino / "refs/main"
    revision = ref.read_text(encoding="ascii").strip() if ref.is_file() and ref.stat().st_size < 80 else ""
    dino_snapshot = dino / "snapshots" / DINO_REVISION
    dino_weight = dino_snapshot / "model.safetensors"
    if (revision != DINO_REVISION or not (dino_snapshot / "config.json").is_file()
            or not dino_weight.is_file() or dino_weight.stat().st_size != DINO_BYTES):
        raise ValueError("缺少已验的 DINOv3 本地缓存。")
    missing = worker._probe(str(python), DEPENDENCIES)
    if missing:
        raise ValueError("；".join(missing))
    # Strip the legacy single-view settings, leaving only the fixed local inputs this worker needs.
    runtime = {
        "common": dict(sourceDirectory=str(source), hfHome=str(hf), nafDirectory=str(naf),
                       nafCheckpoint=str(checkpoint), nafCheckpointSha256=NAF_SHA, dinoRef=str(ref),
                       dinoRevision=DINO_REVISION, dinoCheckpoint=str(dino_weight), dinoCheckpointSha256=DINO_SHA),
        "setup": dict(modelDirectory=str(model), modelRevision=MODEL_REVISION, inferenceSha256=ENTRY_SHA,
                      pipelineSha256=PIPELINE_SHA, weights=weights, textureWeight=texture, decoderWeights=decoders),
        "pythonExecutable": str(python), "timeoutSeconds": local.get("timeoutSeconds", 900),
    }
    calibrations = setup.get("projectCalibrations") or {}
    if not isinstance(calibrations, dict):
        raise ValueError("Pixal3D 六视角项目校准清单无效。")
    calibrations = dict(calibrations)
    if setup.get("projectId") and setup.get("calibration"):
        calibrations.setdefault(setup["projectId"], setup["calibration"])
    ident = hashlib.sha256(json.dumps(runtime, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return runtime, calibrations, ident


def project_identity(runtime_id, project, calibration):
    data = [runtime_id, project, calibration]
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def capability(worker, project=None):
    spec = dict(adapterId=ADAPTER, ready=False, parameters={"type": "object", "properties": PROPERTIES})
    try:
        _, calibrations, ident = configuration(worker)
        if project:
            spec["configId"] = project_identity(ident, project, _calibration(calibrations, project))
        spec.update(ready=True, reason="")
    except (OSError, TypeError, ValueError) as error:
        spec["reason"] = str(error)
    return spec


def _number(value):
    return type(value) in (int, float) and abs(value) < 100000 and math.isfinite(value)


def _calibration(calibrations, project):
    data = calibrations.get(project)
    if not isinstance(data, dict):
        raise ValueError("当前项目未配置六视角相机。")
    fov, scale, frames = (data.get(k) for k in ("camera_angle_x", "mesh_scale", "frames"))
    if not (_number(fov) and 0 < fov < math.pi and _number(scale) and scale > 0
            and isinstance(frames, list) and len(frames) == len(PORTS)):
        raise ValueError("六视角相机参数无效。")
    verified = []
    for name, frame in zip(NAMES, frames):
        matrix = frame.get("transform_matrix") if isinstance(frame, dict) else None
        if (not isinstance(frame, dict) or frame.get("name") != name
                or not re.fullmatch(r"[a-f0-9]{64}", str(frame.get("sourceSha256")))
                or not isinstance(matrix, list) or len(matrix) != 4
                or any(not isinstance(row, list) or len(row) != 4 or not all(map(_number, row)) for row in matrix)
                or matrix[-1] != [0, 0, 0, 1]):
            raise ValueError("六视角校准需要按正右后左俯仰的顺序绑定有效相机与图片。")
        axes = [row[:3] for row in matrix[:3]]
        volume = sum(axes[0][i] * (axes[1][(i+1)%3]*axes[2][(i+2)%3] -
                                    axes[1][(i+2)%3]*axes[2][(i+1)%3]) for i in range(3))
        if abs(volume) < 1e-6:
            raise ValueError("六视角相机矩阵不可退化。")
        verified.append(dict(name=name, transform_matrix=matrix, sourceSha256=frame["sourceSha256"]))
    return dict(camera_angle_x=fov, mesh_scale=scale, frames=verified)


def _png(path, digest):
    from PIL import Image, UnidentifiedImageError

    with path.open("rb") as stream:
        data = stream.read(MAX_PNG + 1)
    if not 0 < len(data) <= MAX_PNG or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("校准 PNG 超过 8 MiB 或与已登记的图片不一致。")
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if (image.mode != "RGBA" or image.size[0] != image.size[1] or not 2 <= image.size[0] <= 2048
                    or getattr(image, "n_frames", 1) != 1 or image.getchannel("A").getextrema() != (0, 255)):
                raise ValueError("需要正方形 RGBA PNG，包含不透明前景与透明背景。")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError("无法读取校准 RGBA PNG。") from error
    return data


def bound_input(worker, store, job):
    workflow = job["workflow"]
    if set(workflow) != {"operation", "adapterId", "configId", "sourceAssetPath", "viewAssetPaths", "parameters"}:
        raise ValueError("缺少 Pixal3D 校准六视角、适配器或参数快照。")
    runtime, calibrations, runtime_id = configuration(worker)
    project = job["projectId"]
    calibration = _calibration(calibrations, project)
    ident = project_identity(runtime_id, project, calibration)
    if workflow["adapterId"] != ADAPTER or workflow["configId"] != ident:
        raise ValueError("Pixal3D 执行器或本地配置已变化，请刷新能力后重新提交。")
    params = parameters(workflow["parameters"])
    doc = store.get(project)
    graph = doc["canvas"]
    nodes = {n["id"]: n for n in graph["nodes"]}
    node = nodes.get(job["nodeId"], {})
    data = node.get("data", {})
    run = data.get("nativeRun") or {}
    paths = workflow["viewAssetPaths"]
    if (node.get("type") != "native3d" or data.get("operation") != OPERATION or data.get("adapterId") != ADAPTER
            or not job.get("requestId") or run.get("opId") != job["requestId"]
            or parameters(data.get("nativeParameters")) != params
            or any(run.get(k) != workflow[k] for k in ("adapterId", "configId", "sourceAssetPath", "viewAssetPaths", "parameters"))
            or not isinstance(paths, list) or len(paths) != 6
            or any(not isinstance(p, str) or not ASSET.fullmatch(p) for p in paths)
            or len(set(paths)) != 6 or paths[0] != workflow["sourceAssetPath"]):
        raise ValueError("Pixal3D 请求与已保存的处理节点、适配器或输入不匹配。")
    registered = {a["path"]: a["sha256"] for a in doc["assets"]}
    target = [edge for edge in graph["edges"] if edge["target"] == node["id"]]
    if len(target) != len(PORTS):
        raise ValueError("请为六个校准端口各保存一条图片连接。")
    for port, path, frame in zip(PORTS, paths, calibration["frames"]):
        edges = [edge for edge in target if edge.get("targetHandle") == port and edge.get("sourceHandle") == "ref"]
        source = nodes.get(edges[0]["source"], {}) if len(edges) == 1 else {}
        image = source.get("data", {})
        digest = ASSET.fullmatch(path)[1]
        if (source.get("type") != "media" or image.get("kind") != "image" or image.get("mediaRole") == "mask"
                or image.get("assetPath") != path or registered.get(path) != digest or frame["sourceSha256"] != digest
                or (port == PORTS[0] and run.get("sourceId") != source.get("id"))):
            raise ValueError("六视角端口顺序或图片与项目校准不一致。")
        _png(store.asset_file(project, path), digest)
    return {"assetPath": paths[0], "sha256": ASSET.fullmatch(paths[0])[1], "viewAssetPaths": paths,
            "configId": ident}, params, runtime, calibration


def stage(worker, store, job, source, params, runtime, calibration):
    worker_id = "n3d_" + uuid.uuid4().hex
    directory = worker.root / worker_id
    views = directory / "views"
    views.mkdir(parents=True)
    for index, (path, frame) in enumerate(zip(source["viewAssetPaths"], calibration["frames"])):
        name = f"view-{index}.png"
        (views / name).write_bytes(_png(store.asset_file(job["projectId"], path), frame["sourceSha256"]))
        frame["file_path"] = name
    atomic_write_json(views / "transforms.json", calibration)
    record = dict(id=worker_id, opId=job["executionId"], projectId=job["projectId"], nodeId=job["nodeId"],
                  operation=OPERATION, adapterId=ADAPTER, source=source, parameters=params, fingerprint=source["configId"],
                  status="queued", stage="queued", progress=0)
    atomic_write_json(directory / "runtime.json", {k: runtime[k] for k in ("pythonExecutable", "timeoutSeconds")})
    atomic_write_json(directory / "request.json", dict(record, common=runtime["common"], setup=runtime["setup"]))
    with worker.lock:
        worker.jobs[worker_id] = record
        worker._persist(record)
    return record


def verify_result(result, source, files):
    metadata = result.get("metadata", {})
    proof = metadata.get("generation", {})
    model, proxy = (files.get(name, {}) for name in ("model.glb", "proxy.glb"))
    if (set(files) != {"model.glb", "proxy.glb"} or metadata.get("sourceSha256") != source["sha256"]
            or metadata.get("configId") != source["configId"] or metadata.get("adapterId") != ADAPTER
            or type(proof.get("triangles")) is not int or not 4 <= proof["triangles"] <= 3000000
            or proof.get("provider") != "pixal3d-multiview" or proof.get("kind") != "textured-multiview"
            or proof.get("inferenceSha256") != ENTRY_SHA or proof.get("modelRevision") != MODEL_REVISION
            or proof.get("textureCheckpointSha256") != _rows(TEXTURE)[0]["sha256"]
            or proof.get("numViews") != 6
            or proof.get("inputViewSha256") != [ASSET.fullmatch(path)[1] for path in source["viewAssetPaths"]]
            or proof.get("textureSampled") is not True or not proof.get("materialCount")
            or model.get("role") != "model" or proxy.get("role") != "proxy"
            or not re.fullmatch("[a-f0-9]{64}", model.get("sha256", ""))
            or model["sha256"] != proxy.get("sha256")):
        raise ValueError("Pixal3D 六视角、官方适配器或模型文件与回执不匹配。")
