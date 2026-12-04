"""One offline H3 text-video invocation in the explicitly configured engine Python."""
import json
import faulthandler
import importlib.util
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path


def encode_video_prompt(clip, plan):
    from native_h3_video_prompt import COMPAT, video_tokenizer
    if plan.get("promptDialect") != COMPAT:
        return clip.encode_prompt(plan["prompt"], "", do_classifier_free_guidance=False)
    # A worker owns one request. Let the engine manage device placement and
    # release this strong reference before acquiring the video model.
    encoder = clip.encoder
    original = encoder.tokenizer
    encoder.tokenizer = video_tokenizer(original, COMPAT)
    try:
        return clip.encode_prompt(plan["prompt"], "", do_classifier_free_guidance=False)
    finally:
        encoder.tokenizer = original


def generate_video(config, plan, run_id, progress):
    import torch

    # Optional per-worker allocator budget for Windows WDDM. GPU memory used
    # by the desktop is outside the worker's allocation, hence the live query.
    headroom = os.environ.get("REFMUSE_H3_VIDEO_HEADROOM_MIB")
    if headroom and config.get("device") == "cuda":
        reserve = int(headroom) * 1024**2
        free, total = torch.cuda.mem_get_info()
        if not 0 < reserve < free:
            raise ValueError("视频显存预留量超出当前可用显存。")
        # PotionUI consults its own process-local cap before choosing how
        # many weights to pin or move. Limit both sides before the first read.
        placement_total = total - reserve
        prior_cap = os.environ.get("POTIONUI_VRAM_CAP_GB")
        if prior_cap:
            placement_total = min(placement_total, int(float(prior_cap) * 1024**3))
        available = placement_total - (total - free)
        if available <= 0:
            raise ValueError("当前显存放置预算不足。")
        os.environ["POTIONUI_VRAM_CAP_GB"] = str(placement_total / 1024**3)
        torch.cuda.set_per_process_memory_fraction(available / total, 0)
        print(f"Physical GPU {total//2**20} MiB, placement total {placement_total//2**20} MiB, "
              f"CUDA allocator budget {available//2**20} MiB, headroom {reserve//2**20} MiB", flush=True)
        placement_log = logging.getLogger("src.pipelines.pipes._shared.generation.dit_placement")
        placement_log.setLevel(logging.DEBUG)
        placement_log.addHandler(logging.StreamHandler())

    from src.pipelines.contracts import PipeInput
    from src.pipelines.pipes.model_loader.minimax_h3.main import ModelLoaderMinimaxH3Pipe
    from src.pipelines.pipes.generator.video_minimax_h3.main import GeneratorMinimaxH3Pipe
    from src.platform.runtime.model_lifecycle.lifecycle import ModelLifecycle

    def report(event):
        step = getattr(event, "current_step_num", None)
        total = getattr(event, "total_steps", None)
        if isinstance(step, int) and isinstance(total, int) and 0 < step <= total:
            progress(f"音视频联合采样 · {step}/{total} 步", 35 + 50 * step // total)
            return
        state = getattr(event, "state", None)
        if isinstance(state, str) and state:
            progress(state[:140], 48)

    # The H3 bundle holds weak references. Its owner must span both pipes
    # and the intervening prompt encode, including under memory pressure.
    models = ModelLifecycle()
    with models.generation_lease(run_id):
        services = {"MODELS": models}
        conditioning = None
        if (sys.platform == "win32" and config.get("device") == "cuda"
                and torch.cuda.get_device_properties(0).total_memory <= 24 * 1024**3):
            from native_h3_linear import text_operators
            from native_h3_stream_text import encode_streamed_text
            from src.platform.runtime.native.kernels.operations import fp8_ops
            from src.platform.runtime.primitives.clip import ConditioningModel

            # The 32B encoder alone exceeds this card. Finish conditioning before
            # acquiring the DiT and VAEs, with the engine's text-video presentation.
            progress("逐层编码视频提示词", 6)
            embeds = encode_streamed_text(
                Path(config["text_encoder"]["file_path"]), plan["prompt"], text_operators(fp8_ops), "cuda",
                on_layer=lambda done, total: progress(f"视频提示词编码 · 第 {done} 层", 6 + 15 * done // total),
                prompt_dialect=plan.get("promptDialect"),
            )
            conditioning = ConditioningModel(plan["prompt"], "", embeds, {})
            progress("加载视频主模型、加速 LoRA 和音视频 VAE", 22)
        bundle = ModelLoaderMinimaxH3Pipe(config).process(PipeInput(input=services), lambda event: None).output
        if conditioning is None:
            progress("正在编码视频提示词", 20)
            conditioning = encode_video_prompt(bundle["text_encoder"], plan)
        cfg = dict(mode="video", resolution=f'{plan["width"]}x{plan["height"]}', frames=plan["frames"],
                   seed=plan["seed"], steps=plan["steps"], sampler=plan["sampler"], scheduler=plan["scheduler"],
                   video_sigma_shift=plan["shiftVideo"], audio_sigma_shift=plan["shiftAudio"], audio_source="generate",
                   decode=True, quantity=1)
        class CanvasVideoGenerator(GeneratorMinimaxH3Pipe):
            def _resolve_audio(self, *args, **kwargs):
                progress("解码生成音轨", 86)
                return super()._resolve_audio(*args, **kwargs)

            def _decode_video(self, *args, **kwargs):
                progress("解码视频帧", 89)
                frames = super()._decode_video(*args, **kwargs)
                progress("封装 MP4 并结束引擎作业", 93)
                return frames

        progress("音视频联合采样", 35)
        result = CanvasVideoGenerator(cfg).process(PipeInput(input={**services, "model": bundle["model"],
            "conditioning": [conditioning], "seed": [plan["seed"]]}), report)
        video, = result.output["video"]
        return video


# Runtime packages from requirements.lock used before native model loading.
WORKER_BRIDGE_PACKAGES = (
    ("psutil", "psutil"),
    ("jsonschema", "jsonschema"),
    ("attrs", "attrs"),
    ("referencing", "referencing"),
    ("rpds-py", "rpds"),
    ("jsonschema-specifications", "jsonschema_specifications"),
    ("typing-extensions", "typing_extensions"),
)


def probe_dependencies():
    """Check the configured Python without loading the engine or adopting a lease."""
    def no_network(event, args):
        if event == "socket.connect":
            raise RuntimeError("The Worker dependency probe is offline.")

    sys.addaudithook(no_network)
    missing = [distribution for distribution, module in WORKER_BRIDGE_PACKAGES
               if importlib.util.find_spec(module) is None]
    issue = None
    if not missing:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            from gpu_lease import adopt_worker_lease
            from native_h3_video import sha, video_weight_paths
            from video_edit_ffmpeg import Runner, probe, public_probe
        except (ImportError, OSError) as error:
            # Report the import name without putting loader paths or exceptions in health.
            issue = getattr(error, "name", None) or type(error).__name__
    print(json.dumps({"missing": missing, "importError": issue}))


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from gpu_lease import adopt_worker_lease
    from native_h3_video import video_weight_paths, sha
    from workbench_lifecycle import atomic_write_json
    import psutil

    work = Path.cwd().resolve()
    engine, models = (Path(s).resolve(strict=True) for s in sys.argv[1:3])
    parent = psutil.Process(int(sys.argv[3]))
    def watch():
        while parent.is_running():
            time.sleep(1)
        os._exit(2)
    threading.Thread(target=watch, daemon=True).start()

    def offline(event, args):
        if event == "socket.connect":
            raise RuntimeError("视频 Worker 只使用本地文件。")
        if event == "import" and args[0].split(".")[0] in {"comfy", "comfy_extras", "comfy_execution", "nodes", "folder_paths"}:
            raise ImportError("独立视频 Worker 禁止加载 ComfyUI。")
    sys.addaudithook(offline)
    request = json.loads((work / "request.json").read_bytes())
    plan = request["recipe"]
    wait_started = time.monotonic()
    last_stage = None
    def progress(stage, percent):
        nonlocal last_stage
        if (work / "cancel.requested").exists():
            raise RuntimeError("视频作业已取消。")
        if last_stage != (stage, percent):
            with (work / "stage-events.jsonl").open("a", encoding="utf-8") as events:
                events.write(json.dumps({"stage": stage, "progress": percent,
                    "elapsedSeconds": time.monotonic() - wait_started}, ensure_ascii=False) + "\n")
            last_stage = (stage, percent)
        atomic_write_json(work / "progress.json", dict(stage=stage, progress=percent))
    device = adopt_worker_lease()
    if not device:
        raise RuntimeError("H3 Worker 缺少队列发放的设备租约。")
    sys.path.insert(0, str(engine))
    for package in ("comfy", "comfy_extras", "comfy_execution", "folder_paths", "nodes"):
        if importlib.util.find_spec(package) is not None:
            raise RuntimeError("独立视频引擎需要不含 ComfyUI 模块的 Python 环境。")
    tempfile.tempdir = str(work)
    progress("加载 H3 视频模型、文本编码器和音视频 VAE", 5)
    config = {key: {"file_path": str(path)} for key, path in video_weight_paths(models).items()}
    lora = config.pop("lora")
    config.update(loras=[{**lora,"weight":plan["loraStrength"]}], device="cuda", dtype="bfloat16")
    video = generate_video(config, plan, request["owner"]["run"], progress)
    generated = Path(video).resolve(strict=True)
    if generated.parent != work or generated.suffix.lower() != ".mp4":
        raise ValueError("引擎未返回本次作业的 MP4 文件。")
    target = work / "result.mp4"
    shutil.move(generated, target)
    progress("核对成片帧数、画幅和音轨", 95)
    from video_edit_ffmpeg import Runner, probe, public_probe
    media = public_probe(probe(Runner(), target))
    if ((media["width"], media["height"], media["frameCount"]) != (plan["width"],plan["height"],plan["frames"])
            or media["fps"] != {"num":24,"den":1} or not media["hasAudio"]):
        raise ValueError("成片与原节点的音视频配方不符。")
    atomic_write_json(work / "artifact.json", {**request, "sha256":sha(target), "media":media})


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe-dependencies"]:
        probe_dependencies()
        raise SystemExit(0)
    faulthandler.enable()
    try:
        main()
    except Exception as exc:
        from workbench_lifecycle import atomic_write_json
        atomic_write_json(Path("error.json"), {"message":str(exc)[:1000]})
        raise
