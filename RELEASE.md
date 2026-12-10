# Refmuse 本地工作台 v1.2.5

- 兼容 ComfyUI v0.48.0。Direct3D-V3 输出 GLB，Ideogram 4.6 提供本地文生图与编辑，Seed TTS 3.0 通过 Comfy 合作云输出音频与可用的 SRT。Ideogram 4.6 权重由用户自备，仅限非商业研究，工作台不会自动下载或分发。
- MiniMax-H3 视频支持按后台实际注册接口选择 Spark-Attn 和精确文本、音频设置。ComfyUI 自带模板 0.11.130，兼容的 0.11.131 调整了 Ideogram 模板的排序。 [兼容范围与使用方法](docs/COMFYUI_COMPATIBILITY.md)

## v1.2.4 · ComfyUI 兼容

- 以 ComfyUI v0.47.5 和 2026-12-09 固定主线快照为参考。节点库支持 Nano Banana 3 合作云图片与 SVG 工作流，诊断显示已注册的合作节点和可选 Steppe 节点。
- ComfyUI 中断与失败分开显示。多工作流并发及前端下载进度改进的适用版本见 [兼容范围与使用方法](docs/COMFYUI_COMPATIBILITY.md)。

## v1.2.3 · ComfyUI 兼容

- 支持 ComfyUI v0.47.4 注册的 HappyWan 合作云视频节点，包括文生/多参考、首尾帧、视频编辑和延长。工作区预算和上游限流显示相应的消息。
- 节点库可导入 ComfyUI 1.0 与 0.4 界面工作流 JSON。BiRefNet-v2 和 YuE2 38 层支持取决于后台版本。 [兼容范围与使用方法](docs/COMFYUI_COMPATIBILITY.md)

## v1.2.2 · ComfyUI 兼容

- 根据连接实例公布的能力适配 ComfyUI v0.47.0 和 2026-12-06 的公开主线。后台重启后，模型和节点检查会更新。
- 画布新增 BiRefNet-v2 智能抠图，输出透明 PNG 与前景蒙版。长视频可以启用 H3 窗口采样，顺序参数随已连接的 ComfyUI 能力启用。导入本地文本工作流可显示流式预览和最终文本。 [兼容范围与使用方法](docs/COMFYUI_COMPATIBILITY.md)
- 已有安装使用对应版本的更新包。全新安装使用便携包和原有 Windows amd64 Python 3.12.10 运行时。

## v1.2.1 · 云端图片与审图

- 增加 OpenAI 与 Google Gemini 云服务设置、云端图片生成节点和结构化审图。生成支持项目图片参考，结果保存在项目中。详见 [云端图片与审图](docs/CLOUD_IMAGE.md)。
- 已有安装使用对应版本的更新包。全新安装使用便携包和单独的 Windows amd64 Python runtime。

## v1.1.0

本次更新将本地 3D 资产加工带到默认画布，并收录可手动导入的 Pixal3D 图生 3D 工作流。

## 本地 3D

- 右键添加菜单的「3D 资产加工」可导入本机 3D 模型，并连接原高模百分比 LOD、UV 展开或材质烘焙。默认显示入口，运行前需配置独立 Native3D Python，并通过所选操作的依赖检查。AI 低模、UV 切缝方案和 FBX 导入有各自的额外依赖。详见 [Native3D 配置](docs/NATIVE3D.md)。
- Pixal3D 是面向单件资产的可选本机预览流程。配置支持对应节点的 ComfyUI 和六份独立权重后，在节点库导入 API 工作流，连接单张参考图并运行，生成后可将结果卡片的模型输出直接接到「原高模 · 百分比LOD」，首次运行 LOD 时将已有 ComfyUI GLB 保存到当前项目。也可从结果卡片下载 GLB。「3D 资产加工」菜单分别提供 Native3D LOD 就绪状态与 Pixal3D 依赖检查。详见 [Pixal3D 配置及验收](docs/REFMUSE_LOCAL_IMAGE_TO_3D.md)。

## 画布与视频

- 画布新增恒定速度和时间重映射、视频编辑、绿幕合成、CPU 局部修补和绿幕白模。运行条件随节点变化。常用编辑依赖本机 FFmpeg，绿幕白模还需本机 ComfyUI 的 SAM3.1 权重及对应节点。 [视频编辑](docs/VIDEO_EDITOR_E1.md) · [绿幕白模](docs/VIDEO_WHITE_PLATE.md)
- 视频超分提供 RTX VFX 与实验性 SeedVR2 选项，所选模型和本机节点需通过预检。Open-H3 2K IC 入口保持禁用，等待兼容运行时。 [视频超分和运行条件](docs/VIDEO_SUPER_RESOLUTION.md)
- 文生图和图生图可在本机已安装且兼容的模型中自动选型，保留用户手动选择。节点库新增针对已安装包的版本预检与发布状态查询。MOSS 姿势控制为实验入口。 [图像选模](docs/image-model-picker.md) · [节点库发布记录](docs/NODE_LIBRARY_UPDATE_SYNC.md) · [MOSS 姿势控制](docs/MOSS_POSE.md)

## 验证范围

本轮用既有灯罩 GLB，在隔离后端通过浏览器的结构化接口连接 LOD，将五档改成两档，并完成 CPU 加工。新浏览器会话重开项目后，来源连线、两档参数和任务 ID 均保留，后台只有一条任务。既有 Pixal3D 单图到 GLB 实测使用 RTX 3090 Ti 24 GB 和 ComfyUI 0.45.0。本版从单张照片重新生成 GLB 再加工的全链 GPU 验收、其他显卡和参数化部件装配仍待验证。

## 更新与全新安装

已有官方安装使用 `refmuse-update-v1.1.0.zip` 和同名 `.sha256`。全新安装使用 `refmuse-portable-v1.1.0.zip` 及其 `.sha256`，并按安装说明配套单独的 Windows amd64 Python runtime 压缩包及校验文件。维护者通过 GitHub Actions 手动校验候选提交；正式发布需从默认分支核对 commit SHA 和远端版本标签，并在草稿中验证六份远端文件后再公开。GitHub 自动生成的源码压缩包仅供查看源码。

程序包仅包含公开程序文件，便携包另带前端构建。Native3D 独立环境、可选适配器、Pixal3D 权重、Blender、用户项目和生成结果由各自的本机环境管理。已有程序的升级流程见 [程序更新](docs/UPDATES.md)。
