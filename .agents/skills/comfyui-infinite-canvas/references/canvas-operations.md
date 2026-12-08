# 当前页工具与页桥

WebMCP 注册和 HTTP 页桥执行同一页面的操作。以当前页注册工具的 schema 与 `canvas_create_node` 的 `preset` 枚举为准。客户端无法查看页面 schema 时，查公开实现 [canvas-mcp.js](../../../../src/canvas-mcp.js)。HTTP 页桥还受 [canvas_page_bridge.py](../../../../canvas_page_bridge.py) 的允许列表限制。stdio 的资源与工具见 [Agent 接入](../../../../docs/AGENT.md)。

## HTTP 调用

使用工作台返回的地址。请求带 `X-H3-Token`，POST 发送 UTF-8 JSON。

1. `GET /api/agent/canvas/current` 可选 `projectId`，返回 `epoch`、`sessionId`、`projectId`。路由只在可操作页中选择，`visible` 表示页面可写，与系统窗口是否在前台无关。`NO_VISIBLE_CANVAS` 或 `AMBIGUOUS_CANVAS` 时，先由用户在现有页面打开项目或留下一个目标页面。
2. `POST /api/agent/canvas/commands` 携带路由三字段、唯一 `opId`、`tool`、`args`。Agent 只发命令，心跳和回执由前端管理。
3. `GET /api/agent/canvas/commands/<opId>` 返回 `queued`、`dispatched`、`done`、`expired` 或 `unknown`。检查 `done` 和内层 `result.ok`。生成回执表示页面工具已返回，任务终态按手册核验。

同一 `opId` 加相同命令可查询原回执，参数变更会冲突。命令超时、`dispatched` 或 `unknown` 时，先按原 ID 查回执并核对节点和队列。避免换 ID 重交生成。遇到 `CANVAS_EPOCH_CHANGED` 或会话变化时重新读路由，旧命令保持原状。写入或保存失败时按手册停手。

## 实用边界

- `canvas_get_state` 可用 `nodeId` 读取节点和相关边，默认省略长提示词，确有需要才传 `includePrompt:true`。节点完整 ID 取自页面状态或创建回执。
- `canvas_wait_for_node` 经页桥接受 1000–20000 ms，缺省为 20000。直接 WebMCP 也显式用 20000，避免使用页面工具较长的默认等待。异步命令每轮等待用新 `opId`，持续核对同一任务。
- 队列完成通知为 `GET /api/agent/canvas/events?after=<cursor>&timeoutMs=20000`，上限 25000 ms。按返回的 `cursor` 续等，按 `projectId`、`nodeId`、`jobId` 匹配 `done`／`error`／`cancelled` 事件。空列表表示本轮没有新事件。最终仍查当前页。
- 在现有启动器或项目页用 `canvas_open_project` 或 `canvas_create_project` 切换项目。切换后重新取路由。使用 `canvas_retry_save` 处理普通保存失败，版本冲突时保留本页结果并停止写入。
- 用 `canvas_inspect_node` 查看真实任务的 ComfyUI 工作流副本。以 `opened:true` 确认查看器已载入。历史结果按自身任务定位，查看副本的修改不会自动写回项目。
- `canvas_download_video` 接受无账号密码的 HTTP(S) 分享链接。可复用下载节点的 `nodeId` 或为新节点提供成对的 `x`、`y`。`wait:false` 提交后从下载节点读取 `downloadStatus` 和 `message`，`done` 时按 `videoNodeId` 核对已保存素材。
- `canvas_open_reference_library` 只打开当前页的参考库界面。原站内容和导入是否成功需分别确认。走页面提供的导入与保存入口，避免批量抓取或自动生成。
