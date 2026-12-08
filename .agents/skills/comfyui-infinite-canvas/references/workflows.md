# ComfyUI 工作流选型

先看当前画布菜单、`canvas_create_node` 的可用预设与现有节点，再按 [标准配方](../../../../docs/AGENT_MANUAL.md#4-标准配方)操作。逐文件模型和体积见 [模型目录](../../../../docs/MODEL_CATALOG.md)。

| 任务 | 节点与输入 | 模型或运行条件 |
| --- | --- | --- |
| H3 文生／首尾帧／全能参考视频 | `text_video`、`frames_video`（`first`、`last`）、`reference_video`（`references`） | `core-h3` |
| 视频高清二采 | `video_upscale`，视频接 `guide`，默认 720P | 视频高清套装 |
| 文生图 | `krea_image` 或 `moss_image`，按节点可用模型切换 | Krea2、MOSS、H3-Image 或 FLUX 3 Klein 对应套装 |
| H3-Image 文生图和参考编辑 | `h3_image`、`h3_image_edit`，参考接 `references` | H3-Image 套装及兼容的 ComfyUI |
| Qwen 多图、局部重绘 | `qwen_edit`，图片接 `references`，遮罩接 `mask` | Qwen 2.1，Turbo 需独立权重 |
| 图片高清 | `image_upscale`，图片接 `guide`，默认 1.5 倍 | SeedVR2 3B，按需选 7B |
| 素材、备注、绘画、调色与合成 | 当前菜单的素材、绘画和图像处理节点 | 基础操作无需扩散模型 |
| 视频编辑、恒定速度、时间重映射、绿幕扣像合成 | 连接源视频，按需连接背景 | FFmpeg。绿幕白模另需 SAM3.1，视频超分按 [后端预检](../../../../docs/VIDEO_SUPER_RESOLUTION.md) |
| 图生 3D 与模型加工 | 已导入的 Pixal3D 工作流生成 GLB，按需接 `model_lod` 的模型输入 | 先核对 [Pixal3D 依赖](../../../../docs/REFMUSE_LOCAL_IMAGE_TO_3D.md) 与 [Native3D 环境](../../../../docs/NATIVE3D.md) |

首次用生成的 GLB 提交 LOD 时，保持当前项目，等待画布保存输入。Native3D 续查使用原 `nodeId` 和 `jobId`。几何校验失败时查诊断再决定后续加工。

## 旧项目与显式启用的本地预设

公开默认构建保留旧节点兼容。以下预设的新建入口由本机显式注册决定。缺少入口或依赖时，先向用户说明。

- `identity_edit` 用于保持身份的母图编辑，图片接 `guide`，查 Identity Edit 与 Krea2 编码器、VAE。局部写实优先按标准图生图遮罩配方，已启用的 `local_realism` 需把修复限定在同一底图的目标区。
- `character_sheet` 用单张身份参考接 `guide`。标准四视图由正面头像、45° 头像、无头背面全身和无头正面全身四张 1152×2048 图拼成 2304×4096 成品。逐张确认身份、背景和裁切，在画布交付拼图。
- `outfit_edit` 用于已有四视图换装，按实际版面选 `mixedGrid`、`equalGrid`、`horizontal` 或 `custom`。自定义用四个 `outfitPanels`，逐个填写 `role`、`view` 与归一化的 `x/y/width/height`。旧项目沿用 `legacy`。按母图尺寸和坐标回贴，保留各视图裁切、发型与身体比例。自动高清仅在单图长边小于 1000 像素时触发。先按单图处理再拼接。
- `character_swap` 用角色替换套装。核对 SAM3.1、替换 LoRA、NVFP4 编码器和 FP16 视频 VAE，核心七项中的 INT8 编码器与 VAE 不能顶替。
