"""One offline H3 video invocation in the configured engine Python."""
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
from contextlib import contextmanager, nullcontext
from fractions import Fraction


def encode_video_prompt(clip, plan, first_frame=None, references=None):
    from native_h3_video_prompt import COMPAT, video_tokenizer

    def encode():
        if references is not None:
            conditioning, = clip.encode_prompts([{"prompt": plan["prompt"], "references": references,
                                                 "reference_video_frames": plan["frames"]}])
            return conditioning
        options = {"images": [first_frame]} if first_frame is not None else {}
        return clip.encode_prompt(plan["prompt"], "", do_classifier_free_guidance=False, **options)

    if plan.get("promptDialect") != COMPAT:
        return encode()
    # A worker owns one request. Let the engine manage device placement and
    # release this strong reference before acquiring the video model.
    encoder = clip.encoder
    original = encoder.tokenizer
    encoder.tokenizer = video_tokenizer(original, COMPAT)
    try:
        return encode()
    finally:
        encoder.tokenizer = original


def reference_pcm(path, sample_rate):
    import numpy as np
    from video_edit_ffmpeg import Runner

    pcm = Runner().run(["-i", str(path), "-map", "0:a:0", "-ac", "2", "-ar", str(sample_rate),
                        "-f", "f32le", "-acodec", "pcm_f32le", "-"], timeout=20)
    waveform = np.frombuffer(pcm, dtype="<f4").reshape(-1, 2).T.copy()
    if not waveform.size or not np.isfinite(waveform).all():
        raise ValueError("Pika 原曲的 PCM 解码结果无效。")
    return waveform


