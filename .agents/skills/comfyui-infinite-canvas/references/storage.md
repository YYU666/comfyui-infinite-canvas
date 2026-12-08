# 保存、结果与备份

| 目录 | 内容与配置 |
| --- | --- |
| `<PROJECTS_ROOT>/<项目名>/` | 项目库。通过设置页或 `H3_PROJECTS_ROOT` 配置。 |
| `<DATA_DIR>/references/`、`<DATA_DIR>/generated/` | 工作台启动 ComfyUI 时配置的输入与输出目录。通过 `H3_WORKBENCH_DATA_DIR` 或已保存的数据目录设置。若使用已有 ComfyUI 实例，核实该实例的目录。 |
| `<RUNTIME_DIR>/` | 本地配置、实例记录和日志。可用 `H3_WORKBENCH_RUNTIME_DIR` 配置。数据目录选择保存在 `data-directory.json`。 |

沿用已核实的实际配置。磁盘不可用时先报错，迁移需用户同意并保留原数据。

项目目录含 `project.json`、内容寻址的 `assets/`、交付文件 `outputs/`、`exports/`、`backups/` 和可重建的 `.cache/`。通过当前页保存，保留 revision 冲突保护。上传用现有画布界面。复用已保存素材时，`canvas_import_asset` 需要素材节点与 `assets/<64位十六进制>.<扩展名>` 格式的 `assetPath`。

可见结果按 [手册第 4 节](../../../../docs/AGENT_MANUAL.md#4-标准配方)验收。结果节点的 `media` 可含 `url`、`filename`、`subfolder`、`type` 或 `assetPath`。`hasMedia` 只是标志。用文件位置核对成品，避免按修改时间猜测。Take 的 `comfy://view?…` 引用 ComfyUI 原输出。需要项目内交付副本时先导出并验证 `outputs/`，再考虑清理外部输出。

项目 ZIP 包含 `project.json`、`assets/` 和 `outputs/`，依赖外部输出的引用需另行核验。完整备份使用经过验证的导出，或在项目停止写入后复制整个目录。单独的 JSON 快照可保留引用，需另备份素材。历史 IndexedDB 记录只用于迁移。保留浏览器站点数据、运行时配置及原项目，避免重置导致损失。

模型按 [安装规程](../../../../AGENTS.md) 放入 ComfyUI 模型目录，或用 `extra_model_paths.yaml` 指向外置模型根。结果报告写明可见结果节点及已核实的文件位置，避免暴露凭据和私人素材路径。
