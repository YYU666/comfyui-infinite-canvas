"""GPU benchmark runner for RefMuse Qwen 2.1 P1 (Exp-3) acceleration experiments.

Compares P1 speed tiers across both 512x672 (T04B N1 / Exp-0~2 lock) and 1024x1024:
  - exp3_standard:      P0 resident + INT8 ConvRot (Triton) + SageAttention2 (standard fidelity, FBCache off)
  - exp3_fast_fbcache:  P0 resident + INT8 ConvRot (Triton) + SageAttention2 + FirstBlockCache (fast tier)
  - optional baselines: exp0_baseline (cold SDPA) and exp2_p0_pytorch (P0 resident + PyTorch INT8 ConvRot)

Includes 4-region review crop extraction and full-image + per-region MAE/PSNR metrics.
Use --dry-run on pure CPU (CUDA_VISIBLE_DEVICES=-1) to validate the full plan without touching GPU.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from native_qwen_acceleration import DEFAULT_FBCACHE_OPTIONS
from native_qwen_recipe import ENCODER, NATIVE_PROFILE, REALISM, STANDARD, VAE, reference_size
from scripts.bench_qwen_p0 import DEFAULT_RECIPE, _make_qwen_request, _setup_project, compare_images

RESOLUTION_PRESETS = {
    "512x672": {"label": "512x672", "width": 512, "height": 672, "resolution": 576},
    "1024x1024": {"label": "1024x1024", "width": 1024, "height": 1024, "resolution": 1024},
}

DEFAULT_REVIEW_CROPS = (
    {"name": "face_upper", "description": "头部/五官/发丝细节区", "box_norm": [0.25, 0.08, 0.75, 0.42]},
    {"name": "center_subject", "description": "主体服装与中心细节区", "box_norm": [0.25, 0.35, 0.75, 0.70]},
    {"name": "edge_contour", "description": "边缘轮廓与材质过渡区", "box_norm": [0.05, 0.25, 0.40, 0.65]},
    {"name": "lower_bg", "description": "下半部与背景纹理区", "box_norm": [0.55, 0.60, 0.95, 0.95]},
)

ALL_EXPERIMENT_NAMES = ("exp0_baseline", "exp2_p0_pytorch", "exp3_standard", "exp3_fast_fbcache")
DEFAULT_EXP3_NAMES = ("exp3_standard", "exp3_fast_fbcache")


def parse_resolution_list(raw: str) -> list[dict]:
    items = [part.strip().lower() for part in str(raw).split(",") if part.strip()]
    if not items:
        raise ValueError("At least one resolution preset is required.")
    resolved = []
    for item in items:
        if item in RESOLUTION_PRESETS:
            preset = dict(RESOLUTION_PRESETS[item])
        elif "x" in item:
            w_str, h_str = item.split("x", 1)
            w, h = int(w_str), int(h_str)
            if w < 64 or h < 64 or w % 32 != 0 or h % 32 != 0:
                raise ValueError(f"Custom resolution {item!r} must be >= 64 and divisible by 32.")
            preset = {"label": f"{w}x{h}", "width": w, "height": h, "resolution": round(math.sqrt(w * h))}
        else:
            raise ValueError(f"Unsupported resolution spec: {item!r}")
        mapped = reference_size(preset["width"], preset["height"], preset["resolution"])
        if mapped != (preset["width"], preset["height"]):
            preset["resolution"] = 0
            mapped = reference_size(preset["width"], preset["height"], 0)
        if mapped != (preset["width"], preset["height"]):
            raise ValueError(f"Resolution {preset['label']} mapped unexpectedly to {mapped}.")
        resolved.append(preset)
    return resolved


def resolve_crop_boxes(width: int, height: int, specs=DEFAULT_REVIEW_CROPS) -> list[dict]:
    """Resolve 4-region review crops (normalized ratios or explicit pixel boxes) to integer bounds."""
    boxes = []
    for spec in specs:
        name = str(spec["name"])
        desc = str(spec.get("description", name))
        if "box_px" in spec and spec["box_px"] is not None:
            x0, y0, x1, y1 = [int(v) for v in spec["box_px"]]
        else:
            nx0, ny0, nx1, ny1 = [float(v) for v in spec["box_norm"]]
            x0 = int(round(nx0 * width))
            y0 = int(round(ny0 * height))
            x1 = int(round(nx1 * width))
            y1 = int(round(ny1 * height))
        x0 = max(0, min(width - 1, x0))
        y0 = max(0, min(height - 1, y0))
        x1 = max(x0 + 1, min(width, x1))
        y1 = max(y0 + 1, min(height, y1))
        boxes.append({
            "name": name,
            "description": desc,
            "box_px": [x0, y0, x1, y1],
            "width": x1 - x0,
            "height": y1 - y0,
        })
    return boxes


def extract_review_crops(image_path: Path, crops_dir: Path, boxes: list[dict], *, prefix: str = "") -> dict[str, str]:
    """Save 4-region review crop PNGs for visual fidelity inspection."""
    from PIL import Image

    crops_dir.mkdir(parents=True, exist_ok=True)
    saved = {}
    with Image.open(image_path) as img:
        rgb = img.convert("RGB")
        for box in boxes:
            x0, y0, x1, y1 = box["box_px"]
            crop = rgb.crop((x0, y0, x1, y1))
            fname = f"{prefix}{box['name']}.png"
            out_path = crops_dir / fname
            crop.save(out_path, format="PNG")
            saved[box["name"]] = str(out_path)
    return saved


def compare_images_with_regions(
    reference_path: Path,
    candidate_path: Path,
    boxes: list[dict],
    *,
    crops_dir: Path | None = None,
    prefix: str = "",
) -> dict:
    """Compute full-image and 4-region MAE/max-abs/PSNR and optionally emit review crops."""
    import numpy as np
    from PIL import Image

    full = compare_images(reference_path, candidate_path)
    with Image.open(reference_path) as ref_im, Image.open(candidate_path) as cand_im:
        ref_arr = np.asarray(ref_im.convert("RGB"), dtype=np.float32)
        cand_arr = np.asarray(cand_im.convert("RGB"), dtype=np.float32)

    regions = {}
    for box in boxes:
        x0, y0, x1, y1 = box["box_px"]
        r_slice = ref_arr[y0:y1, x0:x1]
        c_slice = cand_arr[y0:y1, x0:x1]
        diff = np.abs(r_slice - c_slice)
        mae = float(diff.mean())
        max_abs = float(diff.max())
        mse = float(((r_slice - c_slice) ** 2).mean())
        psnr = float("inf") if mse == 0.0 else float(10.0 * math.log10((255.0 ** 2) / mse))
        regions[box["name"]] = {
            "box_px": list(box["box_px"]),
            "mae_u8": round(mae, 6),
            "max_abs_diff_u8": round(max_abs, 6),
            "psnr_db": None if math.isinf(psnr) else round(psnr, 4),
        }

    result = {"full": full, "regions": regions}
    if crops_dir is not None:
        result["candidate_crops"] = extract_review_crops(candidate_path, crops_dir, boxes, prefix=prefix)
    return result


def _load_crop_specs(crop_spec_path: Path | None):
    if crop_spec_path is None:
        return list(DEFAULT_REVIEW_CROPS)
    loaded = json.loads(Path(crop_spec_path).read_text(encoding="utf-8"))
    if not isinstance(loaded, list) or len(loaded) != 4:
        raise ValueError("crop-spec JSON must contain a list of 4 review region definitions.")
    return loaded


def _select_experiments(exp_arg: str, include_baselines: bool) -> list[str]:
    if exp_arg == "all":
        return list(ALL_EXPERIMENT_NAMES) if include_baselines else list(DEFAULT_EXP3_NAMES)
    if exp_arg == "all_with_baselines":
        return list(ALL_EXPERIMENT_NAMES)
    names = [part.strip() for part in exp_arg.split(",") if part.strip()]
    unknown = [n for n in names if n not in ALL_EXPERIMENT_NAMES]
    if unknown:
        raise ValueError(f"Unknown experiment(s): {unknown}. Allowed: {list(ALL_EXPERIMENT_NAMES)}")
    return names


def build_p1_experiment_plan(args: argparse.Namespace) -> dict:
    """Assemble Exp-3 benchmark plan across resolutions, speed tiers, and 4-region crops."""
    resolutions = parse_resolution_list(args.resolutions)
    crop_specs = _load_crop_specs(args.crop_spec)
    selected = _select_experiments(args.exp, args.include_baselines)

    worker_script = str(ROOT / "native_h3_worker.py")
    base_cmd = [
        str(args.python), "-I", "-B", "-X", "utf8",
        worker_script, str(args.engine), "<host_pid>",
    ]

    common_env = {
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "REFMUSE_QWEN_IMAGE": "1",
        "REFMUSE_H3_IMAGE_PYTHON": str(args.python),
        "REFMUSE_H3_IMAGE_ENGINE": str(args.engine),
        "REFMUSE_H3_IMAGE_MODELS": str(args.models),
        "REFMUSE_IMAGE_BENCHMARK_CHILD": "1",
    }
    if args.text_encoders:
        common_env["REFMUSE_H3_IMAGE_TEXT_ENCODERS"] = str(args.text_encoders)
    if os.environ.get("TRITON_CACHE_DIR"):
        common_env["TRITON_CACHE_DIR"] = str(os.environ["TRITON_CACHE_DIR"])

    fbcache_opts = {
        "rel_threshold": float(args.fbcache_threshold),
        "warmup_steps": int(args.fbcache_warmup),
        "max_consecutive_skips": int(args.fbcache_max_skip),
    }

    specs = {
        "exp0_baseline": {
            "name": "exp0_baseline",
            "title": "Cold-start SDPA baseline (fidelity anchor)",
            "runs": args.baseline_runs,
            "persistent": False,
            "speed_mode": "standard",
            "worker_command": list(base_cmd),
            "env": {
                **common_env,
                "REFMUSE_QWEN_PERSISTENT_WORKER": "0",
                "REFMUSE_QWEN_INT8_CONVROT_FAST": "0",
                "REFMUSE_QWEN_INT8_CONVROT_TRITON": "0",
                "REFMUSE_QWEN_ATTENTION_BACKEND": "sdpa",
                "REFMUSE_QWEN_FUSED_ELEMENTWISE": "0",
                "REFMUSE_QWEN_SPEED_MODE": "standard",
                "REFMUSE_QWEN_KEEP_DIT_ON_DECODE": "0",
            },
            "expected_checks": ["reference_anchor_sha256", "sdpa_active"],
        },
        "exp2_p0_pytorch": {
            "name": "exp2_p0_pytorch",
            "title": "P0 resident + PyTorch INT8 ConvRot + SDPA (P0 anchor)",
            "runs": args.runs,
            "persistent": True,
            "speed_mode": "standard",
            "worker_command": [*base_cmd, "--daemon"],
            "env": {
                **common_env,
                "REFMUSE_QWEN_PERSISTENT_WORKER": "1",
                "REFMUSE_QWEN_IDLE_OFFLOAD_SECONDS": str(args.idle_offload_seconds),
                "REFMUSE_QWEN_INT8_CONVROT_FAST": "1",
                "REFMUSE_QWEN_INT8_CONVROT_TRITON": "0",
                "REFMUSE_QWEN_ATTENTION_BACKEND": "sdpa",
                "REFMUSE_QWEN_FUSED_ELEMENTWISE": "0",
                "REFMUSE_QWEN_SPEED_MODE": "standard",
                "REFMUSE_QWEN_KEEP_DIT_ON_DECODE": "1",
            },
            "expected_checks": ["p0_speed_anchor", "int8_convrot_pytorch_hits", "sdpa_active"],
        },
        "exp3_standard": {
            "name": "exp3_standard",
            "title": "Exp-3 Standard: P0 resident + INT8 ConvRot (Triton) + SageAttention2 (FBCache off)",
            "runs": args.runs,
            "persistent": True,
            "speed_mode": "standard",
            "worker_command": [*base_cmd, "--daemon"],
            "env": {
                **common_env,
                "REFMUSE_QWEN_PERSISTENT_WORKER": "1",
                "REFMUSE_QWEN_IDLE_OFFLOAD_SECONDS": str(args.idle_offload_seconds),
                "REFMUSE_QWEN_INT8_CONVROT_FAST": "1",
                "REFMUSE_QWEN_INT8_CONVROT_TRITON": "1",
                "REFMUSE_QWEN_ATTENTION_BACKEND": args.attention_backend,
                "REFMUSE_QWEN_FUSED_ELEMENTWISE": "1" if args.fused_elementwise else "0",
                "REFMUSE_QWEN_SPEED_MODE": "standard",
                "REFMUSE_QWEN_KEEP_DIT_ON_DECODE": "1",
            },
            "expected_checks": [
                "int8_convrot_triton_hits_or_safe_fallback",
                "sage2_active_or_safe_sdpa_fallback",
                "fbcache_disabled",
                "four_region_mae_psnr",
            ],
        },
        "exp3_fast_fbcache": {
            "name": "exp3_fast_fbcache",
            "title": "Exp-3 Fast: P0 resident + INT8 ConvRot (Triton) + SageAttention2 + FirstBlockCache",
            "runs": args.runs,
            "persistent": True,
            "speed_mode": "fast",
            "fbcache_options": fbcache_opts,
            "worker_command": [*base_cmd, "--daemon"],
            "env": {
                **common_env,
                "REFMUSE_QWEN_PERSISTENT_WORKER": "1",
                "REFMUSE_QWEN_IDLE_OFFLOAD_SECONDS": str(args.idle_offload_seconds),
                "REFMUSE_QWEN_INT8_CONVROT_FAST": "1",
                "REFMUSE_QWEN_INT8_CONVROT_TRITON": "1",
                "REFMUSE_QWEN_ATTENTION_BACKEND": args.attention_backend,
                "REFMUSE_QWEN_FUSED_ELEMENTWISE": "1" if args.fused_elementwise else "0",
                "REFMUSE_QWEN_SPEED_MODE": "fast",
                "REFMUSE_QWEN_FBCACHE_THRESHOLD": str(fbcache_opts["rel_threshold"]),
                "REFMUSE_QWEN_FBCACHE_WARMUP": str(fbcache_opts["warmup_steps"]),
                "REFMUSE_QWEN_FBCACHE_MAX_SKIP": str(fbcache_opts["max_consecutive_skips"]),
                "REFMUSE_QWEN_KEEP_DIT_ON_DECODE": "1",
            },
            "expected_checks": [
                "int8_convrot_triton_hits_or_safe_fallback",
                "sage2_active_or_safe_sdpa_fallback",
                "fbcache_enabled",
                "four_region_mae_psnr",
            ],
        },
    }

    resolution_plans = []
    for res in resolutions:
        boxes = resolve_crop_boxes(res["width"], res["height"], crop_specs)
        resolution_plans.append({
            **res,
            "review_crops": boxes,
        })

    recipe = {
        "label": "P1-Exp3-Qwen21-Standard-vs-Fast",
        "steps": DEFAULT_RECIPE["steps"],
        "sampler": DEFAULT_RECIPE["sampler"],
        "scheduler": DEFAULT_RECIPE["scheduler"],
        "cfg": DEFAULT_RECIPE["cfg"],
        "seed": args.seed,
        "lora_strength": args.lora_strength,
        "qwen_native_profile": NATIVE_PROFILE,
        "prompt": args.prompt,
        "prompt_sha256": hashlib.sha256(args.prompt.encode("utf-8")).hexdigest(),
        "references": [str(p) for p in args.reference],
        "weights": {
            "dit": STANDARD,
            "encoder": ENCODER,
            "vae": VAE,
            "lora": REALISM if args.lora_strength else None,
        },
    }

    return {
        "version": 1,
        "suite": "p1_exp3",
        "dry_run": bool(args.dry_run),
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
        "output_dir": str(args.output_dir),
        "recipe": recipe,
        "resolutions": resolution_plans,
        "fbcache_options": fbcache_opts,
        "experiments": [specs[name] for name in selected],
    }


def _make_p1_qwen_request(store, project_id: str, recipe: dict, ref_assets: list[str], speed_mode: str) -> dict:
    req = _make_qwen_request(store, project_id, recipe, ref_assets)
    if speed_mode == "fast":
        doc = store.get(project_id)
        generator = next(node for node in doc["canvas"]["nodes"] if node["id"] == "generator")
        generator["data"]["qwenSpeedMode"] = "fast"
        generator["data"]["nativeQwenRun"]["qwenSpeedMode"] = "fast"
        store.save(project_id, doc, doc["revision"])
        req["workflow"]["speedMode"] = {"mode": "fast"}
    return req


def _make_disposable_reference(width: int, height: int, out_path: Path) -> Path:
    from PIL import Image

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), (168, 132, 114))
    img.save(out_path, format="PNG")
    return out_path


def run_live_p1_experiments(plan: dict, args: argparse.Namespace) -> dict:
    """Execute Exp-3 matrix on GPU via UnifiedNativeQueue with 4-region crop capture."""
    if os.environ.get("CUDA_VISIBLE_DEVICES") == "-1":
        raise RuntimeError("Live GPU benchmark refuses to run when CUDA_VISIBLE_DEVICES=-1.")

    from gpu_lease import GpuLeases, physical_device
    from native_h3_image import NativeImageAdapter
    from project_store import ProjectStore
    from unified_native_queue import UnifiedNativeQueue

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    results = {
        "version": 1,
        "suite": "p1_exp3",
        "recipe": plan["recipe"],
        "resolutions": {},
    }

    for res_plan in plan["resolutions"]:
        res_label = res_plan["label"]
        res_dir = out_dir / res_label
        res_recipe = {
            **plan["recipe"],
            "width": res_plan["width"],
            "height": res_plan["height"],
            "resolution": res_plan["resolution"],
        }
        boxes = res_plan["review_crops"]
        if args.reference:
            ref_paths = [Path(p) for p in args.reference]
        else:
            ref_paths = [_make_disposable_reference(
                res_plan["width"], res_plan["height"], res_dir / "fixtures" / f"synthetic_{res_label}.png",
            )]

        anchor_image: Path | None = None
        exp_results = {}
        for exp in plan["experiments"]:
            exp_name = exp["name"]
            exp_root = res_dir / exp_name
            runtime_dir = exp_root / "runtime"
            runtime_dir.mkdir(parents=True, exist_ok=True)
            store = ProjectStore(exp_root / "projects")
            leases = GpuLeases(runtime_dir / "leases", probe_legacy_comfy=False)
            saved_env = dict(os.environ)
            os.environ.update(exp["env"])
            os.environ["REFMUSE_IMAGE_BENCHMARK_QUEUE_DIR"] = str(runtime_dir)
            os.environ["REFMUSE_IMAGE_BENCHMARK_BUILD"] = f"p1-{res_label}-{exp_name}"
            driver = NativeImageAdapter(
                store,
                str(args.python),
                str(args.engine),
                str(args.models),
                runtime_dir / "qwen",
                text_root=str(args.text_encoders) if args.text_encoders else None,
            )
            queue = UnifiedNativeQueue(
                runtime_dir / "unified-queue.json",
                drivers={"native-h3-image": driver},
                leases=leases,
                device=physical_device,
                poll_interval=0.05,
            )
            run_records = []
            try:
                project_id, ref_assets = _setup_project(store, ref_paths)
                queue.start()
                for run_idx in range(1, exp["runs"] + 1):
                    req = _make_p1_qwen_request(store, project_id, res_recipe, ref_assets, exp["speed_mode"])
                    t0 = time.perf_counter()
                    queued = queue.enqueue(req)
                    while True:
                        job = queue.get(queued["id"])
                        if job["status"] in {"done", "error", "cancelled"}:
                            break
                        time.sleep(0.1)
                    wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    if job["status"] != "done":
                        raise RuntimeError(f"{res_label}/{exp_name} run {run_idx} failed: {job.get('error')}")
                    exec_id = job["executionId"]
                    receipt_path = runtime_dir / "image-benchmark" / f"{exec_id}.json"
                    receipt = json.loads(receipt_path.read_bytes()) if receipt_path.is_file() else {}
                    attempt = receipt.get("attempt") or {}
                    out_png = store.native_output_folder(project_id) / f"H3_Image_{exec_id}.png"
                    from PIL import Image as _PilImage
                    with _PilImage.open(out_png) as _im:
                        actual_w, actual_h = _im.size
                    active_boxes = boxes if (actual_w, actual_h) == (res_plan["width"], res_plan["height"]) else resolve_crop_boxes(actual_w, actual_h, _load_crop_specs(args.crop_spec))
                    crops_dir = exp_root / "review_crops" / f"run{run_idx}"
                    crops = extract_review_crops(out_png, crops_dir, active_boxes, prefix=f"{exp_name}_run{run_idx}_")
                    record = {
                        "run": run_idx,
                        "execution_id": exec_id,
                        "wall_ms": wall_ms,
                        "output_size": [actual_w, actual_h],
                        "output_png": str(out_png),
                        "receipt_path": str(receipt_path),
                        "review_crops": crops,
                        "timing": attempt.get("timing"),
                        "vram": attempt.get("vram"),
                        "reference_paths": attempt.get("reference_paths"),
                        "dit_offload_skipped": attempt.get("dit_offload_skipped"),
                        "cache_hits": attempt.get("cache_hits"),
                        "int8_convrot": attempt.get("int8_convrot"),
                        "attention_backend": attempt.get("attention_backend"),
                        "speed_mode": attempt.get("speed_mode"),
                        "fused_elementwise": attempt.get("fused_elementwise"),
                    }
                    if anchor_image is None and run_idx == 1:
                        anchor_image = out_png
                    elif anchor_image is not None and out_png.is_file():
                        record["vs_anchor"] = compare_images_with_regions(anchor_image, out_png, active_boxes)
                    run_records.append(record)
            finally:
                queue.stop()
                driver.release_gpu_resources(reason=f"bench_{res_label}_{exp_name}_done")
                store.close()
                os.environ.clear()
                os.environ.update(saved_env)

            exp_results[exp_name] = {
                "title": exp["title"],
                "speed_mode": exp["speed_mode"],
                "runs": run_records,
            }

        results["resolutions"][res_label] = {
            "width": res_plan["width"],
            "height": res_plan["height"],
            "resolution": res_plan["resolution"],
            "review_crops": boxes,
            "experiments": exp_results,
        }

    summary_path = out_dir / "summary-p1.json"
    summary_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--exp",
        default="all",
        help="Experiments to run: 'all' (exp3_standard+exp3_fast_fbcache), 'all_with_baselines', or comma-separated names.",
    )
    parser.add_argument(
        "--include-baselines",
        action="store_true",
        help="Include exp0_baseline and exp2_p0_pytorch when --exp all is selected.",
    )
    parser.add_argument(
        "--resolutions",
        default="512x672,1024x1024",
        help="Comma-separated resolutions (default: 512x672,1024x1024).",
    )
    parser.add_argument(
        "--attention-backend",
        default="sage2",
        choices=("sage2", "auto", "sage", "flash", "sdpa"),
        help="Attention backend requested for exp3_* runs (default: sage2, auto-falls back to sdpa if unavailable).",
    )
    parser.add_argument(
        "--fused-elementwise",
        action="store_true",
        help="Opt-in to PotionUI native_fused_elementwise Triton kernels during exp3_* runs.",
    )
    parser.add_argument(
        "--fbcache-threshold",
        type=float,
        default=DEFAULT_FBCACHE_OPTIONS["rel_threshold"],
        help="FirstBlockCache relative change threshold for exp3_fast_fbcache (default: 0.08).",
    )
    parser.add_argument(
        "--fbcache-warmup",
        type=int,
        default=DEFAULT_FBCACHE_OPTIONS["warmup_steps"],
        help="FirstBlockCache warmup steps (default: 4).",
    )
    parser.add_argument(
        "--fbcache-max-skip",
        type=int,
        default=DEFAULT_FBCACHE_OPTIONS["max_consecutive_skips"],
        help="FirstBlockCache max consecutive skipped steps (default: 3).",
    )
    parser.add_argument(
        "--crop-spec",
        type=Path,
        default=None,
        help="Optional JSON file overriding the 4-region review crop definitions.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate plan, resolutions, 4-region crops, and env switches on CPU without touching GPU.",
    )
    parser.add_argument("--python", type=Path, required=True, help="Path to standalone worker Python executable.")
    parser.add_argument("--engine", type=Path, required=True, help="Path to PotionUI native engine root.")
    parser.add_argument("--models", type=Path, required=True, help="Path to models root.")
    parser.add_argument("--text-encoders", type=Path, default=None, help="Optional separate text_encoders directory.")
    parser.add_argument("--output-dir", type=Path, required=True, help="Output directory for plans/receipts/crops.")
    parser.add_argument("--reference", type=Path, action="append", default=[], help="Reference image path(s).")
    parser.add_argument("--prompt", type=str, default=DEFAULT_RECIPE["prompt"], help="Edit prompt.")
    parser.add_argument("--seed", type=int, default=DEFAULT_RECIPE["seed"], help="Deterministic seed.")
    parser.add_argument("--lora-strength", type=float, default=None, help="Optional Realism LoRA strength.")
    parser.add_argument("--runs", type=int, default=2, help="Consecutive runs per persistent experiment (default: 2).")
    parser.add_argument("--baseline-runs", type=int, default=1, help="Runs for cold exp0_baseline (default: 1).")
    parser.add_argument("--idle-offload-seconds", type=float, default=120.0, help="Idle offload timeout.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    plan = build_p1_experiment_plan(args)
    if args.dry_run:
        out_dir = Path(args.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "dry-run-plan.json").write_text(
            json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    summary = run_live_p1_experiments(plan, args)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
