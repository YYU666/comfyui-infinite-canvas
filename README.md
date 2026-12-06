# Refmuse 0.1.1 Windows 独立画布预览

本地项目画布、素材、图片调色及当前画布 Agent。浏览器通过本机独立端口访问。默认状态目录位于当前用户的 LocalAppData 下的 Refmuse/StandalonePreview-0.1，与 1.2 正式版分开。

## 安装与启动

解压专用 Windows ZIP 到新目录。使用 Python 官方 Windows 页面提供的 **CPython 3.12 x64**，确认 py -3.12 可用。预览已经包含构建好的前端，使用现有 Chromium、Chrome 或 Edge 即可打开。启动画布使用 Python 锁定依赖，不需要 ComfyUI、Torch、模型或另行配置 FFmpeg。 [Python 官方 Windows 下载](https://www.python.org/downloads/windows/)

~~~powershell
py -3.12 -m venv .venv-preview
.\.venv-preview\Scripts\python.exe -m pip install --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements.lock
.\start-preview.cmd
~~~

遇到下载摘要不符时，先丢弃该下载。可从 PyPI 对应版本的 **Download files** 获取适用于 CPython 3.12 x64 的 wheel，核对其 SHA-256 与 PyPI 页面和 requirements.lock 均一致，将齐全的轮子放在独立目录后离线安装。 [imageio-ffmpeg 0.6.0 官方文件](https://pypi.org/project/imageio-ffmpeg/0.6.0/#files)

~~~powershell
.\.venv-preview\Scripts\python.exe -m pip install --no-index --find-links .\wheelhouse --only-binary=:all: --require-hashes -r requirements.lock
.\.venv-preview\Scripts\python.exe -m pip check
~~~

浏览器会打开项目页。新建项目后可上传素材、调色并保存和重开。关闭时在启动控制台按 Ctrl+C。

## 手绘及可选 Pixal3D

手绘使用本地画层，内置原有 8 支和新增 5 支笔刷。实验 Pixal3D 校准六视角走单独的 Windows 原生环境，随包提供适配器代码。当前固定 CUDA rasterizer 的许可限非商业研究及评估。安装、模型授权、固定文件和行尾校验见 [Pixal3D 实验说明](docs/PIXAL3D_PREVIEW.md)。

## 可选模型集成，待本发行构建真机验收

ZIP 内含 Refmuse 的 Qwen Standard 和 H3 Worker 启动脚本、配方、队列接线和回执代码。实际采样使用用户单独准备的 PotionUI 工程、引擎依赖和模型权重。此前实卡回执来自另一冻结构建，本发行用 CPU 合成 Worker 核验入口与归档。以下是给已具备独立引擎环境的测试者的配置说明。

1. **独立 Worker Python**。将 Worker 跟画布的 .venv-preview 分开。此前 Windows 实卡验收使用独立 PotionUI 仓库提交 c2c9e88954a4e5fd37d107382c78e53f71d2113c。按该工程依赖准备独立解释器，从 PyTorch 官方选取与独立引擎、Windows x64、Python 和 NVIDIA 驱动相容的 CUDA wheel。上游源码与 Torch 获取入口可核对，本包未验证从零配置任意 CUDA 组合。 [PotionUI 固定提交](https://github.com/PotionUI/PotionUI/tree/c2c9e88954a4e5fd37d107382c78e53f71d2113c) · [PyTorch 官方安装](https://pytorch.org/get-started/locally/)
2. **H3 视频补齐 Worker 项目校验依赖**。包内 requirements-h3-worker-bridge.lock 是宿主锁中六项项目校验依赖的子集。把这六项安装到配置给 H3 的独立解释器，同时保证该解释器已有 psutil。已批准的 CPython 3.12 x64 六轮子目录可用 --no-index --find-links 指向该目录，并保留 --require-hashes。该子集不会安装 Torch、引擎或模型。 [PyPI 官方包索引](https://pypi.org/)
3. **执行视频工具**。从 FFmpeg 官方下载页选择其列出的 Windows builds，解压后将同时包含 ffmpeg.exe 和 ffprobe.exe 的 bin 加入本次启动的 PATH。需要明确指定 FFmpeg 时，将 IMAGEIO_FFMPEG_EXE 设为该 exe 的绝对路径。可在启动前执行 ffmpeg -version 和 ffprobe -version。 [FFmpeg 官方下载](https://ffmpeg.org/download.html#build-windows)

在启动画布前，按下表为所需适配器设置本机绝对路径。三个字段分别指向 Worker 的 python.exe、独立引擎源码目录和已经准备好的模型根目录。

| 集成 | 启用与路径配置 | 固定配方 |
| --- | --- | --- |
| Qwen Standard | REFMUSE_QWEN_IMAGE=1；REFMUSE_H3_IMAGE_PYTHON、REFMUSE_H3_IMAGE_ENGINE、REFMUSE_H3_IMAGE_MODELS。编码器另置时可设 REFMUSE_H3_IMAGE_TEXT_ENCODERS。独立解释器需要 psutil、Pillow 和其引擎依赖。 | Standard 40 步图生图，项目内有序参考。 |
| H3 八步 | REFMUSE_H3_VIDEO_PYTHON、REFMUSE_H3_VIDEO_ENGINE、REFMUSE_H3_VIDEO_MODELS。独立解释器需要前述项目校验依赖、psutil 和引擎依赖。 | 纯文生视频，16:9、480P、界面 5 秒，Turbo 八步。 |
| Pika Flex 六步 | 共用 H3 视频配置。首帧用 FL2VA 和 `loras/pika_h3_flex_fl2va_v1_bf16.safetensors`。动作参考用 REF2VA 和 `loras/pika_h3_flex_ref2va_v1_bf16.safetensors`。 | 480P、16:9 或 9:16、124 帧、24fps。首帧配方连接一张图片。动作配方连接人物图、动作 MP4 和独立原曲各一份。 |
| pi-H3 1.5 四步 | 缺件检查默认读取视频模型根目录下的 `MiniMax-H3-Pruned` 和 `pi_h3_1_5_4step_adapter`。可以用 `REFMUSE_PI_H3_BASE` 和 `REFMUSE_PI_H3_ADAPTER` 指定本地绝对路径。 | 画布显示原生底模、原生 503,383,808 字节 adapter 及加载器的缺项。四步执行在设备验收后开放。 |

在独立画布「视频生成」节点的「视频配方」选择执行路径。Pika 动作参考需要 124 帧恒定 24fps 的 MP4 和与之等长的独立音轨，例如原片无损抽取的 AAC/M4A。原曲参与参考编码，结果封装同一份压缩音频。画布在入队前核对已保存连线与项目素材，第一次提交逐字节核对所选模型，耗时取决于本机磁盘。结果实际时长为 124/24 秒。

Qwen 所需的三份基础权重按原目录放置。扩展 LoRA 可留空。本包内 models/manifest.json 列出 H3 底模、编码器、VAE、Turbo 的文件和字节数。使用前在各上游确认条款。 [Qwen 转换权重](https://huggingface.co/Comfy-Org/Qwen-Image-2.1/tree/main) · [H3 转换权重](https://huggingface.co/Comfy-Org/MiniMax-H3/tree/main)

- diffusion_models/qwen_image_2.1_int8_convrot.safetensors
- text_encoders/qwen3vl_8b_int8_convrot.safetensors
- vae/qwen_image_2.1_vae_bf16.safetensors

### SeedVR2 3B 图片高清

通过现有 Python 环境配置本地 `PotionUI v0.3.0` 和模型根目录。Worker 需要具备 CUDA 的 PyTorch，以及已有的 Pillow、NumPy、safetensors 和 psutil。模型根目录包含 `diffusion_models/seedvr2_3b_int8_convrot.safetensors` 和 `vae/seedvr2_ema_vae_fp16.safetensors`。

~~~powershell
$env:REFMUSE_SEEDVR2_IMAGE = '1'
$env:REFMUSE_SEEDVR2_IMAGE_PYTHON = $WorkerPython
$env:REFMUSE_SEEDVR2_IMAGE_ENGINE = $PotionRoot
$env:REFMUSE_SEEDVR2_IMAGE_MODELS = $ModelsRoot
~~~

使用绝对路径并重新启动独立预览。添加 **图片高清** 节点，连接项目内一张已保存的 PNG，并选择 1.5× 或 2×。输出按模型要求向下对齐到 16 像素的倍数，结果卡显示原图和实际成品尺寸。8 位透明输入的 Alpha 随成品保存，半透明边缘保留原图颜色。成品和回执归属当前项目，可在项目重开后从结果卡和生成记录查看。

### Krea 2 Turbo 本地预览

在按上表配置独立图像 Worker 的 Python 和引擎路径后，准备已有的官方 Turbo FP8 底模、Qwen3-VL 4B FP8 编码器及 Qwen Image VAE。使用 Krea 2 Community License 和各文件适用的条款。包内提供权重校验命令，使用已有文件并生成本机回执。[模型来源](https://huggingface.co/Comfy-Org/Krea-2)

~~~powershell
.\.venv-preview\Scripts\python.exe .\native_krea_turbo.py --models "$KreaModels" --proof "$KreaProof"
$env:REFMUSE_KREA2_TURBO = '1'
$env:REFMUSE_KREA2_TURBO_MODELS = $KreaModels
$env:REFMUSE_KREA2_TURBO_PROOF = $KreaProof
~~~

`$KreaModels` 和 `$KreaProof` 使用绝对路径。重新启动预览后，从画布添加 **Krea 2 Turbo**。该节点使用 768 × 768、8 步的文生图配方，输出 RGB PNG。

~~~powershell
& $env:REFMUSE_H3_VIDEO_PYTHON -I -m pip install --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-h3-worker-bridge.lock
& $env:REFMUSE_H3_VIDEO_PYTHON -I -B -X utf8 .\native_h3_video_worker.py --probe-dependencies
~~~

依赖探针使用实际配置的 H3 解释器核对项目校验导入和 psutil，无需加载引擎、模型或 CUDA。缺模型、解释器或引擎入口时执行器不就绪，不入队。H3 的项目校验依赖缺失时也会在注册及提交时拒绝。文件和基础导入齐全只表示可以按配方进入本机队列。Torch、CUDA、FFmpeg、引擎 ABI 或推理期间的错误仍可能使试验作业失败，不会自动改用其他引擎。模型仅由使用者从相应上游自行取得，并按原许可与地域条款使用。

独立测试版关闭兼容工作流执行、自动更新、第三方在线服务与未验收的其他 3D AI 入口。PotionUI 上游 GPL-3.0 源码、Torch、模型、Python 和独立 FFmpeg 安装包由用户自行获取。 [PotionUI 许可](https://github.com/PotionUI/PotionUI/blob/c2c9e88954a4e5fd37d107382c78e53f71d2113c/LICENSE)
