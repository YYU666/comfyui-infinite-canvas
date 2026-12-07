# 云端图片与审图

在画布工具栏打开「云服务设置」，分别保存 OpenAI 和 Google Gemini 的 API Key。Base URL 留空使用官方服务，也可填写公开 HTTPS 地址。仅在显式设置 `H3_WORKBENCH_TEST_MODE=1` 时，工作台才接受 `http://localhost:端口` 或 `http://127.0.0.1:端口` 的本机测试服务。测试连接会检查服务商的模型列表。清除本机配置后，工作台会读取对应的 `OPENAI_API_KEY` 或 `GEMINI_API_KEY` 环境变量。Windows 将保存的密钥以当前用户的 DPAPI 加密，凭据存放在应用状态目录。

右键添加「云端图片生成」。选择模型、比例或尺寸，输入提示词并提交。图像编辑可按所需顺序连接最多 10 张项目图片，总输入上限为 14 MiB。生成和审图会将本次提示词及选中的项目图片发给所选服务商，费用按其账户计算。云端生成独立于本机 ComfyUI。成品以 PNG 保存到项目的 `outputs/`，可从成品节点预览、下载或接入下游。回执记录实际请求的模型、尺寸、质量或比例、参考数和耗时。

| 服务商 | 图片预设 |
| --- | --- |
| OpenAI | GPT Image 2.6、GPT Image 2.5，官方直连使用对应的 Sunburst ID。可选 low、medium、high 及模型支持的尺寸。 |
| Gemini | Nano Banana 2.1、Gemini 3 Pro Image、Gemini 3.1 Flash Image、Gemini 3.1 Flash Lite Image。尺寸和比例按模型显示。 |

两家都可手填模型 ID。自定义服务需要实现对应的 OpenAI Images / Responses API 或 Gemini generateContent API。连接测试验证鉴权与模型列表，模型调用权限由实际账户决定。

取消任务会断开本地连接并释放工作台执行槽。请求一旦抵达服务商，处理和计费由服务商决定。

## 当前画布 Agent

在已打开的可写画布通过 `canvas_create_node` 创建 `cloud_image`，用 `canvas_update_node` 设置 `cloudProvider`、`cloudModel` 和提示词。OpenAI 可设 `cloudSize` 和 `cloudQuality`。Gemini 可设 `cloudGeminiSize` 和 `cloudRatio`。可选使用 `canvas_connect_nodes` 依序连接素材，经 `canvas_generate_node` 提交（`wait:false`），用 `canvas_wait_for_node` 等待和 `canvas_get_state` 核对成品节点的 `media`。

`canvas_cloud_review_image` 接收 `nodeId` 或 `assetPath` 二选一，以及 `requirements`、可选 `provider` 和自定义 `model`。默认视觉模型是 OpenAI `gpt-5.4-mini` 和 Gemini `gemini-3.1-flash-lite`。返回 `pass`、0–100 的整数 `score`、`issues`、`suggestedPromptFix` 和 `summary`。受保护的 `POST /api/cloud/review-image` 使用相同参数，并要求 `projectId`。

模型和请求字段参考 [OpenAI 图片生成](https://developers.openai.com/api/docs/guides/image-generation)、[OpenAI 视觉输入](https://developers.openai.com/api/docs/guides/images-vision)、[Google 图片生成](https://ai.google.dev/gemini-api/docs/image-generation) 和 [Google GenerateContent](https://ai.google.dev/api/generate-content)。
