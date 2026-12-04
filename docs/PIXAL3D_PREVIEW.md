# Pixal3D · 校准六视角实验入口

**当前固定 CUDA 路径限非商业研究与评估。** 它在网格材质导出时调用 NVIDIA nvdiffrast 固定提交 253ac4fcea7de5f396371124af597e6cc957bfae。该版许可证第 3.3 节限制用途，不允许直接或间接营利。用户自备此组件同样受约束。商业用途需要另行取得对实际组件适用的授权，或更换运行链并重新验收。 [nvdiffrast 固定许可](https://github.com/NVlabs/nvdiffrast/blob/253ac4fcea7de5f396371124af597e6cc957bfae/LICENSE.txt#L48-L53)

Refmuse ZIP 提供六视图适配器、预检、队列、结果保存及 GLB 预览代码。用户自行准备独立 Windows CPython 3.13 x64、可匹配的 CUDA/Torch、官方源文件、模型和扩展。基础画布继续使用 Python 3.12 的独立环境。用于驱动的本机 Windows 原生扩展尚没有可从零复现并经审定的安装包。本包不包含这些环境、模型或 CUDA 二进制。

## 官方源码、模型和入口字节

从 [腾讯 Pixal3D 源码](https://github.com/TencentARC/Pixal3D/tree/f7cf38429b0bd264f1995f0f8743a88b1c728b94) 检出 f7cf38429b0bd264f1995f0f8743a88b1c728b94。保留 pixal3d/、inference_mv.py、LICENSE 和 NOTICE。腾讯的源码与公开模型快照有 MIT 声明，各自的第三方依赖仍使用各自许可。 [腾讯源码 NOTICE](https://github.com/TencentARC/Pixal3D/blob/f7cf38429b0bd264f1995f0f8743a88b1c728b94/NOTICE) · [腾讯固定模型快照](https://huggingface.co/TencentARC/Pixal3D/tree/b0cb2e1b794cab9aa0ac38a95d794a4d9337437f)

在一个新建的用户自备源码目录，用 Git for Windows 按 CRLF 检出并核验入口：

~~~powershell
git -c core.autocrlf=true clone https://github.com/TencentARC/Pixal3D.git Pixal3D
git -C Pixal3D -c core.autocrlf=true checkout --detach f7cf38429b0bd264f1995f0f8743a88b1c728b94
Get-FileHash -Algorithm SHA256 -LiteralPath .\Pixal3D\inference_mv.py
~~~

预期 Windows CRLF 文件 SHA-256 为 e19d81817fcc0e7fd8c4010b194f6d959265ecb0763162f9a1bf06255d72a275。GitHub 源码 ZIP 常为 LF，官方 LF 文件的 SHA-256 为 875144f73fdf083e92717dcee260035c7391de09fe48f02316ce3ad3bf7aedf9。若从该快照得到已验证的 LF 文件，可在自备隔离副本中只换行尾。以下脚本拒绝其他输入，且在写入前验证转换输出。配置中的 inferenceSha256 仍填写 Windows 预期值。 [Git 的行尾说明](https://git-scm.com/docs/git-config#Documentation/git-config.txt-coreautocrlf)

~~~python
from hashlib import sha256
from pathlib import Path
p = Path("Pixal3D/inference_mv.py")
raw = p.read_bytes()
expected = "e19d81817fcc0e7fd8c4010b194f6d959265ecb0763162f9a1bf06255d72a275"
original = "875144f73fdf083e92717dcee260035c7391de09fe48f02316ce3ad3bf7aedf9"
digest = sha256(raw).hexdigest()
if digest == original:
    converted = raw.replace(b"\n", b"\r\n")
    if sha256(converted).hexdigest() != expected:
        raise SystemExit("CRLF output did not match the expected file")
    p.write_bytes(converted)
elif digest != expected:
    raise SystemExit("Unsupported source bytes")
print(sha256(p.read_bytes()).hexdigest())
~~~

模型使用 [腾讯固定快照 b0cb2e1](https://huggingface.co/TencentARC/Pixal3D/tree/b0cb2e1b794cab9aa0ac38a95d794a4d9337437f)。把 pipeline_mv.json 保持原字节，SHA-256 为 3bd8f005301423604aafbfab126639c675d7dc6968b8113271433f6593901715。ckpts/ 需要下表各文件名的 .safetensors 及同名 .json，权重大小和哈希亦见适配器内固定清单。

| ckpts 基名 | 字节 | SHA-256 |
| --- | ---: | --- |
| slat_flow_img2shape_dit_1_3B_1024_bf16_mv | 5546764048 | 37b75c8f0f089a7e3e825dec035ac83b9c989efd14d0c8ada6a620d2be561c71 |
| slat_flow_img2shape_dit_1_3B_512_bf16_mv | 5546764048 | 043a0d7fc7ee81792fcb22f836c91f5aaf69f4fda15e25c38488db13dd7b77ec |
| ss_flow_img_dit_1_3B_64_bf16_mv | 5359822584 | e7ce63050e317cff70ed2c6dfcc549e668cd948c47347f31985fd4996b4ce5a6 |
| slat_flow_imgshape2tex_dit_1_3B_1024_bf16_mv | 5546960656 | 887fed6155fea44afbdab7130858984765d04a5b809b0993db0d3f0195060d86 |
| ss_dec_conv3d_16l8_fp16 | 147591972 | 1c76d4a40519aa2d711cc263a8404105231ac26db31d946bed48b84fee79009a |
| shape_dec_next_dc_f16c32_fp16 | 948490494 | e3b718d3e43e4f8780e9a24ac6fff231811a67e3b058e336e10fe654c911d581 |
| tex_dec_next_dc_f16c32_fp16 | 948458812 | 97ea69addea2ecd9312910f5f548234665eef51c088386180b7cd5b258645e3c |

**Meta DINOv3 由本人在官方页面接受条款并获准。** 使用官方固定快照 ea8dc2863c51be0a264bab82070e3e8836b02d51 的 config.json 和 model.safetensors，保留授权与文件来源。config.json SHA-256 为 135ecd23e34a70b6fbed8b083fdecb319b7e3a54e3d849258bbe4ddcf1783bb5。权重为 1,212,559,808 字节，SHA-256 为 dcb2e45127cccbf1601e5f42fef165eea275c8e5213197e8dcf3f48822718179。仅将这些合法取得、核过字节的文件登记到自备 HF_HOME 的离线兼容缓存。上游硬编码的缓存查找键是 hub/models--camenduru--dinov3-vitl16-pretrain-lvd1689m，refs/main 使用 ASCII 无 BOM 值 3c276edd87d6f6e569ff0c4400e086807d0f3881，两份文件放在同值的 snapshots 子目录。这个查找键仅用于本地加载已获准文件。 [Meta 官方申请入口](https://huggingface.co/facebook/dinov3-vitl16-pretrain-lvd1689m) · [Meta 固定快照](https://huggingface.co/facebook/dinov3-vitl16-pretrain-lvd1689m/tree/ea8dc2863c51be0a264bab82070e3e8836b02d51) · [DINOv3 许可](https://huggingface.co/facebook/dinov3-vitl16-pretrain-lvd1689m/blob/ea8dc2863c51be0a264bab82070e3e8836b02d51/LICENSE.md)

使用 NAF 固定源码 37f2dfc180f2de53d98bd601109c0da0dd6b0f43 和作者的 naf_release.pth，文件 2,664,431 字节，SHA-256 c096c1ab2217a5c3ac136365f721685e2201379cb69d509cfb0261183847c98f。六视图已经包含透明通道和相机标定，此分支不需要 MoGe 或背景移除模型权重。 [NAF 固定源码](https://github.com/valeoai/NAF/tree/37f2dfc180f2de53d98bd601109c0da0dd6b0f43) · [NAF 作者权重](https://github.com/valeoai/NAF/releases/download/model/naf_release.pth) · [NAF 许可](https://github.com/valeoai/NAF/blob/main/LICENSE)

## Windows 独立环境

现有工位的参考组合是 CPython 3.13.15 x64、PyTorch 2.13.0+cu130、TorchVision 0.28.0+cu130、CUDA Toolkit 13.0.2、VS 2022 C++ Build Tools / Windows SDK、MSVC 14.44、RTX 3090 Ti。运行还用到 Triton Windows 3.7.1.post27、NATTEN 0.21.0、Transformers 4.57.3、CuMesh、cuBVH、O-Voxel、FlexGEMM 和上表 nvdiffrast。CuMesh、O-Voxel、FlexGEMM 的现机安装有 Windows 本地构建改动，相关二进制没有进入本包。干净 Windows 的构建、驱动 ABI 和真实推理须独立验证。 [CUDA 固定安装指南](https://docs.nvidia.com/cuda/archive/13.0.2/cuda-installation-guide-microsoft-windows/index.html) · [PyTorch 官方版本](https://pytorch.org/get-started/previous-versions/) · [Triton Windows 上游](https://github.com/triton-lang/triton-windows/releases)

早期预检按模块名检查 numpy、torch、torchvision、Pillow、OpenCV、trimesh、natten、utils3d、moge、cumesh、o_voxel、flex_gemm、nvdiffrast、transformers、safetensors、easydict、huggingface_hub、plyfile、zstandard、scipy、psutil、jsonschema。各外部依赖按上游获取。cuBVH 也含单独的 NVIDIA 使用条款，不能只按 CuMesh 外层 MIT 判断。 [CuMesh 固定源码](https://github.com/JeffreyXiang/CuMesh/tree/12289e1062f0603f2f0d0771b02e1395d247f26f) · [cuBVH 固定许可](https://github.com/JeffreyXiang/cubvh/blob/ce92267a24ef6ad7d2c8ccbc2ae2c021a6597e70/LICENSE_NVIDIA) · [O-Voxel 固定源码](https://github.com/microsoft/TRELLIS.2/tree/75fbf0183001ed9876c8dbb35de6b68552ee08bd/o-voxel) · [FlexGEMM 固定源码](https://github.com/JeffreyXiang/FlexGEMM/tree/6dd94a859c26ee8246888502eada3dd8ad85532e)

## 配置和画布入口

在预览的独立状态目录创建 runtime/native3d-config.json，路径字段填用户自己的绝对路径。每个项目须绑定同一批六张透明 RGBA PNG 的实际内容摘要和各自相机矩阵。

- pixal3D 配置 pythonExecutable、sourceDirectory、sourceRevision、hfHome、nafDirectory、nafCheckpoint、nafCheckpointSha256。
- pixal3DMV 配置 modelDirectory、modelRevision、inferenceSha256、pipelineSha256、weights、textureWeight、projectCalibrations。weights 填表中前三份权重的 {path, bytes, sha256}，textureWeight 同结构填写第四份，path 相对于模型目录。三个 decoder 由适配器对照固定值。
- 当前项目就绪后，可见画布添加「Pixal3D · 校准六视角（实验）」，按正、右、后、左、俯、仰连同组项目 PNG。首次用 seed 42、1024、低显存、材质输出。缺件、标定和图片不匹配都会拒绝入队。程序不下载模型，也没有 ComfyUI 回退。
