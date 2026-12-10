# Refmuse 本地工作台

[官方网站](https://refmuse.cn/) · [下载本地画布](https://refmuse.cn/local)

把本地 ComfyUI 包装为无限画布：素材引用、全能参考、首尾帧、角色替换、Krea2／MOSS／H3-Image 生图、Qwen 2.1／H3-Image 多图编辑、局部写实修复、无抠图换装、四视图、图片／视频高清和显存清理。用户要在画布上看到的图片或视频，在可见节点上创建、连接、提交并等待终态；标准步骤见 [`docs/AGENT_MANUAL.md`](docs/AGENT_MANUAL.md)。

## v1.2.5 · ComfyUI v0.48.0

「已安装的节点工具」新增 Direct3D-V3 粗模细化、Ideogram 4.6 文生图与编辑，以及 ByteDance Seed TTS 3.0。MiniMax-H3 视频卡片可在支持的后端开启 Spark-Attn。Ideogram 4.6 仅限非商业研究，权重由用户自备，工作台不会自动下载或分发。 [兼容范围与使用方法](docs/COMFYUI_COMPATIBILITY.md)

## v1.2.4 · ComfyUI 兼容

节点库可导入 ComfyUI 的 Nano Banana 3 合作云图片工作流，支持连接实例注册的图片和 SVG 节点。ComfyUI 后台中断的任务显示「已取消」。[兼容范围与使用方法](docs/COMFYUI_COMPATIBILITY.md)

## v1.2.3 · ComfyUI 兼容

新增 HappyWan 合作云视频、ComfyUI 界面工作流 JSON 导入和云 API 错误提示。BiRefNet-v2 智能抠图和 H3 窗口采样根据所连接的 ComfyUI 接口启用。 [兼容范围与使用方法](docs/COMFYUI_COMPATIBILITY.md)

## v1.2.1 · 云端图片与审图

在画布的「云服务设置」中为 OpenAI 或 Google Gemini 保存自己的 API Key。右键添加「云端图片生成」，输入提示词，也可以按顺序连接项目里的图片进行编辑。结果保存到项目输出目录，并在画布上出现成品节点。Agent 可以通过当前画布提交生成、查看成品和调用结构化审图。详见 [云端图片与审图](docs/CLOUD_IMAGE.md)。

## v1.2.0 · 手绘画板

在无限画布中添加一个「绘画」节点，打开画板，在不同图层上打草稿、勾线、铺色。保存后，节点就能把画稿交给下游处理。下次打开同一项目，可以继续编辑原来的图层。[下载 v1.2.0](https://github.com/YYU666/comfyui-infinite-canvas/releases/tag/v1.2.0)

- **画笔与图层**　用数位笔压感控制笔迹，导入兼容的 Photoshop ABR 笔刷。单个节点支持最多 12 层，画纸每边最高 4096 像素。可以拾取图层、分组、合层和撤销。
- **选区与输出**　用矩形、套索或魔棒建立选区，再填色或擦除。节点可输出透明图、合成图或手工黑白遮罩。普通绘画在本地运行，无需启动 ComfyUI。
- **平板与 Agent**　在同一局域网内按需开启平板伴侣，用配对码接入。Agent 可读取 MCP 资源 `canvas://paint`，通过当前项目页向画板发送结构化笔画和保存命令。

视频剪辑和节奏节点继续支持导出帧预览与意外中断恢复。Native3D 继续使用本地算法生成 LOD。[剪辑导出](docs/VIDEO_EDITOR_E1.md) · [节奏导出](docs/VIDEO_RHYTHM.md)

![Refmuse 本地工作台的无限画布，图中仅含合成演示节点](docs/images/workbench-overview.png)

## 功能支持矩阵

| 能力 | 当前状态 | 验证边界 |
|---|---|---|
| Windows + ComfyUI 0.42.5 / 0.45.0 | 原工作流基于 0.42.5；H3-Image 已核验 0.45.0 | 新版原有节点注册兼容检查通过；不代表所有旧模型与输入已重新完成真实推理验收 |
| 项目、素材、自动保存与无限画布 | 已实现，隔离回归通过 | 覆盖持久化、切换、冲突、撤销、上传失败和关闭恢复；不含多人在线协作 |
| 绘画节点与平板伴侣 | v1.2.0 新增 | 已通过隔离浏览器的落笔、保存重开、图层与伴侣同步回归 |
| H3 核心模型配置 | `core-h3` 七项来源与哈希已登记 | 核心清单不代表完整 33 项已下载或全部通过真实 GPU 验收 |
| Krea2／MOSS／Qwen、换装与四视图 | 工作流已实现 | 共用合同和仿真回归不替代各模型、各输入质量下的真实生成验收 |
| H3-Image 文生图／多图编辑 | 原生模型切换、4MP / 16MP 与结果回传已实现 | 6 步、最多 10 图；构建与隔离界面、真实节点 schema 校验通过；需支持新图片节点的 ComfyUI 和独立 Image VAE |
| 视频编辑、合成与超分 | 提供变速、剪辑、绿幕及超分节点 | 依功能需要 FFmpeg、ComfyUI 节点或额外模型；SAM3.1 白模真实推理仍待验收 |
| 电子主美图解分析 | 已实现，合成与模拟验证 | 作品与最多 3 张用途明确的参考、可编辑辅助线和本地 PNG；云端账户权限及真实推理效果需自行验证 |
| Agent HTTP／CLI／MCP | 旧版真实队列全链路通过 | 旧版在临时项目完成建镜头、生成、等待、Take、选用和导出；本轮新增 Native3D 任务续查的隔离回归 |
| 浏览器 WebMCP／当前页桥 | 已实现 | 已验证排队成功语义；仍依赖当前可操作页面。用户要看见的生图／生视频走该页，不用协议 v2 的 `apply`／`wait` 或直连 8188 代替 |
| 网页视频链接导入 | 已实现 | 仅处理用户有权使用的公开内容；平台登录、反爬、地域限制和版权要求不由本项目绕过 |
| Native3D 本地 3D 资产加工 | 「3D 资产加工」默认显示，配置独立 Python 并通过所选操作的依赖检查后可运行 | 基础加工独立于 ComfyUI；UV 切缝方案与 FBX 导入有额外依赖 |
| Pixal3D 单图转 3D | 可手动导入的本机 ComfyUI 工作流 | 需支持相应节点和六份权重；灯罩样例已在 RTX 3090 Ti 24 GB 导出 GLB |
| Release 检查与一键安全升级 | 已实现 | 启动检查、用户确认、SHA256 与逐文件清单校验；活动任务、打开项目和 Git 本地代码修改会阻止升级，失败恢复旧版 |

## 已知限制

- 100 项目、50 GiB 合成素材已运行 37 轮、约 36 分 46 秒后按要求暂停；完整 8 小时及中途重启恢复尚未完成，不能视为长期稳定性验收通过。
- Muse V3.0 FP8 的精确公开来源，以及部分模型的 SHA256、许可证与再分发条件仍待核实；未知项不得视为可商用或可再分发。
- 不提供在线协作、exe 安装包或桌面壳。真实生成效果与速度取决于模型授权、显卡、显存、输入素材和工作流参数。

贡献开发请阅读 [`CONTRIBUTING.md`](CONTRIBUTING.md)；安全漏洞请按 [`SECURITY.md`](SECURITY.md) 私密报告，不要在公开 Issue 中粘贴令牌或私人素材。

## 许可证与商用边界

本仓库自有代码和文档采用 [Apache-2.0](LICENSE)，归属与第三方边界见 [NOTICE](NOTICE)。唯一目录级例外是直接调用 H3 Relay GPL 组件的 [`comfy-nodes/h3_workbench_refine`](comfy-nodes/h3_workbench_refine/NOTICE)，该插件单独采用 GPL-3.0-only 并附许可证全文。上述许可不覆盖 ComfyUI、其他第三方节点、模型／LoRA、用户素材或生成输出。

- 33 个模型的作者、官方页、许可证、商用与再分发状态逐项见 [`models/LICENSES.md`](models/LICENSES.md) 和机器可读 [`models/licenses.json`](models/licenses.json)。
- 六个锁定节点的许可证见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)；安装器独立克隆节点，不在本仓库捆绑其源码。
- H3 有适用地区、年收入、署名和生成内容披露等限制；Krea 2 有 100 万美元收入门槛；Qwen Image 2.1 和 Identity Edit V2 默认仅非商用。未知项不得视为可商用或可再分发。
- H3-Image 采用独立社区协议：年化收入超过 100 万美元或向第三方提供托管服务须事先授权，另有地域及分发限制；[下载与授权说明](models/H3_IMAGE.md)不能以视频 H3 条款替代。
- realism engine 仍保留一条夸克镜像，镜像不授予额外权利。公开分发或商用前必须按作者官方页面复核最新条款。

## 画布中的图片与工作流

- 「节点库」位于参考库旁，可搜索、上传和下载 Refmuse `.h3pack`。进入「本地节点 / 导入工作流」可导入节点包或 ComfyUI API JSON，确认后作为一个画布节点使用；支持多个图片输入、基础参数和图片输出，运行前检查本机节点及模型。自定义包保存在独立运行目录，官方升级不会替换。详见 [自定义工作流节点](docs/WORKFLOW_EXTENSIONS.md)。
- 底部工具栏与硬件状态栏分别显示、水平并列；「清理显存」位于硬件状态栏最前面，仍只在队列空闲时释放模型。
- 刷新页面会恢复本标签页刚才打开的项目及已保存视口；主动返回项目列表后不再自动进入。首次从旧版升级时需打开一次项目建立记录。
- 双击节点内的图片预览可查看大图。
- 点击顶部「Refmuse参考库」，默认打开 Refmuse，也可切换衣装库和姿势库。Refmuse 搜索结果可一键导入当前画布，多张依次保存；关闭弹层再打开保留搜索状态。明确未写入的失败可手动重试，结果未确认时先检查画布。其他图库可下载单张图片后导入，不自动生成；图库素材不随程序打包。
- 右键生成节点或生成结果，选择「进入 ComfyUI」，可在当前画布内查看对应任务的内部节点。四视图可分别查看四张图和最终拼接阶段；打开查看器不会提交生成，修改副本不会自动写回画布。
- 查看器需要任务记录。更新此功能后需同步仓库自有 `h3_workbench_refine` 节点的 `web/` 扩展，并在 ComfyUI 队列空闲时重启服务。
- 可选的 Qwen Turbo、Muse V4 与 SeedVR2 7B 预设及模型说明见 [可选四视图模型升级](models/CHARACTER_UPGRADES.md)。模型权重需另外安装。

## 本地 3D 资产

已有 3D 模型时，从画布右键菜单「3D 资产加工」导入，再连接 LOD、UV 或材质烘焙节点。普通安装提供菜单与项目存储，运行加工需另行配置独立 Native3D Python。节点会显示当前操作的就绪状态。 [Native3D 配置](docs/NATIVE3D.md)

从一张参考图起步时，可在「节点库 → 本地节点／导入工作流」载入 Pixal3D API JSON。「3D 资产加工」菜单分别显示 Native3D LOD 状态，并提供「检查 Pixal3D 图生 3D 依赖」按钮。生成后，可将结果卡片的模型输出连到「原高模 · 百分比LOD」。第一次运行 LOD 时画布将已有的 ComfyUI GLB 保存到当前项目。也可从结果卡片直接下载 GLB。 [Pixal3D 配置与验证范围](docs/REFMUSE_LOCAL_IMAGE_TO_3D.md)

## H3-Image · 文生图与多图编辑（v1.0.11）

更新画布后刷新页面，右键选择「H3-Image 文生图」或「H3-Image 多图编辑」。已有文生图节点可在「生图模型」中切换到 **MiniMax H3 Image INT8**；图生图节点也可在模型下拉框切换 H3-Image 与原模型。编辑时将图片连到参考端口，在提示词里用图1、图2说明用途；最多 10 张，可调整顺序，图1决定输出比例。生成结果直接回到画布，可继续连下游节点。

默认约 **4MP、6 步、CFG 1**，可选约 16MP。24GB 显卡建议先使用 4MP。无需额外提示词扩写模型或云端 API；H3-Image 不支持当前 Qwen 遮罩、局部裁切或其他图片模型 LoRA。

**需要同时准备画布实际连接的 ComfyUI。** 0.42.5 没有新图片节点；已核验 0.45.0。画布升级不会替换 ComfyUI；把模型装到另一个端口也不会改变当前连接。提交前会列出具体缺项。三份所需文件的 [官方直链、SHA256、目录与兼容要求](models/H3_IMAGE.md)，以及 [详细使用说明与便携节点包](docs/h3-image.md)均已提供。已有正确的 32B INT8 文本编码器可复用，必须另装新的图片 VAE；只补此图片功能时无须下载整套视频模型。

## 导入 PureRef 图片

在当前画布的添加菜单选择「导入 PureRef 图片」，或直接拖入一个 `.pur` 文件。先预览可导入图片、重复与外链统计，再确认保存为普通图片节点；可继续连接电子主美。首版以网格排列内嵌 PNG、JPEG、WebP，文件上限 8 GiB，已用 PureRef 2.0.3 / 2.1.3 原生合成文件验证其容器 2.1 / schema 200101，不恢复 PureRef 的原布局、分组、裁剪、绘画或文字；外链不读取。支持范围与限制见 [PureRef 导入说明](docs/pureref-import.md)。

## 电子主美 · 图解分析（v1.0.9）

在图片节点点击「电子主美 · 图解分析」，或从添加菜单创建节点，再连接一张作品和最多三张参考图。填写创作目标、保留项及每张参考的用途，选择千问、Kimi、豆包或 DeepSeek Flash 后运行分析。云端分析会发送这些图片，并在完成后自动生成本地解析 PNG。

解析板包含原图标注、局部裁剪、灰度与直方图、量化色板、参考用途以及「观察、影响、行动、保留、不确定性」。辅助线可拖动、输入坐标、隐藏、删除与撤销；更新解析复用一个下游结果节点，保留原素材及旧 PNG。作品、参考或目标变化后，旧解析会明确标为过期。

无需密钥即可加载明确标识的操作示例，或导入结构化解析 JSON，编辑后在本地输出 PNG。示例不代表模型已经审图。密钥可用于本次后端会话；Windows 另支持当前用户 DPAPI 加密保存，凭据位于仓库和项目之外。操作说明见 [电子主美使用指南](docs/art-director.md)，供应商、模型与安全边界见 [电子主美配置](docs/art-director-providers.md)。本次验证使用合成素材和模拟响应，没有进行真实付费推理。

## 环境要求

- Windows，ComfyUI 便携版；原工作流基于 ComfyUI 0.42.5。H3-Image 需新版图片节点，已核验 ComfyUI 0.45.0；其模型与依赖准备见 [H3-Image 配置](models/H3_IMAGE.md)。
- NVIDIA 显卡；复杂 H3 角色替换建议 24 GB 显存，较低显存需自行缩短时长和降低分辨率。
- Git、Node.js 20.19+，以及足够的模型磁盘空间。
- 模型包共 33 个去重文件、164.803 GiB；权重不在 GitHub 仓库中。

## 最快安装

1. 把本仓库文件夹 `video-workbench` 放到 `ComfyUI_windows_portable` 根目录，使其旁边同时存在 `ComfyUI/` 和 `python_embeded/`。
2. 双击 `install.bat` 安装节点、Python 依赖并构建画布，只需执行一次。默认显示步骤摘要，详细日志保存在 `.cache/install-logs/`；排错时可使用 `--verbose`。
3. 先从 `https://huggingface.co/Comfy-Org/MiniMax-H3` 下载 `models/manifest.json` 中 `profiles.core-h3.files` 点名的七项，按相对路径放入临时模型目录；完整 33 项是可选配置，不是最快安装的前置条件。
4. 校验并复制已整理的核心模型（安装器默认 `--profile core-h3`）：

   ```bat
   install.bat --models-only --models-source "D:\H3-Workbench-Models" --profile core-h3
   ```

   `--models-only` 只校验和复制模型，不重复安装程序依赖或构建前端。若开始时模型已经整理好，可直接运行一次 `install.bat --models-source "<MODEL_STAGE>" --profile core-h3` 完成程序与模型安装，跳过前面的单独安装。也可用 `scripts/install_models.py` 或外部模型目录配置。
5. 双击桌面 **Refmuse 画布** 快捷方式（或 `启动.vbs`），启动服务并在浏览器打开画布，默认地址为 `http://127.0.0.1:8790/`；已有服务会直接复用。`start.bat` 仅用于调试，`停止.bat` 用于优雅停止。

安装器使用 `requirements.lock` 的 SHA256 校验 Python 依赖，并按 `install.py` 中的仓库＋commit 安装第三方节点。已有节点提交不一致时会保留原目录并停止，不会自动更新或覆盖；工作台自己的 `h3_workbench_refine` 节点会同步到 ComfyUI。便携版 Python 缺失时安装直接失败，不回退系统 Python。

仓库默认放在便携版根目录；其他位置需在启动前设置 `H3_COMFY_ROOT` 为便携版根目录。仓库路径包含空格或中文时使用同样的相对定位规则。

Windows 完整安装会创建桌面快捷方式，并在当前用户下注册固定唤醒地址 `refmuse-canvas://start`，无需管理员权限。网页断线时可通过该地址唤醒画布服务；浏览器首次可能要求确认打开本地应用。协议入口不会打开额外浏览器页面，也不会停止或重启已有健康服务。若仅 ComfyUI 断线、画布服务仍在运行，请检查 ComfyUI 状态与日志；此入口不会强制重启 ComfyUI。

已有安装或工作台源码位于便携版之外时，在**实际运行的工作台目录**执行以下命令补建/更新快捷方式与协议（移动程序目录后也需重跑）：

```bat
"<ComfyUI便携版>\python_embeded\python.exe" -X utf8 workbench_start.py --comfy-root "<ComfyUI便携版>" register
```

快捷方式记录运行目录和便携版 `pythonw.exe` 的绝对路径；启动时继续读取原有工作台设置。`--models-only` 不修改桌面快捷方式或协议。

让 Agent 打开本地画布时，先在仓库根目录执行 `<ComfyUI便携版>\python_embeded\python.exe agent_cli.py start --timeout 120`。命令会启动服务或复用已有实例，确认画布与 ComfyUI 均就绪后返回实际网页地址，Agent 再在当前侧面页打开该地址。仅打开 `http://127.0.0.1:8790/` 不会启动服务器；失败时命令会明确返回错误和日志位置。

> **交给 Agent 安装：**先读 [`AGENTS.md`](AGENTS.md) 的“最短执行路径”，按需读取额外资料。默认安装核心七项，不预读完整模型/许可证清单，不扫描源码或运行开发测试；一次运行脚本，失败时只读对应步骤日志。程序步骤成功后还需完成模型和在线验收。实际额度节省取决于模型及会话，无法保证固定百分比。

## 模型与 LoRA 下载链接

模型不上传到 GitHub。按下表的官方地址，再根据 [`models/SOURCES.md`](models/SOURCES.md) 的 33 项映射逐项下载；**不要整仓转存，也不要用同名旧版或其他量化版代替。** 前缀型地址要接上清单相对路径，除非 `SOURCES.md` 写了不同的远程路径。

| 模型内容 | 官方链接 | 清单内包含的主要内容 |
|---|---|---|
| MiniMax H3-Image（可选图片模型） | [三文件直接下载与校验](models/H3_IMAGE.md) · [Comfy-Org 官方仓库](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | INT8 图片主模型、新图片 VAE、可复用 32B INT8 编码器；独立于视频七项与旧 33 项清单 |
| MiniMax H3 视频权重 | https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/ | FL2VA／REF2VA、INT8 与 NVFP4 文本编码器、音频／视频 VAE、三份 Turbo LoRA。路径与清单相同 |
| 角色替换 LoRA | https://huggingface.co/akatz-ai/MiniMax-H3-Character-Swap-LoRA/resolve/main/h3_character_swap_v1.5.safetensors | `h3_character_swap_v1.5.safetensors` |
| Qwen Image 2.1 | https://huggingface.co/Comfy-Org/Qwen-Image-2.1/resolve/main/ | Qwen 2.1 主模型、8B 文本编码器、VAE。路径与清单相同 |
| Anything2RealCharacters | https://huggingface.co/WarmBloodAban/Qwen-Image-2.1-LoRAs/resolve/main/Qwen2.1_Anything2RealCharacters.safetensors | 官方文件名已是清单目标名 |
| Krea2 Turbo、4B 编码器与 VAE | https://huggingface.co/Comfy-Org/Krea-2/resolve/main/ | `krea2_turbo_fp8_scaled`、`qwen3vl_4b_fp8_scaled`、`qwen_image_vae` |
| 复古动漫 LoRA | https://huggingface.co/krea/Krea-2-LoRA-retroanime/resolve/main/retroanime.safetensors | 下载后改名为 `krea2_紫调复古旧动漫retroanime.safetensors` |
| 柔和水彩 LoRA | https://huggingface.co/krea/Krea-2-LoRA-softwatercolor/resolve/main/softwatercolor.safetensors | 下载后改名为 `krea2_装饰艺术柔和水彩softwatercolor.safetensors` |
| 奇幻现实 LoRA | https://huggingface.co/vrgamedevgirl84/Krea2_FantasyRealism/resolve/main/Krea2_FantasyRealism.safetensors | 下载后改名为 `Krea2-奇幻现实FantasyRealism.safetensors` |
| 亚洲人物 LoRA v1 | https://civitai.com/models/2746042?modelVersionId=3093245 | hinablue v1.0 RAW。需登录 Civitai。下载 `hina_krea2_asianMix_v1-bf16.safetensors` 后改成清单名 |
| realism engine（未替换） | https://pan.quark.cn/s/83b5ad9265e8 | 只搜索 `Krea2-realism_engine_v2`。作者候选文件大 48 字节，不能改用 |
| MOSS | https://huggingface.co/Comfy-Org/MOSS-Image/resolve/main/ | 主模型、9B 编码器、`flux2-vae_small`。主模型下载后放入 `Moss_image/` |
| SeedVR2 VAE | https://huggingface.co/Comfy-Org/SeedVR2/resolve/main/vae/seedvr2_ema_vae_fp16.safetensors | `seedvr2_ema_vae_fp16.safetensors` |
| Muse V3.0 作者页 | https://civitai.com/models/2741166 | 当前公开文件与本机 V3.0 FP8 不完全匹配，不能下载后强行改名顶替 |
| Identity Edit V2 官方权重 | https://huggingface.co/conradlocke/krea2-identity-edit/resolve/main/krea2_identity_edit_v2.safetensors | `krea2_identity_edit_v2.safetensors` 完整版 |
| 四视图官方权重 | https://huggingface.co/Alissonerdx/CharacterSheet/resolve/main/QuadView_krea2_v1.safetensors | 下载后重命名为 `Krea2-四视图QuadView_krea2_v1.safetensors` |
| SeedVR2 3B 官方权重 | https://huggingface.co/Comfy-Org/SeedVR2/resolve/main/diffusion_models/seedvr2_3b_int8_convrot.safetensors | 必须是 3B INT8 ConvRot，不是 7B |
| SAM3.1 官方权重 | https://huggingface.co/Comfy-Org/sam3.1/resolve/main/checkpoints/sam3.1_multiplex_fp16.safetensors | `sam3.1_multiplex_fp16.safetensors` |
| H3 latent 高清模型 | https://huggingface.co/LBH-123-AI/Minimax_h3_latent_Upscaler/resolve/main/minimax_h3_latent_upscaler_3d_conv_v1/minimax_h3_latent_upscaler_3d_conv_v1_fp16.safetensors | 下载后放在 `latent_upscale_models/` 根目录 |

原有 33 项模型的**精确目标路径、目标文件名、字节数**以 [`models/manifest.json`](models/manifest.json) 为准；官方远程路径和必要重命名以 [`models/SOURCES.md`](models/SOURCES.md) 为准。可选 H3-Image 使用 [独立三文件说明](models/H3_IMAGE.md) 和固定版本下载元数据，不在旧安装 profile 内。

## 模型配置方法

以下两种方式任选其一，不要重复配置。

### 方式 A：复制或硬链接到 ComfyUI（推荐）

先将下载文件按清单整理到 `D:\H3-Workbench-Models`，然后在 ComfyUI 便携版根目录运行：

```bat
python_embeded\python.exe video-workbench\scripts\install_models.py "D:\H3-Workbench-Models" --comfy-root "." --profile core-h3
```

只有明确安装完整 33 项时才改用 `--profile full`。脚本会校验文件名、已登记的 SHA256 和字节数，再复制到 `ComfyUI\models\`。若临时模型目录与 `ComfyUI\models` 位于同一磁盘，可加 `--link` 使用硬链接，避免重复占用空间；跨盘不要加。

### 方式 B：保留外置模型目录

1. 将 [`extra_model_paths.example.yaml`](extra_model_paths.example.yaml) 复制为 `ComfyUI\extra_model_paths.yaml`。
2. 把 `base_path` 改成整理后的模型根目录，例如 `D:/H3-Workbench-Models`。
3. 保留各类目相对路径不变，重启 ComfyUI。

采用方式 B 时，最终校验要额外传入 `--model-root "D:\H3-Workbench-Models"`。模型目录结构示例见 [`models/README.md`](models/README.md)。

## AI 提示词优化（可选）

普通本地生成不需要 API 密钥。“AI 优化提示词”可配置 DeepSeek：在本目录创建 `deepseek.key`，只写入密钥；也可使用环境变量 `DEEPSEEK_API_KEY`。密钥文件已被 Git 忽略，不要提交或分享。

## 模型包

完整路径、目标文件名、字节数和已登记的 SHA256 见 `models/manifest.json`，目录说明见 `models/README.md`。**逐文件官方地址、重命名规则及 Agent 安装步骤见 `models/SOURCES.md`。** Muse V3.0 FP8 仍没有完全匹配的公开文件；realism engine 仍使用原来的夸克链接。这两项已在文档中标明。

新用户先安装 7 个核心 H3 权重（71.164 GiB），全部可从 `https://huggingface.co/Comfy-Org/MiniMax-H3` 按清单相对路径直接下载。核心配置校验：

```bat
python_embeded\python.exe video-workbench\scripts\verify_workbench.py --profile core-h3
```

省略 `--profile` 时默认校验核心七项；完整 33 项必须显式传入 `--profile full`。已登记 SHA256 的文件会校验实际内容；其余文件只校验字节数并显示“待核实”。

直接校验已整理的核心模型目录：

```bat
python scripts\verify_workbench.py --model-root "D:\H3-Workbench-Models" --comfy-root ".." --profile core-h3
```

整理本地模型目录（不授予公开上传权限）：

```bat
python scripts\prepare_cloud_package.py --model-root "<MODEL_ROOT>" --output "<LOCAL_OUTPUT>" --profile core-h3 --mode copy
```

同盘可使用 `--mode hardlink` 避免重复占用空间；跨盘必须使用 `copy`，先用 `--dry-run` 检查。只有明确取得公开分发条件时才使用 `--purpose public`：该模式会阻断 `unknown` 或未确认允许再分发的项目，并要求用 `--license-file "模型相对路径=实际许可文本路径"` 为清单内每一项附上许可文本（可重复传入）。生成后仍须人工复核 `DISTRIBUTION_NOTICE.md`，脚本成功不等于免除作者条款。

## 自动安装的第三方节点

- `akatz-ai/h3-relay`
- `kijai/ComfyUI-KJNodes`
- `lbouaraba/comfyui-krea2edit`
- `lquesada/ComfyUI-Inpaint-CropAndStitch`
- `LBH-123-AI/Comfyui_Minimax_h3_latent_Upscaler`
- `Rkkss/ComfyUI-Spectrum-MOSS`

MiniMax H3、Qwen 2.1、SAM3、SeedVR2 和循环节点由新版 ComfyUI 本体提供。某些加速注意力还依赖本机显卡与 ComfyUI 的 optional attention runtime；不能用时应切换普通注意力，而不是强行安装不兼容的 GPU 包。

## 数据与隐私

- 服务只监听 `127.0.0.1`。
- 已存在的旧数据目录 `D:\H3_Workbench` 会继续使用；首次启动从固定磁盘中选择剩余空间充足的位置，不要求存在 D 盘。可用 `H3_WORKBENCH_DATA_DIR` 显式指定参考素材和生成结果目录。
- 项目默认保存在 `%USERPROFILE%\Documents\H3 Workbench`，可在设置中更改项目根目录；数据目录或项目目录变更均不会自动迁移旧内容。
- 应用与自有 ComfyUI 日志位于运行目录 `logs/`，每个当前日志最大 10 MB、保留 5 个轮转备份。请求日志不记录 URL、素材名或查询参数；日志和诊断包会脱敏常见令牌、Cookie 与密钥。
- 仓库不包含人物母图、测试生成素材、浏览器 Cookie、API 密钥或模型权重。

## 检查更新与安全升级

工作台启动后会检查官方仓库的最新 Release；也可以在“设置 → 程序更新”手动检查或关闭启动检查。发现新版时显示版本号和发布说明，只有你点击“立即升级”才会下载和安装，不会在后台静默更新。

升级前请保存项目并返回项目启动页，等待活动任务结束。更新只替换工作台程序、前端构建和其依赖，不替换 ComfyUI、第三方节点、模型、项目、素材、生成结果或设置。新版未通过启动检查时会恢复旧版；具体安全边界、发布打包和故障处理见 [`docs/UPDATES.md`](docs/UPDATES.md)。

## 画布项目列表

点击左上角项目名称旁的箭头打开项目列表，可搜索、切换或新建画布；直接编辑左上角名称即可重命名。切换前会先保存当前项目，生成或提示词优化期间暂不能切换。

每个项目独立保存节点、连线、视口和素材到项目文件夹，空画布也会保存。列表中的“协作”当前仅显示说明，不提供在线共享。保存失败时界面会提示并保留当前画布，避免切换后丢失修改；多个窗口编辑同一项目时会通过项目锁和 revision 阻止旧版本覆盖新版本。

删除节点不会立即删除项目素材；孤儿素材清理由独立操作执行，并保留历史版本仍引用的文件。替换素材只有在写入成功后才会切换引用。

## 队列与通知

后台队列在后端持久化，关闭浏览器标签页不会取消排队或生成。单个任务超过 60 分钟没有返回结果会标记为 `COMFY_TIMEOUT` 并允许按原配方重试；取消只删除目标排队项，且仅在目标任务正在执行时发送中断。任务完成、失败和队列清空时，工作台显示页内提示；在设置中启用通知并允许浏览器权限后，也会发送系统通知。标签页关闭期间无法弹出浏览器通知，重新打开时会汇总提示已结束的任务。

## 在画布上生成

用户要看到的图片或视频，标准路径是可见节点：创建 → 连接 → 提交 → 等待终态。步骤见 [`docs/AGENT_MANUAL.md`](docs/AGENT_MANUAL.md)。协议 v2 的 `apply`／`wait` 和向 `8188` 直接提交 `/prompt` 不能代替这条回路。接口索引见 [`docs/AGENT.md`](docs/AGENT.md)，日常约束见 `.agents/skills/comfyui-infinite-canvas/SKILL.md`。

不同 Agent 可接力同一项目：`state(view=context)` 返回持久化的目标、验收标准、已验证结论、下一步和活动任务，`handoff.update` 用于接手与交接。画布顶栏“接力”提供相同记录；暂停只作协调提示，不取消任务，写入仍受 revision 冲突保护。

在便携版根目录下安装本仓库时，从仓库目录调用同级的便携版 Python。

```bat
..\python_embeded\python.exe agent_cli.py state --project prj_xxx
..\python_embeded\python.exe agent_mcp.py
..\python_embeded\python.exe scripts\agent_benchmark.py
```

## 常用开发检查

```bat
python -m pip install --require-hashes -r requirements.lock
npm ci
npm run browser:install
npm run build
npm run test:all
```

`test:all` 依次运行全部 Python 单元／故障注入测试、已登记的纯 Node 测试文件和隔离浏览器／后端测试文件；不需要真实模型、ComfyUI 任务或用户项目。浏览器默认使用 Playwright 托管 Chromium，也可用 `CHROME_PATH` 指定浏览器；后端浏览器测试默认使用 PATH 中的 `python`，可用 `H3_TEST_PYTHON` 覆盖。CI 配置见 `.github/workflows/ci.yml`，覆盖 Windows 默认编码、UTF-8、前端构建及临时目录中的隔离验收。

更新 Python 版本约束后，在便携版根目录执行 `python_embeded\python.exe video-workbench\scripts\generate_requirements_lock.py` 重建哈希锁。`requirements.txt`、`requirements.lock` 和生成脚本的变更必须放在同一个可独立审查的提交中。
