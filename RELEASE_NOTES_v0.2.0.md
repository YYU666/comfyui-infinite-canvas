# Refmuse 0.2.0 Windows 独立版

- 本地 AI 图片支持 Qwen 2.1 原生参考图、可选 Krea 2 Turbo 和 SeedVR2 3B。手绘画板保留多层、蒙版和项目内素材。
- Native3D 提供 FBX／GLB 资产预检和本机几何工具。Pixal3D 六视图为可选实验入口，依赖独立环境和模型，许可与配置见 [Pixal3D 实验说明](docs/PIXAL3D_PREVIEW.md)。
- PCG 支持 16-bit 地形高度图回读与导出，以及程序化场景的工序检查、编辑、保存和恢复。
- AI 视频提供 H3 八步和 Pika Flex 六步队列。H3/Pika 默认以 `REFMUSE_H3_VIDEO_HEADROOM_MIB=5120` 为显存余量。pi-H3 1.5 缺件时在入队前拦截，队列新增零项。原生权重补齐后单独验收四步推理。
- 独立视频编辑使用本机 FFmpeg，覆盖水印修补、绿幕和断点续导出。OpenMotion 与转录作业在此独立发行配置中返回 409。

## Qwen 原生性能和画质

基准来自 RTX 3090 Ti 的历史 P0 实卡对照。ComfyUI 0.45.0 的 `outputs/refmuse-t04b-n1/measurements.json` 中，`comfy-warm.publication_ms` 为 26823.8839 ms，约 26.82 秒。独立版无需启动 ComfyUI。

P0 `p0-bench-results/summary.json` 使用同一「人像2」参考、512×672、40 步、Euler／simple、CFG 1、seed 0、无 LoRA。设置 `REFMUSE_QWEN_INT8_CONVROT_FAST=0` 的 P0-a 常驻路径三次均与冷启动基线 PNG 的 SHA-256 一致，RGB 8-bit MAE 为 0。`REFMUSE_QWEN_INT8_CONVROT_FAST` 默认关闭。手动设为 `1` 的 P0-b 在不使用 Triton 和 SageAttention 的冷、热两轮都产生像素变化。两轮相对独立原生基线的全图 RGB 8-bit MAE 均为 2.187953，PSNR 均为 32.6148 dB。这些数字对应原型基准条件，正式包实测另见同包回归报告。

P1 默认沿用 `sdpa` 并关闭 FirstBlockCache，旧项目仍按原配方执行。支持的环境可选用 Triton 融合 ConvRot 和 SageAttention2 SM86，并在画布选择「极速 (FirstBlockCache)」档。

P1 历史实测以 `summary.json` 为准。512×672 热跑标准 20.86 秒，极速 14.27 秒，其中极速采样 6.06 秒，极速相对标准的面部 PSNR 为 37.18 dB。1024×1024 热跑标准 49.31 秒，峰值显存 19.95 GB，标准冷解码 1.04 秒、热解码 1.07 秒，极速热跑 26.02 秒。

## 校验与启动

将 `Refmuse-0.2.0-windows.zip` 的 SHA-256 与同名 `.sha256` 首列比对，再用 ZIP 内的 `release-files.json` 校验各成员。`standalone-package.json` 和 `dist/standalone-preview.json` 记录发行版本、基线和构建提交。解压后按 [README](README.md) 配置本地依赖并启动。
