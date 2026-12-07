# Refmuse 1.2.2 与 ComfyUI 的兼容范围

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
