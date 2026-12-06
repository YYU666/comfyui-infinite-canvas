"""Minimal GPU benchmark runner for RefMuse Qwen 2.1 P0 native speed experiments.

Matches the T04B N1 "人像2" recipe lock (512x672, 40 steps, Euler/simple, CFG 1, seed 0)
and uses the shipped UnifiedNativeQueue + NativeImageAdapter + image_benchmark_capture stack.

Experiments:
  exp0: Cold-start baseline + REFMUSE_QWEN_CONVROT_CACHE_MIB=0 per-step CUDA breakdown.
  exp1: P0-a persistent worker + smart skip dit.offload() + pre-check referenceCache
        (verifies warm speedup and 100% bit-exact SHA-256 parity against exp0).
  exp2: P0-a + P0-b native INT8 ConvRot fast path
        (verifies cold/warm speedup and RGB pixel MAE fidelity against exp0).

Use --dry-run on pure CPU (CUDA_VISIBLE_DEVICES=-1) to validate arguments, recipe lock,
environment switches, and command assembly without touching any GPU.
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

from native_qwen_recipe import ENCODER, NATIVE_PREFIX, NATIVE_PROFILE, REALISM, STANDARD, VAE, reference_size

DEFAULT_RECIPE = {
    "label": "T04B-N1-portrait2",
    "width": 512,
    "height": 672,
    "resolution": 576,
    "steps": 40,
    "sampler": "euler",
    "scheduler": "simple",
    "cfg": 1,
    "seed": 0,
    "profile": NATIVE_PROFILE,
    "prompt": "保持<image1>人物身份、五官、发型和服装细节，自然柔光人像摄影质感，画面清晰干净。",
}


def build_experiment_plan(args: argparse.Namespace) -> dict:
    """Assemble experiment environment switches, recipe lock, and command specifications."""
    target_size = reference_size(DEFAULT_RECIPE["width"], DEFAULT_RECIPE["height"], args.resolution)
    if target_size != (DEFAULT_RECIPE["width"], DEFAULT_RECIPE["height"]):
        raise ValueError(
            f"Resolution {args.resolution} maps 512x672 to {target_size}, expected (512, 672)."
        )

    selected = ["exp0", "exp1", "exp2"] if args.exp == "all" else [args.exp]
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

    specs = {
        "exp0": {
            "name": "exp0",
            "title": "Baseline + ConvRot step CUDA breakdown (cold-start)",
            "runs": args.exp0_runs,
            "persistent": False,
            "worker_command": list(base_cmd),
            "env": {
                **common_env,
                "REFMUSE_QWEN_CONVROT_CACHE_MIB": "0",
                "REFMUSE_QWEN_PERSISTENT_WORKER": "0",
                "REFMUSE_QWEN_INT8_CONVROT_FAST": "0",
                "REFMUSE_QWEN_KEEP_DIT_ON_DECODE": "0",
            },
            "expected_checks": ["per_step_cuda_breakdown", "reference_baseline_sha256"],
        },
        "exp1": {
            "name": "exp1",
            "title": "P0-a persistent worker + skip dit.offload + precheck referenceCache",
            "runs": args.runs,
            "persistent": True,
            "worker_command": [*base_cmd, "--daemon"],
            "env": {
                **common_env,
                "REFMUSE_QWEN_PERSISTENT_WORKER": "1",
                "REFMUSE_QWEN_IDLE_OFFLOAD_SECONDS": str(args.idle_offload_seconds),
                "REFMUSE_QWEN_INT8_CONVROT_FAST": "0",
                "REFMUSE_QWEN_KEEP_DIT_ON_DECODE": "1",
            },
            "expected_checks": ["warm_speedup", "bit_exact_sha256_vs_exp0", "reference_whole_hit"],
        },
        "exp2": {
            "name": "exp2",
            "title": "P0-a + P0-b native INT8 ConvRot fast path",
            "runs": args.runs,
            "persistent": True,
            "worker_command": [*base_cmd, "--daemon"],
            "env": {
                **common_env,
                "REFMUSE_QWEN_PERSISTENT_WORKER": "1",
                "REFMUSE_QWEN_IDLE_OFFLOAD_SECONDS": str(args.idle_offload_seconds),
                "REFMUSE_QWEN_INT8_CONVROT_FAST": "1",
                "REFMUSE_QWEN_KEEP_DIT_ON_DECODE": "1",
            },
            "expected_checks": ["cold_and_warm_speedup", "mae_fidelity_vs_exp0", "int8_convrot_hits"],
        },
    }

    recipe = {
        "label": DEFAULT_RECIPE["label"],
        "width": DEFAULT_RECIPE["width"],
        "height": DEFAULT_RECIPE["height"],
        "resolution": args.resolution,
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
        "dry_run": bool(args.dry_run),
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
        "output_dir": str(args.output_dir),
        "recipe": recipe,
        "experiments": [specs[name] for name in selected],
    }


def compare_images(reference_path: Path, candidate_path: Path) -> dict:
    """Compute exact SHA-256 match and RGB pixel MAE/max-abs/PSNR between two PNG outputs."""
    import numpy as np
    from PIL import Image

    ref_sha = hashlib.sha256(reference_path.read_bytes()).hexdigest()
    cand_sha = hashlib.sha256(candidate_path.read_bytes()).hexdigest()
    with Image.open(reference_path) as ref_im, Image.open(candidate_path) as cand_im:
        ref_arr = np.asarray(ref_im.convert("RGB"), dtype=np.float32)
        cand_arr = np.asarray(cand_im.convert("RGB"), dtype=np.float32)
    if ref_arr.shape != cand_arr.shape:
        raise ValueError(f"Output shape mismatch: {ref_arr.shape} vs {cand_arr.shape}")
    diff = np.abs(ref_arr - cand_arr)
    mae = float(diff.mean())
    max_abs = float(diff.max())
    mse = float(((ref_arr - cand_arr) ** 2).mean())
    psnr = float("inf") if mse == 0.0 else float(10.0 * math.log10((255.0 ** 2) / mse))
    return {
        "reference_sha256": ref_sha,
        "candidate_sha256": cand_sha,
        "bit_exact": ref_sha == cand_sha,
        "mae_u8": round(mae, 6),
        "max_abs_diff_u8": round(max_abs, 6),
        "psnr_db": None if math.isinf(psnr) else round(psnr, 4),
    }


def _make_qwen_request(store, project_id: str, recipe: dict, ref_assets: list[str]) -> dict:
    doc = store.get(project_id)
    req_id = os.urandom(16).hex()
    prompt = recipe["prompt"]
    if "<image1>" not in prompt:
        prompt = "Edit <image1>: " + prompt
    lora_strength = recipe["lora_strength"]
    generator = next(node for node in doc["canvas"]["nodes"] if node["id"] == "generator")
    marker = {
        "id": req_id,
        "seed": recipe["seed"],
        "resolution": recipe["resolution"],
        "references": ref_assets,
        "prompt": prompt,
        "loraStrength": lora_strength,
        "qwenNativeProfile": NATIVE_PROFILE,
    }
    generator["data"].update(
        mode="qwenEdit",
        qwenModel="standard",
        qwenNativeProfile=NATIVE_PROFILE,
        qwenCacheDevice="auto",
        qwenSteps=recipe["steps"],
        qwenRefResolution=recipe["resolution"],
        seed=recipe["seed"],
        randomSeed=False,
        prompt=prompt,
        imageLora="qwen21Realism" if lora_strength else "none",
        loraStrength=lora_strength if lora_strength else 0.6,
        nativeQwenRun=marker,
    )
    store.save(project_id, doc, doc["revision"])

    graph = {
        "model": {"class_type": "UNETLoader", "inputs": {"unet_name": STANDARD, "weight_dtype": "default"}},
        "text": {"class_type": "CLIPLoader", "inputs": {"clip_name": ENCODER, "type": "qwen_image", "device": "default"}},
        "vae": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
    }
    model_ref = ["model", 0]
    if lora_strength:
        graph["realism"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": model_ref, "lora_name": REALISM, "strength_model": lora_strength},
        }
        model_ref = ["realism", 0]
    links = {}
    for idx, asset in enumerate(ref_assets, 1):
        key = "source" if idx == 1 else "makeup" if idx == 2 else f"reference_{idx}"
        graph[key] = {"class_type": "LoadImage", "inputs": {"image": asset}}
        links[f"images.image_{idx}"] = [key, 0]
    graph["encode"] = {
        "class_type": "TextEncodeQwenImage21",
        "inputs": {
            "clip": ["text", 0],
            "vae": ["vae", 0],
            "prompt": prompt,
            "negative_prompt": "",
            "resolution": recipe["resolution"],
            **links,
        },
    }
    graph["sample"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": model_ref,
            "seed": recipe["seed"],
            "steps": recipe["steps"],
            "cfg": recipe["cfg"],
            "sampler_name": recipe["sampler"],
            "scheduler": recipe["scheduler"],
            "positive": ["encode", 0],
            "negative": ["encode", 1],
            "latent_image": ["encode", 2],
            "denoise": 1,
        },
    }
    graph["decode"] = {"class_type": "VAEDecode", "inputs": {"samples": ["sample", 0], "vae": ["vae", 0]}}
    graph["save"] = {"class_type": "SaveImage", "inputs": {"images": ["decode", 0], "filename_prefix": NATIVE_PREFIX}}
    return {
        "projectId": project_id,
        "nodeId": "generator",
        "requestId": req_id,
        "executor": "native-h3-image",
        "workflow": graph,
    }


def _setup_project(store, reference_paths: list[Path]):
    from PIL import Image

    doc = store.create("Qwen-P0-Bench")
    doc = store.open(doc["id"])
    nodes, edges, assets = [], [], []
    if not reference_paths:
        # Disposable deterministic 512x672 portrait-aspect fixture when no external image is supplied.
        raw = io.BytesIO()
        Image.new("RGB", (512, 672), (168, 132, 114)).save(raw, format="PNG")
        payloads = [("synthetic_portrait2.png", raw.getvalue())]
    else:
        payloads = [(path.name, path.read_bytes()) for path in reference_paths]

    for idx, (name, body) in enumerate(payloads):
        digest = hashlib.sha256(body).hexdigest()
        ext = Path(name).suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            ext = ".png"
        asset = f"assets/{digest}{ext}"
        target = store.root / doc["name"] / asset
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        node_id = f"ref_{idx + 1}"
        nodes.append({
            "id": node_id,
            "type": "media",
            "position": {"x": 0, "y": idx * 200},
            "data": {"kind": "image", "title": name, "assetPath": asset},
        })
        edges.append({
            "id": f"edge_{node_id}",
            "source": node_id,
            "sourceHandle": "ref",
            "target": "generator",
            "targetHandle": "references",
        })
        assets.append(asset)

    nodes.append({
        "id": "generator",
        "type": "generator",
        "position": {"x": 420, "y": 100},
        "data": {"mode": "qwenEdit", "qwenModel": "standard"},
    })
    doc["canvas"].update(nodes=nodes, edges=edges)
    doc = store.save(doc["id"], doc, doc["revision"])
    return doc["id"], assets


def run_live_experiments(plan: dict, args: argparse.Namespace) -> dict:
    """Execute scheduled experiments on the real GPU via UnifiedNativeQueue."""
    if os.environ.get("CUDA_VISIBLE_DEVICES") == "-1":
        raise RuntimeError("Live GPU benchmark refuses to run when CUDA_VISIBLE_DEVICES=-1.")

    from gpu_lease import GpuLeases, physical_device
    from native_h3_image import NativeImageAdapter
    from project_store import ProjectStore
    from unified_native_queue import UnifiedNativeQueue

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    results = {"version": 1, "recipe": plan["recipe"], "experiments": {}}
    exp0_image: Path | None = None

    for exp in plan["experiments"]:
        exp_name = exp["name"]
        exp_root = out_dir / exp_name
        runtime_dir = exp_root / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        store = ProjectStore(exp_root / "projects")
        leases = GpuLeases(runtime_dir / "leases", probe_legacy_comfy=False)
        saved_env = dict(os.environ)
        os.environ.pop("REFMUSE_QWEN_CONVROT_CACHE_MIB", None)
        os.environ.update(exp["env"])
        os.environ["REFMUSE_IMAGE_BENCHMARK_QUEUE_DIR"] = str(runtime_dir)
        os.environ["REFMUSE_IMAGE_BENCHMARK_BUILD"] = f"p0-{exp_name}"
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
            project_id, ref_assets = _setup_project(store, [Path(p) for p in args.reference])
            queue.start()
            for run_idx in range(1, exp["runs"] + 1):
                req = _make_qwen_request(store, project_id, plan["recipe"], ref_assets)
                t0 = time.perf_counter()
                queued = queue.enqueue(req)
                while True:
                    job = queue.get(queued["id"])
                    if job["status"] in {"done", "error", "cancelled"}:
                        break
                    time.sleep(0.1)
                wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                if job["status"] != "done":
                    raise RuntimeError(f"{exp_name} run {run_idx} failed: {job.get('error')}")
                exec_id = job["executionId"]
                receipt_path = runtime_dir / "image-benchmark" / f"{exec_id}.json"
                receipt = json.loads(receipt_path.read_bytes()) if receipt_path.is_file() else {}
                out_png = store.native_output_folder(project_id) / f"H3_Image_{exec_id}.png"
                record = {
                    "run": run_idx,
                    "execution_id": exec_id,
                    "wall_ms": wall_ms,
                    "output_png": str(out_png),
                    "receipt_path": str(receipt_path),
                    "timing": (receipt.get("attempt") or {}).get("timing"),
                    "vram": (receipt.get("attempt") or {}).get("vram"),
                    "reference_paths": (receipt.get("attempt") or {}).get("reference_paths"),
                    "dit_offload_skipped": (receipt.get("attempt") or {}).get("dit_offload_skipped"),
                    "cache_hits": (receipt.get("attempt") or {}).get("cache_hits"),
                    "int8_convrot": (receipt.get("attempt") or {}).get("int8_convrot"),
                }
                if exp_name == "exp0" and run_idx == 1:
                    exp0_image = out_png
                elif exp0_image is not None and out_png.is_file():
                    record["vs_exp0"] = compare_images(exp0_image, out_png)
                run_records.append(record)
        finally:
            queue.stop()
            driver.release_gpu_resources(reason=f"bench_{exp_name}_done")
            store.close()
            os.environ.clear()
            os.environ.update(saved_env)

        results["experiments"][exp_name] = {
            "title": exp["title"],
            "runs": run_records,
        }

    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exp", choices=("exp0", "exp1", "exp2", "all"), default="all",
                        help="Experiment subset to plan or run.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Validate arguments, recipe lock, and commands on CPU without touching GPU.")
    parser.add_argument("--python", type=Path, required=True,
                        help="Path to the standalone worker Python executable.")
    parser.add_argument("--engine", type=Path, required=True,
                        help="Path to the PotionUI native engine root.")
    parser.add_argument("--models", type=Path, required=True,
                        help="Path to the models root containing diffusion_models/text_encoders/vae/loras.")
    parser.add_argument("--text-encoders", type=Path, default=None,
                        help="Optional separate text_encoders directory.")
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="Directory for benchmark runs, receipts, and summary.json.")
    parser.add_argument("--reference", type=Path, action="append", default=[],
                        help="Reference image path(s) (repeatable; defaults to a 512x672 disposable fixture).")
    parser.add_argument("--prompt", type=str, default=DEFAULT_RECIPE["prompt"],
                        help="Edit prompt matching the T04B N1 portrait2 recipe.")
    parser.add_argument("--resolution", type=int, default=DEFAULT_RECIPE["resolution"],
                        help="Qwen reference resolution (576 or 0 preserves exact 512x672).")
    parser.add_argument("--seed", type=int, default=DEFAULT_RECIPE["seed"], help="Deterministic RNG seed.")
    parser.add_argument("--lora-strength", type=float, default=None,
                        help="Optional Realism LoRA strength (default None to exercise pure INT8 ConvRot fast path).")
    parser.add_argument("--runs", type=int, default=2,
                        help="Number of consecutive runs for exp1/exp2 (default 2: cold + warm).")
    parser.add_argument("--exp0-runs", type=int, default=1,
                        help="Number of runs for exp0 baseline (default 1).")
    parser.add_argument("--idle-offload-seconds", type=float, default=120.0,
                        help="Idle VRAM offload timeout for persistent worker experiments.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    plan = build_experiment_plan(args)
    if args.dry_run:
        out_dir = Path(args.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "dry-run-plan.json").write_text(
            json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    summary = run_live_experiments(plan, args)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
