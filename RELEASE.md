# Windows 独立版构建

`standalone-release.json` 记录发行版本和已验收基线。本次发行提交必须是该基线的唯一直接子提交，构建时工作树须干净。`package.json` 和 `package-lock.json` 用于构建依赖管理。独立 UI 和宿主版本使用发行版本。

在 Windows 复用与锁一致的本地 Node 依赖，用 CPU 环境构建。将 `$PublishDir` 指向工作树外的专用目录。

```powershell
$env:CUDA_VISIBLE_DEVICES = '-1'
npm run build
npm run build:standalone
py -3.12 scripts/build_standalone_preview.py --output $PublishDir
Get-FileHash -Algorithm SHA256 (Join-Path $PublishDir 'Refmuse-0.2.0-windows.zip')
```

打包器读取该提交的已跟踪文件、启动时加载的模块和显式 Worker 入口。前端文件须与同一提交的构建标志和逐文件摘要匹配。打包器检查运行时闭包、浏览器依赖许可、敏感内容类别、ZIP CRC 和逐成员字节，生成 ZIP 与同名 `.sha256`。用同一份解包路径执行发布回归。

[0.2.0 发行说明](RELEASE_NOTES_v0.2.0.md) · [安装与离线配置](README.md)
