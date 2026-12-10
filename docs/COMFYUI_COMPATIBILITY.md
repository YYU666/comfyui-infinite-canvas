# Refmuse 1.2.5 与 ComfyUI 的兼容范围

## ComfyUI v0.48.0

正式标签固定在 `96489a738aa2b10cf8505d63348543d5d9e0595a`。上游依赖固定为 `comfy-kitchen==0.2.43`、`comfy-aimdo==0.6.2`、前端 `1.61.13`、工作流模板 `0.11.130`，随 ComfyUI 单独安装。Refmuse 通过连接实例的 `/object_info` 判断节点和字段是否可用。 [正式发布说明](https://github.com/Comfy-Org/ComfyUI/releases/tag/v0.48.0) · [标签依赖表](https://github.com/Comfy-Org/ComfyUI/blob/v0.48.0/requirements.txt)

| 官方模板版本 | 上游来源及增量 |
| --- | --- |
| `0.11.130`，v0.48.0 随附版 | `3e8383770ee8e4e7fb0665a7184e149f78fb7a5c`。从 0.11.129 加入 Ideogram 4.6 文生图和编辑、FastPAN2 World Model、BiRefNet-v2 抠图，并更新 MoGe 与模型来源提示。 [标签差异](https://github.com/Comfy-Org/workflow_templates/compare/v0.11.129...v0.11.130) · [ComfyUI #18326](https://github.com/Comfy-Org/ComfyUI/pull/18326) |
| `0.11.131`，可兼容的独立模板版 | `122c445307a8af3e48d1e62e95e75b7bfa521ece`。只更新多语言索引和清单中 Ideogram 4.6 两项在 Image 分类的位置。两份 Ideogram 图与 FastPAN2 图在两个标签中逐字节相同。 [标签差异](https://github.com/Comfy-Org/workflow_templates/compare/v0.11.130...v0.11.131) · [模板 #1563](https://github.com/Comfy-Org/workflow_templates/pull/1563) |

在画布右键打开「已安装的节点工具」，展开「ComfyUI v0.48.0 工作流」选择预设，再确认添加。画布将在生成时检查本机节点、模型和连接。也可从同一窗口导入官方 ComfyUI 界面 JSON。官方 Ideogram 两图展开为可运行 API 图，`SaveImage` 交付图片，`PreviewAny` 交付标题或编辑指令文本。编辑模板的前端比较控件由 ComfyUI 界面提供。FastPAN2 图的 `BlockSparseAttention.selection` 使用 `vsa`，视频由 `SaveVideo` 交付。两个模板版本的索引都未列出 Direct3D-V3 与 Seed TTS 3.0，画布为两项提供各自的预设。 [官方文生图](https://github.com/Comfy-Org/workflow_templates/blob/v0.11.130/templates/image_ideogram_4_6_text_to_image.json) · [官方编辑](https://github.com/Comfy-Org/workflow_templates/blob/v0.11.130/templates/image_ideogram_4_6_image_edit.json) · [FastPAN2](https://github.com/Comfy-Org/workflow_templates/blob/v0.11.130/templates/video_fastpan2.json) · [模板索引](https://github.com/Comfy-Org/workflow_templates/blob/v0.11.130/templates/index.json)

### Direct3D-V3

连接「GLB 素材」粗模与对齐的正面图。预设用 `Load3DAdvanced`、`Get3DComponents` 将 GLB 变成 `MESH`，配合 DINOv3 ViT-H/16+ 视觉编码器及对应的 512、1024、1536 阶段权重。每阶段用 `KSampler` 的 LCM、15 步、Simple 调度及 `CFGOverride` 的 0.1–0.9 区间。最后把解码的 `MESH` 交给 `SaveGLB`，画布显示可下载的 GLB。原生接口支持在 ComfyUI 编辑并扩展多视角图。 [Direct3D-V3 #18144 及示例](https://github.com/Comfy-Org/ComfyUI/pull/18144) · [标签节点源码](https://github.com/Comfy-Org/ComfyUI/blob/v0.48.0/comfy_extras/nodes_direct3d_v3.py)

| 注册类 | v0.48.0 输入和输出 |
| --- | --- |
| `Direct3DV3Conditioning` | `clip_vision` 为 `CLIP_VISION`，`mesh` 为 `MESH`，`front_image` 为 `IMAGE`。可独立连接 `front_mask` 及 `left_image`、`back_image`、`right_image` 和各自的 `MASK`。`resolution` 是字符串枚举 `512`、`1024`、`1536`。输出依次为正、负 `CONDITIONING` 与 `LATENT`。 |
| `Direct3DV3UpsampleStage` | `positive` 接前一阶段正条件，`samples` 接采样后的 `LATENT`，`resolution` 选 `1024` 或 `1536`。输出正条件、负条件、下一阶段 `LATENT`。 |
| `Direct3DV3Decode` | `samples` 接最后一阶段采样的 `LATENT`，输出 `MESH`。 |

### Ideogram 4.6

仅限非商业研究。由用户自行取得获授权的扩散模型、Qwen3-VL 8B 文本编码器、Magic Prompt LoRA 与 FLUX.2 VAE。画布显示依赖状态，工作台不会自动下载或分发权重。 [模型卡与权重许可](https://huggingface.co/ideogram-ai/Ideogram-4.6-dev-Comfy/blob/main/model_licenses/LICENSE-IDEOGRAM-4-6-NON-COMMERCIAL) · [Ideogram 支持 #18322 与固定接口](https://github.com/Comfy-Org/ComfyUI/pull/18322) · [标签节点源码](https://github.com/Comfy-Org/ComfyUI/blob/v0.48.0/comfy_extras/nodes_ideogram4.py)

| 注册类 | v0.48.0 输入和连接 |
| --- | --- |
| `Ideogram4Scheduler` | `steps=12`、`mu=1.25`、`std=2.25`、`alpha=0.25` 是 4.6 配方。宽高随目标 latent，输出 `SIGMAS` 到 `SamplerCustomAdvanced`，采样器为 Euler。 |
| `Ideogram46MagicPrompt` | 接带 Magic Prompt LoRA 的 `CLIP`、`prompt`、`seed`、`max_length`、`temperature`、`top_k`、`top_p`。文生图可连整数 `width`、`height`。编辑的参考图通过 `images.image1` 起的动态图像端口传入。输出 JSON caption 字符串给使用原始 CLIP 的 `CLIPTextEncode`。 |
| `Ideogram46Snapback` | 编辑结果接 `image`，原始首张参考接 `reference`，可连 `mask` 标记始终保留编辑的区域。`change_threshold=15`、`blur=8`、`feather=60`、`shade_match=true`。输出恢复未改动区域的 `IMAGE`。 |

编辑预设分别把原图供给 Magic Prompt 和 Snapback，把缩至 32 像素网格的原图供给 `ReferenceMultiLatent.images.image0`。该节点连接 VAE 并将参考编码写入正条件，输出 2 提供初始 latent。

### MiniMax-H3

- 文生视频、首尾帧、全能参考和高清二采的「稀疏注意力」可选择 Spark-Attn。Refmuse 将 `BlockSparseAttention` 插入 `MODEL` 链，再接可选窗口采样、调度和采样器。接口使用 `selection=spark-attn` 和 `selection.keep_percent`，默认保留 20% 的 key blocks。v0.47.5 已注册 `BlockSparseAttention`，它的枚举没有 Spark-Attn 或 `text_and_audio`。选择关闭可沿用原采样图。 [v0.47.5 节点](https://github.com/Comfy-Org/ComfyUI/blob/v0.47.5/comfy_extras/nodes_sparse_attention.py) · [Spark-Attn #17988](https://github.com/Comfy-Org/ComfyUI/pull/17988) · [AMD 支持 #18308](https://github.com/Comfy-Org/ComfyUI/pull/18308)
- `text_and_audio` 是 H3 的稀疏注意力 `sink_conditioning` 策略。文本、目标音频、条件音频和参考音频保留精确注意力，参考图像、参考视频、引导帧与目标视频使用稀疏路径。生成输入仍由原视频卡片提供。实际是否走稀疏内核由 ComfyUI 按设备、序列长度、形状和采样区间决定。 [上游 #18317](https://github.com/Comfy-Org/ComfyUI/pull/18317) · [标签节点源码](https://github.com/Comfy-Org/ComfyUI/blob/v0.48.0/comfy_extras/nodes_sparse_attention.py)
- H3 DiT 的 MLP 分块由上游模型执行。归一化后的 token 行数超过 8192 时，`DiTBlock.forward` 将 MLP 输入分两半计算，降低中间缓冲区峰值。8192 行及以下保持单次执行。此行为随 ComfyUI 实现生效。 [MLP 分块 #18298](https://github.com/Comfy-Org/ComfyUI/pull/18298) · [标签模型源码](https://github.com/Comfy-Org/ComfyUI/blob/v0.48.0/comfy/ldm/minimax/model.py)

### Seed TTS 3.0

`ByteDanceSeedTTS3` 注册在 Comfy Partner Nodes 的 ByteDance 音频类别。ComfyUI 界面使用 Comfy 登录。工作台运行此节点需在启动时配置 `H3_COMFY_ORG_API_KEY`，并消耗账户积分。工作台仅在图由 Seed TTS 及允许的音频和文本输出节点构成时，将配置密钥交给回环 ComfyUI。预设提供上游音色与语言选项，并传递 `text`、`voice`、`language`、`speed`、`volume`、`pitch`、`markdown_filter`、`seed`。输出 0 的 `AUDIO` 经 `SaveAudioAdvanced` 保存 FLAC 并在画布播放，输出 1 的 `STRING` 经 `PreviewAny` 显示 SRT。字幕可用性取决于语言和上游时序响应。 [Seed TTS 3.0 #18292](https://github.com/Comfy-Org/ComfyUI/pull/18292) · [标签节点源码](https://github.com/Comfy-Org/ComfyUI/blob/v0.48.0/comfy_api_nodes/nodes_bytedance.py)

本次验收覆盖纯 CPU 注册、工作流参数与连接类型、旧后端能力识别，以及模拟的音频和字幕响应。GPU 推理、稀疏内核加速和真实云端计费待各自运行环境验证。

## v1.2.4 兼容记录

## 2026-12-09 固定参考与探测

| ComfyUI | 固定提交 | 配套版本 | 这条线的能力 |
| --- | --- | --- | --- |
| v0.47.5 发布线 | `fb5f03bf629f7e359afcaa609d041de790beb2c1` | 前端 `1.59.15`、模板 `0.11.128`、`comfy-aimdo==0.6.0` | Nano Banana 3 合作 API、BFL 节点迁移到 Comfy Router。 [发布标签](https://github.com/Comfy-Org/ComfyUI/releases/tag/v0.47.5) · [requirements](https://github.com/Comfy-Org/ComfyUI/blob/fb5f03bf629f7e359afcaa609d041de790beb2c1/requirements.txt) · [BFL #18276](https://github.com/Comfy-Org/ComfyUI/pull/18276) |
| `master` 固定参考 | `58273d2439ecefee61d35f13da213f08113678e8` | 前端 `1.61.13`、模板 `0.11.128`、`comfy-aimdo==0.6.2` | 包含 Nano Banana 3、多工作流 Part 1 和结束态 `workflow_id` 修复。 [固定提交](https://github.com/Comfy-Org/ComfyUI/commit/58273d2439ecefee61d35f13da213f08113678e8) · [requirements](https://github.com/Comfy-Org/ComfyUI/blob/58273d2439ecefee61d35f13da213f08113678e8/requirements.txt) |

### Nano Banana 3 合作云图片

ComfyUI `partner/image/Gemini` 从主线 `401c62fded62` 起注册以下两个合作 API 节点，v0.47.5 也已包含。连接诊断按当前实例的 `/object_info` 分别报告两个节点。它们需要 Comfy 登录与积分，图像生成在合作云服务运行，无需下载本地模型或使用 3090 Ti 推理。Refmuse 通过原有 ComfyUI 工作流入口执行。使用从 Comfy 账号获取的 `H3_COMFY_ORG_API_KEY` 环境变量时，服务端仅对由指定合作节点和受支持的加载、保存、预览节点组成的图向回环 ComfyUI 转交密钥。 [节点 PR #18295](https://github.com/Comfy-Org/ComfyUI/pull/18295) · [固定节点接口](https://github.com/Comfy-Org/ComfyUI/blob/fb5f03bf629f7e359afcaa609d041de790beb2c1/comfy_api_nodes/nodes_gemini.py) · [Comfy Partner Nodes](https://docs.comfy.org/tutorials/partner-nodes/overview)

| 注册类 | 官方接口 |
| --- | --- |
| `GeminiNanoBanana3` | 文生图或接入最多 14 张参考图。`1K`、`2K`、`4K`、`8K` 预设提供 `1:4`、`4:1`、`1:8`、`8:1` 等比例。`custom` 接受宽高，单边 512–5632 像素、步长 32，总像素不超过 2048 × 2048、比例最大 8:1。`background` 为 `auto`、`opaque` 或 `transparent`，`thinking_level` 为 `MINIMAL`、`MEDIUM` 或 `HIGH`。 |
| `GeminiNanoBanana3SVG` | 支持最多 14 张参考图，使用 `SVG_LAYERING` 生成可编辑分层 SVG，分辨率 `1K` 或 `2K`，并输出栅格预览。将输出 0 接到 ComfyUI 的 `SaveSVGNode` 保存 SVG，输出 1 接 `SaveImage` 或 `PreviewImage` 供 Refmuse 画布显示。 |

从节点库导入 ComfyUI `.json`。界面图可在 ComfyUI 里先设好尺寸分支及参考图端口，Refmuse 按当前节点定义解析分支参数和素材连接。官方模板索引和 PyPI 已发布的 `comfyui-workflow-templates==0.11.128` 对应下列文件。图层分解模板使用 `GeminiNanoBanana3` 生成图像，并通过 `SaveText` 保存文本。要生成可编辑 SVG，另建带 `GeminiNanoBanana3SVG` 和 `SaveSVGNode` 的图。图生图模板里的滑块比较留在 ComfyUI，画布交付保存的图像。 [PyPI 0.11.128](https://pypi.org/project/comfyui-workflow-templates/0.11.128/) · [模板索引](https://github.com/Comfy-Org/workflow_templates/blob/v0.11.128/templates/index.json) · [模板 PR #1556](https://github.com/Comfy-Org/workflow_templates/pull/1556)

| 索引标题 | 工作流 JSON |
| --- | --- |
| Nano Banana Pro 3: Text to Image | [`api_nano_banana_pro_3_t2i.json`](https://github.com/Comfy-Org/workflow_templates/blob/v0.11.128/templates/api_nano_banana_pro_3_t2i.json) |
| Nano Banana Pro 3: Image Edit | [`api_nano_banana_pro_3_image_edit.json`](https://github.com/Comfy-Org/workflow_templates/blob/v0.11.128/templates/api_nano_banana_pro_3_image_edit.json) |
| Layer Decomposition: Nano Banana Pro 3 | [`api_nano_banana_pro_3_layer_split.json`](https://github.com/Comfy-Org/workflow_templates/blob/v0.11.128/templates/api_nano_banana_pro_3_layer_split.json) |

### 并发、取消与模型下载进度

- 上游在 [#17488](https://github.com/Comfy-Org/ComfyUI/pull/17488) 引入 `--max-concurrent-workflows`，默认 `1`。本次两条参考线中，仅 `master` 固定快照 `58273d2439ec` 含该参数及 [#18290](https://github.com/Comfy-Org/ComfyUI/pull/18290) 的结束态 `workflow_id` 修复。建议仅把多工作流用于合作云节点的异步等待交错。24 GB 单卡应保持本地模型串行采样，禁止并发采样多个模型。
- ComfyUI 前端独立发布的 `v1.61.17` 区分 `Cancelled` 和 `Failed`，保留总下载字节和精确进度。固定主线随附 `1.61.13`。Refmuse 根据 ComfyUI 历史状态中的 `execution_interrupted` 区分取消与失败。Refmuse 自己的依赖检查已显示可下载模型的合计 GiB，并以 `totalBytes` 计算进度。 [前端 v1.61.17](https://github.com/Comfy-Org/ComfyUI_frontend/releases/tag/v1.61.17) · [下载进度 #25122](https://github.com/Comfy-Org/ComfyUI_frontend/pull/25122) · [取消状态 #25127](https://github.com/Comfy-Org/ComfyUI_frontend/pull/25127)

### 可选 Steppe-H3-Video

外部 MIT 自定义节点 `tensorforger/ComfyUI-Steppe` 的 `42e290d3c7` 快照为 1.4.1。连接诊断识别 `SteppeLoadUpscaler`（Load Steppe Upscaler）和 `SteppeUpscaleLatent`（Steppe Upscale Latent）。接 MiniMax H3 视频 VAE 的 24 通道 latent，可选空间 2×、时间 2×或同时放大，并用同一 VAE 解码。24 GB 单卡应与 H3 DiT 串行并先卸载 DiT，显存紧张时选 `tiled`。Refmuse 仅诊断注册。外部加载器可能在首次使用时自行下载权重。权重受 MiniMax H3 Community License Agreement 约束，社区许可适用地域排除欧盟、英国、韩国和美国，使用前自行确认授权。 [Steppe 固定文档](https://github.com/tensorforger/ComfyUI-Steppe/blob/42e290d3c7/README.md#minimax-h3-video-in-140) · [Steppe 权重许可](https://huggingface.co/TensorForger/Steppe-H3-Video/blob/main/LICENSE) · [MiniMax 原文](https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/LICENSE)

## v1.2.3 兼容记录

## 2026-12-08 固定参考与探测

| ComfyUI | 固定提交 | 配套版本 | 这条线的能力 |
| --- | --- | --- | --- |
| v0.47.4 发布线 | `d7ccaa84794dd08136aaa27cb9ca005f64444fa9` | 模板 `0.11.127`，前端 `1.59.15`，`comfy-aimdo==0.6.0` | HappyWan 四个合作 API，预算与限流提示。抠图、H3 联合窗口和图像滤镜走注册接口对应的兼容路径。 [固定源码](https://github.com/Comfy-Org/ComfyUI/tree/d7ccaa84794dd08136aaa27cb9ca005f64444fa9) · [requirements](https://github.com/Comfy-Org/ComfyUI/blob/d7ccaa8479/requirements.txt) |
| `master` 参考 | `43fe2cb065644a654adbefc5d06f60b0cf098b73` | 模板 `0.11.127`，前端 `1.61.13`，`comfy-aimdo==0.6.2` | 同含 HappyWan，另有 BiRefNet-v2 加载、YuE2 动态层数、MiniMax H3 顺序窗口，以及 `ImageBlur`、`ImageSharpen` 直接输入蒙版。 [固定源码](https://github.com/Comfy-Org/ComfyUI/tree/43fe2cb065644a654adbefc5d06f60b0cf098b73) · [requirements](https://github.com/Comfy-Org/ComfyUI/blob/43fe2cb065/requirements.txt) |

- Windows 与 RTX 3090 Ti 24 GB 用户可从工作台顶部连接状态打开诊断，核对实际 `/system_stats` 版本、`/object_info` 注册类、端口和本机模型选项。HappyWan 四项按类独立显示，旧版缺失时隐藏相应添加入口。已保存卡片离线或节点缺失时仍可打开，并显示当前状态。MiniMax 顺序采样和蒙版直连比较实际字段，旧版使用已有联合窗口或蒙版转灰度图；能力以当前实例为准。CPU 夹具覆盖请求和回显，真实硬件、权重推理与付费服务待各自环境验收。
- BiRefNet-v2 复用 `LoadBackgroundRemovalModel`，上游凭权重键识别 V1、V2 和 V2 Lite。固定主线的 V2 优先尝试 BF16，设备条件不满足时使用 FP32，FP16 不在 V2 的精度选项。该版本的 `object_info` 未公开精度输入，工作台保留上游自动选择。Built with DINOv3。代码为 MIT，权重按 Meta DINOv3 License，并保留原作者 MIT 声明。 [加载器变更](https://github.com/Comfy-Org/ComfyUI/pull/18240) · [原作者模型卡](https://huggingface.co/ZhengPeng7/BiRefNet-V2-DIS5K) · [Comfy 模型卡](https://huggingface.co/Comfy-Org/BiRefNet-v2) · [DINOv3 License](https://ai.meta.com/resources/models-and-libraries/dinov3-license)
- YuE2 从 `cc0fe986ca236fac5254d1a18613462dcbb53fd1` 起按检查点检测扩散模型和文本编码器层数，38 层版本需要同源且层数匹配的两部分。公开节点枚举无法证明这一内部加载能力。老版本可能只建 28 层，使用 38 层前核对后台提交。38 层 Tsunami Wave 权重为 CC BY-NC-SA 4.0，原 YuE2-3B 为 CC BY-NC 4.0。工作台只提供兼容说明。 [固定提交](https://github.com/Comfy-Org/ComfyUI/commit/cc0fe986ca236fac5254d1a18613462dcbb53fd1) · [38 层作者卡](https://huggingface.co/goldhub/YuE2-RS-FTW-4.6B) · [上游 3B 作者卡](https://huggingface.co/m-a-p/YuE2-3B)

### HappyWan 合作云视频

| 添加入口 | 上游类 | 媒体和参数 |
| --- | --- | --- |
| 文生视频 / 多参考 | `HappyWanReferenceToVideoApi` | 可选参考图、视频、音频。仅填写文字即可生成，`adaptive` 无参考时为 16:9。 |
| 首尾帧 | `HappyWanImageToVideoApi` | 至少连接首帧或尾帧之一。`adaptive` 采用首帧画幅，只有尾帧时采用尾帧画幅。 |
| 视频编辑 | `HappyWanVideoEditApi` | 必须连接原视频，可另接图、视频、音频，保留原视频画幅和时长。原视频占 `@Video1`，附加视频从 `@Video2` 编号。 |
| 视频延长 | `HappyWanVideoExtendApi` | 必须连接原视频。以提示词说明向前或向后延长，输出新增片段，可用 ComfyUI Concatenate Video 拼接。 |

选择 `happywan` 或 `happywan-prime`，从 `480P`、`720P`（默认）、`1080P` 选择分辨率。文生/多参考和首尾帧提供 `adaptive`、`16:9`、`9:16`、`1:1`、`4:3`、`3:4`、`21:9`。适用的节点提供 2–45 秒或自动，默认 5 秒。Comfy 节点接收字符串 `auto`，上游请求随后转换成 `-1`。参考按类型从 `@Image1`、`@Video1` 和 `@Audio1` 编号。每项输出视频以及 `last_frame` 图像，可继续在画布连接两项结果。完备的四个接口及素材限制见 [ComfyUI #18273](https://github.com/Comfy-Org/ComfyUI/pull/18273) · [发布线接口源码](https://github.com/Comfy-Org/ComfyUI/blob/d7ccaa8479/comfy_api_nodes/nodes_wan.py)。

这些节点使用 Comfy 登录和积分。在 Refmuse 运行受支持的 HappyWan 图时，可将从 Comfy 账号获取的 API 密钥设为启动进程的 `H3_COMFY_ORG_API_KEY` 环境变量。工作台仅向本机回环 ComfyUI 地址的 HappyWan 图传递该密钥，浏览器和项目无需记录。请求遭遇工作区预算时显示 Comfy 的原文，普通积分不足沿用 Comfy 提示。出现先限流、再连接失败的服务信号时，画布标为「请求限流」。 [预算 #18151](https://github.com/Comfy-Org/ComfyUI/pull/18151) · [限流 #18163](https://github.com/Comfy-Org/ComfyUI/pull/18163)

### 导入 ComfyUI 界面图

节点库导入 `.json` 时，界面图的 `version: 1` 根据 `urn:comfyorg:schema:workflow:v1` 的 1.0 结构读 `state` 和对象连线，其余数字版本按 0.4 结构读六项数组连线。使用当前 ComfyUI 节点定义展开可执行图，跳过 `Note`、`MarkdownNote`，解析 `Reroute` 和 `PrimitiveNode`。子图提升控件沿子图输入追踪到真正的内层节点，先看节点字段与控件元数据，对本机枚举中唯一匹配的模型补全扩展名。已有 API JSON、`.h3pack` 分阶段图和画布项目 JSON 保持各自入口。 [结构定义 #24506](https://github.com/Comfy-Org/ComfyUI_frontend/pull/24506) · [提升控件修复](https://github.com/Comfy-Org/ComfyUI_frontend/commit/57b4eb0953df60e14d51381ce70a8928bbb95a7c)

## v1.2.2 兼容记录

以下记录把 ComfyUI `v0.47.0` 标签 `4ff9e8438fef74e5953a852e9ce22b738f0c837a` 和 2026-12-06 UTC 的公开默认分支快照 `237920dcce5b5c100e91789f9058c486ceeb60cc` 分开核对。上游 GitHub API 查询得到的默认分支名为 `master`，该快照的提交时间为 `2026-12-06T13:09:13Z`。使用 `gh api repos/Comfy-Org/ComfyUI/pulls/<编号>` 核对合并时间和提交，使用 `gh api repos/Comfy-Org/ComfyUI/compare/<合并提交>...<快照>` 核对祖先关系。标签发布于 `2026-12-02T04:46:26Z`。 [v0.47.0 发布](https://github.com/Comfy-Org/ComfyUI/releases/tag/v0.47.0) · [公开分支快照](https://github.com/Comfy-Org/ComfyUI/commit/237920dcce5b5c100e91789f9058c486ceeb60cc)

| PR | 合并时间 UTC | 精确合并提交 | v0.47.0 | 12-06 `master` |
| --- | --- | --- | --- | --- |
| [#17835 实例标识](https://github.com/Comfy-Org/ComfyUI/pull/17835) | 2026-11-21 09:07:46 | `860a7fdc7772bcb53f74a675d0592d89f94fa265` | 有 | 有 |
| [#18160 lazy 进度](https://github.com/Comfy-Org/ComfyUI/pull/18160) | 2026-12-04 04:30:31 | `46cae1dcdc9aa948ab48af9a894005fb48956f70` | 无 | 有 |
| [#17996 文本预览](https://github.com/Comfy-Org/ComfyUI/pull/17996) | 2026-11-25 23:23:24 | `ef507153a6b96c22e0ba98ceec824682c61d70fb` | 有 | 有 |
| [#18240 BiRefNet-v2](https://github.com/Comfy-Org/ComfyUI/pull/18240) | 2026-12-05 23:58:19 | `5fd7777a717ed9d2442d01c9326d4a934cd7ca33` | 无 | 有 |
| [#17993 H3 顺序窗口](https://github.com/Comfy-Org/ComfyUI/pull/17993) | 2026-12-06 02:38:35 | `4fecde519897d435ae97b83412f9af67bf811747` | 无 | 有 |
| [#17989 H3 参考视频切片](https://github.com/Comfy-Org/ComfyUI/pull/17989) | 2026-12-06 02:33:00 | `6905872e3ed901affca0b4939dc1fafcfadb2800` | 无 | 有 |
| [#18203 Sharpen 蒙版](https://github.com/Comfy-Org/ComfyUI/pull/18203) | 2026-12-05 07:53:54 | `8c0b9b2e2c908dc4c708eae46b65b08ee90a9d6a` | 无 | 有 |
| [#18152 Blur 蒙版](https://github.com/Comfy-Org/ComfyUI/pull/18152) | 2026-12-03 23:08:06 | `5f0c464482f21e119f2c5e99ab37732d208ce079` | 无 | 有 |
| [#18073 Transfer Color](https://github.com/Comfy-Org/ComfyUI/pull/18073) | 2026-11-30 22:33:10 | `d9e719ead762b978bab04d22b25b089e5ba03dbb` | 有 | 有 |
| [#17852 SPZ v4](https://github.com/Comfy-Org/ComfyUI/pull/17852) | 2026-11-19 23:15:56 | `c59e67bd5a2757ddba1c6c6a993c0b6c811b54da` | 有 | 有 |
| [#18113 Bake Texture From Views](https://github.com/Comfy-Org/ComfyUI/pull/18113) | 2026-12-02 10:05:01 | `501d2bcd01b3fb0ac1720fdf9b9d0a943a97b316` | `base_color` | `image` |

## 实例、进度和文本

- `/features` 返回顶层 `server_boot_id`。WebSocket 客户端将 `feature_flags` 作为首条消息，服务端同名响应的 `data` 也带该字段。工作台在连接和健康检查期间探测，实例变化后使模型清单失效。旧版缺字段、WebSocket 重连和晚到响应均有兼容处理。 [公开 HTTP/WebSocket 定义](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/server.py)
- `progress_state.data.nodes` 是当时非 pending 节点的快照。lazy 节点等待上游时从快照消失，依赖执行完后可再次 `executing`。旧版快照不会报告这次回退。`TextGenerateV2` 使用二进制事件 3，包含大端 uint32 事件类型、大端 uint32 节点 ID 字节长度、UTF-8 节点 ID 及 UTF-8 文本。每帧覆盖当前预览。新任务通过对应的 `executing` 绑定 prompt ID。重连时，ComfyUI 发出的无 prompt ID 的 `executing` 无法定位旧任务的即时文本，最终结果仍可由 history 恢复。 [进度快照](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/comfy_execution/progress.py) · [二进制事件](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/protocol.py)
- 导入的文本工作流将 `TextGenerateV2` 的输出 0 `generated_text` 连接到 `PreviewAny.source`。输出 1 `thinking` 可独立声明。正式文本来自声明输出节点的 `history.outputs[nodeId].text`，并随工作台节点保存。 [TextGenerateV2 接口](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/comfy_extras/nodes_textgen.py) · [PreviewAny 接口](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/comfy_extras/nodes_preview_any.py)

## 画布和工作流

- 右键选择「智能抠图」，连接一张图片。工作台从 `LoadBackgroundRemovalModel.bg_removal_name` 的选项查找官方四个 `birefnet_v2_*_bf16.safetensors` 文件之一，连接 `BACKGROUND_REMOVAL` 到 `RemoveBackground.bg_removal_model`，并使用 `image` 与服务公布的 `resolution` 默认值。`RemoveBackground` 输出 0 是白色前景 `MASK`。工作台保存该蒙版，并为 `JoinImageWithAlpha.alpha` 提供经 `InvertMask` 转换的遮罩，保留透明 PNG。两个结果分别连回同一个可见节点。`resolution` 由 [#16605](https://github.com/Comfy-Org/ComfyUI/pull/16605) 引入，标签上还没有这个字段。#18240 复用了现有节点，在权重加载时识别新模型。仅凭相同的节点 schema 和一个同名文件无法确认更早主线快照支持 V2 权重，推理错误由后台队列显示。 [原生接口](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/comfy_extras/nodes_bg_removal.py) · [官方权重目录](https://huggingface.co/Comfy-Org/BiRefNet-v2/tree/main/background_removal)
- `ImageBlur` 和 `ImageSharpen` 继续使用 `image` 输入名。新版用 `COMFY_MATCHTYPE_V3` 的 `template.allowed_types` 和 `output_matchtypes` 关联输入输出类型。旧版滤镜需要先用 `MaskToImage` 转灰度图，再通过 `ImageToMask.channel=red` 恢复蒙版。两种图都链接同一个白色前景语义。 [滤镜节点接口](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/comfy_extras/nodes_post_processing.py)
- H3 窗口采样可在视频卡片参数中开启。`MiniMaxH3ContextWindows` 连接 `MODEL` 输入与输出 0，按 `object_info` 选择 `context_length`、`context_overlap`、`fuse_method`、`freenoise` 和 `split_conds_to_windows` 的默认值。新版识别 `sequential_steps` 和 `carry_frames` 并保留联合采样收尾。标签使用已有联合窗口字段，再早且缺窗口节点时走原采样图。参考视频与音频继续配对接入 `MiniMaxH3ReferenceToVideo.ref_videos.ref_video_N` 和 `ref_video_audios.ref_video_audio_N`。#17989 是服务端内部行为。当参考视频的 latent 帧数等于目标 latent 帧数时，ComfyUI 随窗口切视频及对应音轨。它没有新增可提交字段。 [窗口节点接口](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/comfy_extras/nodes_context_windows.py) · [参考视频接口](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/comfy_extras/nodes_minimax_h3.py)
- `CreateVideo` 接受 `images`、`fps` 和可选 `audio`。Refmuse 的一采构建器清理了额外 `codec` 字段。`SaveVideo` 的新版 MP4 编码选项由 `format.codec` 指定，保留旧版顶层枚举的降级路径。`SaveVideo` 的新版 history UI 使用 `images` 和 `animated` 返回文件描述，画布继续按实际成品前缀和扩展名取视频。 [视频节点接口](https://github.com/Comfy-Org/ComfyUI/blob/237920dcce5b5c100e91789f9058c486ceeb60cc/comfy_extras/nodes_video.py)
- 导入图按 `ColorTransfer.method` 的枚举校验 `wavelet`，保持 `image_target`、`image_ref`、`source_stats` 等原有字段。`File3DToSplat.model_3d` 公布类型联合包含 `FILE_3D_SPZ`，输出 0 是 `SPLAT`。SPZ v4 复用同一个端口，`object_info` 无法报告文件版本或运行时 zstd。v4 解码由 ComfyUI 端负责，要求其 Python 3.14 带 zstd 或具备 `backports.zstd`。 [Wavelet](https://github.com/Comfy-Org/ComfyUI/pull/18073) · [SPZ v4](https://github.com/Comfy-Org/ComfyUI/pull/17852)
- `BakeTextureFromViews` 只改了输出 0 的展示名称，原有 `IMAGE` 索引与输出 1 `confidence` 的 `MASK` 索引保持兼容。核对 v1.2.1 的 `workflows/`、前端构建器和 `agent_workflow.py` 后，未发现内置图绑定该展示名称，或使用上游退役的 Tripo `v2.5-20250123` 和 OpenAI `gpt-image-1.5` Partner Node 选项。Refmuse 云端生成使用自己的公开 HTTP 适配器。 [烘焙输出](https://github.com/Comfy-Org/ComfyUI/pull/18113) · [Tripo](https://github.com/Comfy-Org/ComfyUI/pull/18009) · [OpenAI](https://github.com/Comfy-Org/ComfyUI/pull/18029)

CPU 夹具验证公开请求、画布保存与结果交付。实际模型推理、同长参考的视频与音频分窗精度、SPZ v4 解码由真实 ComfyUI 环境另验。
