---
name: comfyui-infinite-canvas
description: 在当前 Refmuse 画布上导入素材、编排节点、操作 ComfyUI 工作流和验收可见结果。使用现有可写页面，按 docs/AGENT_MANUAL.md 第 4 节执行。安装与模型配置见仓库根目录 AGENTS.md。
---

# ComfyUI 无限画布

按 [Agent 手册](../../../docs/AGENT_MANUAL.md) 第 4 节执行标准配方。先发现当前页的工具和预设，在同一页面完成建节点、接线、提交、等待和结果核验。复用已有节点与活动任务。缺少可操作页面、发现多写入端或遇到保存冲突时，停止并报告未交付。可见生成必须经过当前页，禁止使用协议 `apply`／`wait`、直接向 ComfyUI 提交或事后贴回结果来绕过画布。

按任务查阅对应入口。

- [Agent 协议](../../../docs/AGENT.md)提供 MCP 资源发现与当前页调用方式。
- [页桥](references/canvas-operations.md)说明路由、回执、超时和工具边界。
- [工作流](references/workflows.md)提供选型、专用端口及模型映射。
- [保存与交付](references/storage.md)说明素材导入、结果定位与备份。
- [安装规程](../../../AGENTS.md)提供安装命令与离线、在线验收。