def generate_video(config, plan, run_id, progress):
    import torch
    from native_h3_pika import FIRST, RECIPES, VIDEO_SIGMAS, AUDIO_SIGMAS, staged_path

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

    recipe_id = plan.get("recipeId")
    flex = recipe_id in RECIPES
    first_frame = None
    references = None
    generation_inputs = {}
    sampling_options = {}
    adapter_evidence = []
    decoded_audio = None
    if flex:
        from native_h3_first_frame import decode, read_verified
        local = {kind: staged_path(Path.cwd(), kind, media) for kind, media in plan["inputs"].items()}
        image = decode(read_verified(local["image"], plan["inputs"]["image"]["sha256"]))
        lora, = config.pop("loras")
        sampling_options.update(runtime_loras=[{**lora, "audio": True}], manual_sigmas=VIDEO_SIGMAS,
                                manual_audio_sigmas=AUDIO_SIGMAS, step_cache_threshold=0.0)
        if recipe_id == FIRST:
            first_frame = image
            sampling_options["keyframe_anchors"] = ["first"]
            generation_inputs["image"] = [image]
        else:
            from src.pipelines.pipes.generator.video_minimax_h3.main import AUDIO_SAMPLE_RATE, ReferenceMedia
            waveform = reference_pcm(local["audio"], AUDIO_SAMPLE_RATE)
            decoded_audio = ReferenceMedia(kind="audio", audio=torch.from_numpy(waveform), sample_rate=AUDIO_SAMPLE_RATE)
            references = [{"kind": kind, "media": value} for kind, value in (
                ("image", image), ("video", str(local["video"])), ("audio", str(local["audio"])))]
            sampling_options.update(references=[{"path": str(local["image"])}],
                                    reference_videos=[{"path": str(local["video"])}],
                                    reference_audios=[{"path": str(local["audio"])}])
            generation_inputs.update(reference_images=[image], reference_videos=[str(local["video"])],
                                     reference_audios=[str(local["audio"])])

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
            visual_references = None
            if references:
                from src.pipelines.pipes.model_loader.minimax_h3.clip import _build_references
                visual_references = _build_references({"references": references, "reference_video_frames": plan["frames"]})
            embeds = encode_streamed_text(
                Path(config["text_encoder"]["file_path"]), plan["prompt"], text_operators(fp8_ops), "cuda",
                on_layer=lambda done, total: progress(f"视频提示词编码 · 第 {done} 层", 6 + 15 * done // total),
                prompt_dialect=plan.get("promptDialect"), first_frame=first_frame,
                references=visual_references,
            )
            del visual_references
            conditioning = ConditioningModel(plan["prompt"], "", embeds, {})
            progress("加载视频主模型、加速 LoRA 和音视频 VAE", 22)
        bundle = ModelLoaderMinimaxH3Pipe(config).process(PipeInput(input=services), lambda event: None).output
        if conditioning is None:
            progress("正在编码视频提示词", 20)
            conditioning = encode_video_prompt(bundle["text_encoder"], plan, first_frame, references)
        cfg = dict(mode="references" if references else "video", resolution=f'{plan["width"]}x{plan["height"]}', frames=plan["frames"],
                   seed=plan["seed"], steps=plan["steps"], sampler=plan["sampler"], scheduler=plan["scheduler"],
                   video_sigma_shift=plan["shiftVideo"], audio_sigma_shift=plan["shiftAudio"],
                   audio_source="none" if references else "generate", decode=True, quantity=1, **sampling_options)
        class CanvasVideoGenerator(GeneratorMinimaxH3Pipe):
            @staticmethod
            def _load_reference_media(packed, max_seconds=None):
                if decoded_audio is None:
                    return GeneratorMinimaxH3Pipe._load_reference_media(packed, max_seconds)
                result = []
                for kind, value in packed:
                    if kind == "audio":
                        result.append(decoded_audio)
                    else:
                        result.extend(GeneratorMinimaxH3Pipe._load_reference_media([(kind, value)], max_seconds))
                return result

            def _resolve_audio(self, *args, **kwargs):
                progress("解码生成音轨", 86)
                return super()._resolve_audio(*args, **kwargs)

            def _decode_video(self, *args, **kwargs):
                progress("解码视频帧", 89)
                frames = super()._decode_video(*args, **kwargs)
                progress("封装 MP4 并结束引擎作业", 93)
                return frames

        progress("音视频联合采样", 35)
        guard = nullcontext()
        if flex:
            from src.pipelines.pipes.generator.video_minimax_h3 import main as generator_module
            guard = observe_lora(generator_module, adapter_evidence)
        with guard:
            cancel_flag = Path.cwd() / "cancel.requested"
            result = CanvasVideoGenerator(cfg).process(PipeInput(input={**services, **generation_inputs, "model": bundle["model"],
                "conditioning": [conditioning], "seed": [plan["seed"]]}), report, is_cancelled=cancel_flag.is_file)
        if flex:
            from workbench_lifecycle import atomic_write_json
            atomic_write_json(Path("adapter-application.json"), adapter_evidence)
        video, = result.output["video"]
        return video


@contextmanager
def observe_lora(module, evidence):
    original = module.apply_loras

    def apply(model, stack, *, row_masked):
        if len(stack) != 1 or stack[0][1] != 1.0 or row_masked != [False]:
            raise ValueError("Pika Flex 运行时适配器不符合配方。")
        matched, unmatched = original(model, stack, row_masked=row_masked)
        if not matched:
            raise ValueError("Pika Flex 适配器未匹配当前底模。")
        evidence.append({"matched": matched, "unmatched": len(unmatched)})
        return matched, unmatched

    module.apply_loras = apply
    try:
        yield
        if not evidence:
            raise ValueError("没有 Pika Flex 适配器应用回执。")
    finally:
        module.apply_loras = original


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
    from native_h3_pika import MOTION, RECIPES, staged_path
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
    config = {key: {"file_path": str(path)} for key, path in video_weight_paths(models, plan).items()}
    lora = config.pop("lora")
    config.update(loras=[{**lora,"weight":plan["loraStrength"]}], device="cuda", dtype="bfloat16")
    video = generate_video(config, plan, request["owner"]["run"], progress)
    generated = Path(video).resolve(strict=True)
    if generated.parent != work or generated.suffix.lower() != ".mp4":
        raise ValueError("引擎未返回本次作业的 MP4 文件。")
    target = work / "result.mp4"
    from video_edit_ffmpeg import Runner, probe, public_probe
    runner = Runner()
    audio_receipt = {}
    if plan.get("recipeId") == MOTION:
        progress("封装原曲并核对音频字节", 94)
        audio = staged_path(work, "audio", plan["inputs"]["audio"])
        runner.run(["-i", str(generated), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
                    "-c", "copy", "-movflags", "+faststart", str(target)])
        def audio_hash(path):
            return runner.run(["-i", str(path), "-map", "0:a:0", "-c", "copy",
                               "-f", "hash", "-hash", "sha256", "-"]).strip().decode("ascii")
        digest = audio_hash(audio)
        if digest != audio_hash(target):
            raise ValueError("成片音轨和原曲的压缩数据 SHA-256 不一致。")
        audio_receipt = {"audioPacketDigest": digest}
    else:
        shutil.move(generated, target)
    progress("核对成片帧数、画幅和音轨", 95)
    details = probe(runner, target)
    media = public_probe(details)
    if ((media["width"], media["height"], media["frameCount"]) != (plan["width"],plan["height"],plan["frames"])
            or media["fps"] != {"num":24,"den":1} or not media["hasAudio"]):
        raise ValueError("成片与原节点的音视频配方不符。")
    if audio_receipt and (abs(details["audioOffset"]) > Fraction(1, 24)
            or abs(details["audioDuration"] - details["duration"]) > Fraction(1, 24)):
        raise ValueError("成片原曲与画面的首尾时间差超过一帧。")
    flex_receipt = {}
    if plan.get("recipeId") in RECIPES:
        flex_receipt["flexAdapterApplication"] = json.loads((work / "adapter-application.json").read_bytes())
    atomic_write_json(work / "artifact.json", {**request, **audio_receipt, **flex_receipt, "sha256":sha(target), "media":media})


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
