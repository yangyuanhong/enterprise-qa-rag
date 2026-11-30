# Windows x64 安装材料

此目录存放 Windows x64 的本地安装材料，安装顺序见 [Windows 联网安装手册](../../docs/Windows联网安装手册.md)。

| 文件 | 用途 |
| --- | --- |
| `mysql-8.4.9-winx64.msi` | MySQL 数据库 |
| `node-v24.22.3-x64.msi` | Node.js 和 npm |
| `OllamaSetup.exe` | Ollama v0.40.19 |
| `uv-x86_64-pc-windows-msvc.zip` | uv 0.13.10，解压后将目录加入 PATH |
| `PowerShell-7.4.14-win-x64.msi` | PowerShell 7，安装 Hermes 时使用 |
| `hermes-install-v0.23.5.ps1` | Hermes Windows 原生安装脚本 |

这些文件面向 Windows 10/11 x64。Hermes 原生脚本支持 Windows 10/11。官方 Hermes MSIX 另有 Windows 11 22H2 的最低要求。

基础安装文件可以在客户机本地打开。`ollama-models/` 中的模型可按手册导入，无需现场下载。Python、项目依赖、Hermes 安装脚本所需的依赖和微信插件仍会按手册联网下载。GitHub 直连可能出现超时或连接重置。

模型目录约 30.53 GB，包含 `qwen3:0.6b`、`qwen3:4b`、`qwen3:8b`、`qwen3-embedding:4b`、`qwen3-vl:8b-instruct`、`deepseek-r1:14b` 和 `llama3:latest`。模型数据文件已按清单校验大小及 SHA-256。
