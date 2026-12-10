"""Public starter graphs for the ComfyUI v0.48.0 node contracts."""

import json

from workflow_extensions import SEED_TTS_NODE, require

DIRECT3D_NODES = {"Direct3DV3Conditioning", "Direct3DV3UpsampleStage", "Direct3DV3Decode"}


def node(class_type, **inputs):
    return {"class_type": class_type, "inputs": inputs}


def direct3d():
    graph = {
        "front": node("LoadImage", image="input.png"),
        "coarse": node("Load3DAdvanced", model_file="3d/input.glb", viewport_state="", width=1024, height=1024),
        "mesh": node("Get3DComponents", model_3d=["coarse", 0]),
        "vision": node("CLIPVisionLoader", clip_name="dino_v3_vit_h.safetensors"),
        "condition": node("Direct3DV3Conditioning", clip_vision=["vision", 0], mesh=["mesh", 0],
                          front_image=["front", 0], resolution="512"),
    }
    condition = "condition"
    for stage in (512, 1024, 1536):
        model, guidance, sample = (f"{part}_{stage}" for part in ("model", "guidance", "sample"))
        if stage != 512:
            previous = 512 if stage == 1024 else 1024
            graph[f"condition_{stage}"] = node("Direct3DV3UpsampleStage", positive=[condition, 0],
                                               samples=[f"sample_{previous}", 0], resolution=str(stage))
            condition = f"condition_{stage}"
        graph[model] = node("UNETLoader", unet_name=f"direct3d_v3_{stage}_int8_convrot.safetensors", weight_dtype="default")
        graph[guidance] = node("CFGOverride", model=[model, 0], cfg=4.0, start_percent=0.1, end_percent=0.9)
        graph[sample] = node("KSampler", model=[guidance, 0], positive=[condition, 0], negative=[condition, 1],
                             latent_image=[condition, 2], seed=42, steps=15, cfg=1.0, sampler_name="lcm",
                             scheduler="simple", denoise=1.0)
    graph["decode"] = node("Direct3DV3Decode", samples=["sample_1536", 0])
    graph["save"] = node("SaveGLB", mesh=["decode", 0], filename_prefix="direct3d")
    return graph


def ideogram(edit=False):
    graph = {
        "model": node("UNETLoader", unet_name="ideogram_4.6_int8_convrot.safetensors", weight_dtype="default"),
        "clip": node("CLIPLoader", clip_name="qwen3vl_8b_int8_convrot.safetensors", type="ideogram4", device="default"),
        "vae": node("VAELoader", vae_name="flux2-vae.safetensors"),
        "rewrite_clip": node("LoraLoader", lora_name="qwen3vl_8b_ideogram_4.6_magic_prompt_lora_bf16.safetensors",
                             model=["model", 0], clip=["clip", 0], strength_model=0.0, strength_clip=1.0),
        "rewrite": node("Ideogram46MagicPrompt", clip=["rewrite_clip", 1], prompt="", seed=42,
                        max_length=8192, temperature=0.7, top_k=20, top_p=0.8),
        "encode": node("CLIPTextEncode", clip=["clip", 0], text=["rewrite", 0]),
        "noise": node("RandomNoise", noise_seed=42),
        "sampler": node("KSamplerSelect", sampler_name="euler"),
        "schedule": node("Ideogram4Scheduler", steps=12, width=["width", 0], height=["height", 0],
                         mu=1.25, std=2.25, alpha=0.25),
        "guider": node("BasicGuider", model=["model", 0], conditioning=["encode", 0]),
        "sample": node("SamplerCustomAdvanced", noise=["noise", 0], guider=["guider", 0], sampler=["sampler", 0],
                       sigmas=["schedule", 0], latent_image=["latent", 0]),
        "decode": node("VAEDecode", samples=["sample", 0], vae=["vae", 0]),
        "save": node("SaveImage", images=["decode", 0], filename_prefix="ideogram"),
    }
    if edit:
        graph.update({
            "reference": node("LoadImage", image="input.png"),
            "resize": node("ResizeImageMaskNode", input=["reference", 0], resize_type="stretch to multiple",
                           scale_method="lanczos", **{"resize_type.multiple": 32}),
            "size": node("GetImageSize", image=["resize", 0]),
            "latent": node("ReferenceMultiLatent", positive=["encode", 0], vae=["vae", 0], resolution="keep resolution",
                           **{"images.image0": ["resize", 0]}),
            "snapback": node("Ideogram46Snapback", image=["decode", 0], reference=["reference", 0],
                             change_threshold=15.0, blur=8.0, feather=60.0, shade_match=True),
        })
        graph["rewrite"]["inputs"]["images.image1"] = ["reference", 0]
        graph["schedule"]["inputs"].update(width=["size", 0], height=["size", 1])
        graph["guider"]["inputs"]["conditioning"] = ["latent", 0]
        graph["sample"]["inputs"]["latent_image"] = ["latent", 2]
        graph["save"]["inputs"]["images"] = ["snapback", 0]
    else:
        for dimension in ("width", "height"):
            graph[dimension] = node("PrimitiveInt", value=1024)
            graph["rewrite"]["inputs"][dimension] = [dimension, 0]
        graph["latent"] = node("EmptyFlux2LatentImage", width=["width", 0], height=["height", 0], batch_size=1)
    return graph


def seed_tts():
    return {
        "speech": node(SEED_TTS_NODE, text="", voice="Ryan (Male, English, American)", language="auto",
                       speed=1.0, volume=1.0, pitch=0, markdown_filter=True, seed=0),
        "audio": node("SaveAudioAdvanced", audio=["speech", 0], format="flac", filename_prefix="seed_tts"),
        "subtitles": node("PreviewAny", source=["speech", 1]),
    }


STARTERS = {
    "direct3d-v3": ("Direct3D-V3 粗模细化", direct3d),
    "ideogram46-text": ("Ideogram 4.6 文生图", ideogram),
    "ideogram46-edit": ("Ideogram 4.6 图像编辑", lambda: ideogram(edit=True)),
    "seed-tts-3": ("ByteDance Seed TTS 3.0", seed_tts),
}


def import_starter(store, starter_id, get_info):
    require(starter_id in STARTERS, "未知工作流。", "NOT_FOUND")
    name, build_graph = STARTERS[starter_id]
    graph = build_graph()
    definitions = get_info()
    missing = sorted({item["class_type"] for item in graph.values()} - definitions.keys())
    require(not missing, "当前 ComfyUI 缺少节点：" + "、".join(missing), "COMFY_NODES_MISSING")
    require(starter_id != "seed-tts-3" or definitions[SEED_TTS_NODE].get("api_node") is True,
            "当前 ComfyUI 未注册 Seed TTS 3.0 合作云节点。", "COMFY_NODES_MISSING")
    return store.import_bytes(json.dumps(graph).encode(), name + ".json", parameter_info=definitions)
