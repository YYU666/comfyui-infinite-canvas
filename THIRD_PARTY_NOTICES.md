# 第三方节点声明

## Three.js 3D 模型预览

Native3D 预览使用 [Three.js](https://github.com/mrdoob/three.js) 0.187.0。

```text
The MIT License

Copyright © 2010-2026 three.js authors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

## Motion Canvas 口播动效预览

画布试验预览使用 [Motion Canvas](https://github.com/motion-canvas/motion-canvas) 的 `@motion-canvas/core` 和 `@motion-canvas/2d` 3.17.2。

```text
MIT License

Copyright (c) 2022 motion-canvas

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## BFL 提示词扩写指令

`src/flux3-klein-prompts.js` 摘录 Black Forest Labs 的 `t2i` / `i2i` PUP 指令，进行了 JavaScript 模块包装与换行转义适配。

- Copyright 2026 Black Forest Labs, Inc.
- 来源：[flux-3-image-klein / src/flux3/pup_prompts.json](https://github.com/black-forest-labs/flux-3-image-klein/blob/bfc8889a4497f846416f253a3972a1941ac698b9/src/flux3/pup_prompts.json)。
- 代码许可：[Apache License 2.0](https://github.com/black-forest-labs/flux-3-image-klein/blob/bfc8889a4497f846416f253a3972a1941ac698b9/LICENSE)，本仓库 [LICENSE](LICENSE) 包含协议全文。
- 上述声明仅涉及提示词源码，不授予 FLUX Kommunity 模型权重的使用或再分发许可。

## 历史兼容目录的第三方节点声明

下表记录历史兼容目录引用过的仓库及 commit。独立测试包不使用或分发这些节点。节点许可证独立于工作台 Apache-2.0，也独立于模型许可证。机器可读清单见 [`third_party/nodes.json`](third_party/nodes.json)，一致性由 `test_license_inventory.py` 校验。

| 节点目录 | 上游作者／仓库 | 锁定 commit | 许可证 |
|---|---|---|---|
| `h3-relay` | `akatz-ai/h3-relay` | `e2a7665b6eb8ea37a88c0de2c9c6b69a8f7c9220` | GPL-3.0 |
| `ComfyUI-KJNodes` | `kijai/ComfyUI-KJNodes` | `b5316a9e247338dc1460df8e4d01e906c566299c` | GPL-3.0 |
| `comfyui-krea2edit` | `lbouaraba/comfyui-krea2edit` | `13ef60f20828949becada815d3cbc371eb5ccaab` | Apache-2.0 |
| `ComfyUI-Inpaint-CropAndStitch` | `lquesada/ComfyUI-Inpaint-CropAndStitch` | `6005efc02f7745649118edd89cdd084c2b9bd3ae` | GPL-3.0 |
| `Comfyui_Minimax_h3_latent_Upscaler` | `LBH-123-AI/Comfyui_Minimax_h3_latent_Upscaler` | `40316cf008b2fd8663263270669eb4da23f89d2c` | MIT（Copyright 2026 LBH-123-AI） |
| `ComfyUI-Spectrum-MOSS` | `Rkkss/ComfyUI-Spectrum-MOSS` | `1e5eb359160b50be02ff95d1a93f22af2947888c` | GPL-3.0 |

这里只记录许可证文本中明确出现的 SPDX 标识，不推断 `only` 或 `or-later`。重新分发节点、修改版或聚合包时，必须保留原许可证、版权和修改声明，并按适用许可证提供对应源码及修改信息。GPL 节点不得因与本工作台一起安装而被改写为 Apache-2.0。
