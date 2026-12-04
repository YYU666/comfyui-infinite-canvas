# Refmuse 0.1.0 独立测试版 · Windows 画布预览

预览 ZIP 解压后使用官方 Windows x64 Python 3.12 和哈希锁安装宿主依赖。独立的数据目录与更新边界允许与 1.2 正式版并行。

- 本地项目画布、素材、程序化调色、保存重开和当前画布 Agent。
- 手绘画板增加 5 支内置笔刷，保留原 8 支。画笔预览和图层保存留在同一画布。
- Pixal3D 校准六视角为可选实验适配器，接入保存、GLB 材质预览与重开。需要使用者自备独立 Windows/CUDA 环境、官方授权模型和校准六张 RGBA 图。目前固定 nvdiffrast 的许可仅允许非商业研究或评估，不能作为商业生产运行链。安装和获取边界见 [Pixal3D 实验说明](docs/PIXAL3D_PREVIEW.md)。
- Qwen Standard 40 步与 H3 八步提供可选 Worker 接线。上一发布基线有单张 Qwen 实卡回执，合并包的 Qwen 入口另做回归。H3 仍待本包真机。模型和独立引擎自备。
- 独立画布启动无需 ComfyUI。兼容插件、旧工作流执行、自动回退及自动更新均关闭。pi-H3 1.5、PartField AI、角色替换与图片/视频高清二采不在此次范围。
- 预发行资产为 Refmuse-0.1.0-standalone-preview-windows.zip。使用 [README](README.md) 安装，按对应 ZIP 摘要核对逐文件清单和验收记录。
