# Windows 联网安装手册

适用于从零安装 EnterpriseQABase 的 Windows 10/11 x64 电脑。把项目和 `installers/windows-x64` 一起复制到客户机，先验收浏览器知识库，需要微信入口时再安装 Windows 原生 Hermes。ARM64 电脑需另备对应安装文件。示例路径请替换为实际项目目录。

端口约定：后端 Flask 只监听 5000。Web 的 `/api`、Hermes 的 MCP 子进程和微信桥接都使用 `http://127.0.0.1:5000` 这一个业务端口，不要为 MCP 或桥接另起 HTTP 服务。`mcp_server.py` 是 stdio 子进程，本身不监听端口，只作为 HTTP 客户端访问 5000；微信桥接同理。浏览器页面在本机验收时由 Vite 开发服务器（默认 5173）提供，它只把 `/api` 代理到 5000；5173 是临时页面入口，不是 MCP/桥接端口，验收完成后可关闭，生产业务只保留 5000。本仓库当前没有由 Flask 托管 `client/dist` 的路由；若现场要求页面本身也只对外暴露 5000，需额外部署同源静态站点或反向代理（`/` 指向 `client/dist`，`/api` 转到 5000），这不属于本手册的默认安装步骤。

## 1. 安装基础软件

优先使用下表中的本地文件。需要补下载时使用右栏的官方地址。安装文件复制到客户机后可直接打开。已随包提供的 Ollama 模型按第 2 步导入。Python、项目依赖、Hermes 依赖和微信插件仍需联网下载，GitHub 直连超时会影响其中部分步骤。[本地安装材料清单](../installers/windows-x64/README.md)

| 软件 | 本地文件与操作 | 官方下载 |
| --- | --- | --- |
| MySQL | 双击 `mysql-8.4.9-winx64.msi`，配置数据库服务，记下 root 密码，端口默认 3306 | [MySQL](https://dev.mysql.com/downloads/mysql/) |
| Ollama | 双击 `OllamaSetup.exe`，装好后从开始菜单启动 | [Ollama](https://ollama.com/download/windows) |
| Node.js | 双击 `node-v24.22.3-x64.msi`，保留 npm 和 PATH 选项 | [Node.js](https://nodejs.org/en/download) |
| uv | 解压 `uv-x86_64-pc-windows-msvc.zip`，将包含 `uv.exe` 的目录加入用户 PATH | [uv](https://github.com/astral-sh/uv/releases/tag/0.13.10) |

选择完整的 `.msi`、`.exe` 或 `.zip` 文件。Python 3.12 在第 2 步由 uv 联网安装。

安装后重新打开 PowerShell，检查命令是否可用。若 `mysql` 找不到，将 MySQL 安装目录下的 `bin` 加入 Windows PATH，再打开新窗口。

```powershell
uv --version
node --version
npm --version
mysql --version
ollama --version
Invoke-RestMethod http://127.0.0.1:11434/api/version
```

## 2. 准备项目和模型

### 2.1 导入安装包里的 Ollama 模型

1. 安装 Ollama 后，从 Windows 任务栏右下角的托盘图标退出 Ollama。用客户日常运行 Ollama 的 Windows 账号执行复制。
2. 打开项目目录里的 `installers/windows-x64/ollama-models`。完整模型目录约 30.53 GB，包含 `blobs` 和 `manifests` 两个文件夹。把这两个文件夹一起复制到客户机的 Ollama 模型目录。默认位置可在资源管理器地址栏输入 `%USERPROFILE%\.ollama\models` 打开。客户机设置了 `OLLAMA_MODELS` 时，复制到该变量指定的目录。目标目录不存在时可以先创建。
3. 复制后，目标模型目录下应直接看到 `blobs` 和 `manifests`。从开始菜单重新启动 Ollama，再执行下方检查。

也可以在 PowerShell 复制以下命令，将示例项目路径改成客户机的实际路径。复制过程会合并目录。

```powershell
$root = 'E:\work\project\study-python\EnterpriseQABase'
Set-Location $root
$modelDir = $env:OLLAMA_MODELS
if (-not $modelDir) { $modelDir = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS', 'User') }
if (-not $modelDir) { $modelDir = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS', 'Machine') }
if (-not $modelDir) { $modelDir = Join-Path $env:USERPROFILE '.ollama/models' }
$bundle = (Resolve-Path 'installers/windows-x64/ollama-models').Path
robocopy "$bundle/blobs" "$modelDir/blobs" /E /R:2 /W:2
if ($LASTEXITCODE -ge 8) { throw '模型数据复制失败' }
robocopy "$bundle/manifests" "$modelDir/manifests" /E /R:2 /W:2
if ($LASTEXITCODE -ge 8) { throw '模型清单复制失败' }
```

重新启动 Ollama 后，在 PowerShell 执行：

```powershell
ollama list
ollama run qwen3:4b '请回复：模型导入成功'
```

列表应包含 `qwen3:4b`、`qwen3:8b` 和 `qwen3-embedding:4b` 等随包模型。运行命令前先确认 `qwen3:4b` 已列出，缺失的标签可能触发下载。如果列表为空，先检查 Ollama 启动账号和模型目录，再确认两个目录直接位于目标目录下。模型向导会复用已导入的标签。[完整模型清单](../installers/windows-x64/README.md)

### 2.2 安装项目依赖并选模型

将收到的项目文件解压到本机。确认目录包含 `server`、`client` 和 `install-models.cmd`。在项目根目录执行以下命令，为首次部署创建配置文件。

```powershell
$root = 'E:\work\project\study-python\EnterpriseQABase'
Set-Location $root
if (-not (Test-Path 'server/.env')) { Copy-Item 'server/.env.example' 'server/.env' }
uv python install 3.12
Set-Location "$root/server"
uv sync --locked --python 3.12
Set-Location "$root/client"
npm ci
Set-Location $root
.\install-models.cmd
```

在向导里按回车采用客户电脑的推荐档，按提示确认下载和保存。以标准文本档为例，也可手动下载：

```powershell
ollama pull qwen3:8b
ollama pull qwen3-embedding:4b
# 确有文档识图需求且硬件允许时下载
ollama pull qwen3-vl:8b-instruct
```

若手动配置，在 `server/.env` 设置 `LLM_MODEL` 和 `EMBEDDING_MODEL`，文本方案可将 `VISION_MODEL` 留空。首次部署可将 `RERANK_MODEL` 留空，启用重排时 FastEmbed 首次使用会下载模型。检查模型是否已安装并能实际运行：

```powershell
Set-Location "$root/server"
uv run --locked python scripts/check_models.py --smoke
```

## 3. 初始化数据库和登录

下面的初始化脚本用于新数据库，会重建项目中的同名表。已有资料的数据库应先备份，再按升级步骤操作。[旧库升级说明](../README.md#2-初始化数据库)

```powershell
Set-Location $root
mysql -u root -p
```

在 MySQL 提示符内执行以下命令。相对路径以刚才打开 MySQL 时所在的项目根目录为准。

```sql
SOURCE server/sql/init.sql
EXIT
```

生成一个随机值，填到 `server/.env` 的 `JWT_SECRET`。用编辑器打开配置，设置本机数据库账号与密码。如果密码含标点或空格，按 dotenv 格式加引号。

```powershell
Set-Location "$root/server"
uv run --locked python -c "import secrets; print(secrets.token_urlsafe(48))"
notepad .env
```

```dotenv
APP_ENV=development
DEBUG=0
APP_PORT=5000
WEB_ORIGINS=http://127.0.0.1:5173
DB_HOST=127.0.0.1
DB_PORT=3306
DB_NAME=db_enterprise_qa
DB_USER=root
DB_PASSWORD='替换为安装时设置的密码'
JWT_SECRET=替换为上一步生成的随机值
```

分别打开两个 PowerShell 窗口，启动后端和前端。将示例路径替换为实际项目目录。后端只运行一个进程（waitress），不要开多个后端或 debug reloader；MCP 和微信桥接都连接到这个 5000 进程，不会另起索引执行器。

```powershell
$root = 'E:\work\project\study-python\EnterpriseQABase'
Set-Location "$root/server"
uv run --locked python app.py
```

```powershell
$root = 'E:\work\project\study-python\EnterpriseQABase'
Set-Location "$root/client"
npm run dev -- --host 127.0.0.1
```

在第三个窗口检查后端，并打开浏览器。页面在 5173，所有 `/api` 请求由 Vite 代理到 5000。[打开知识库](http://127.0.0.1:5173)

```powershell
Invoke-RestMethod http://127.0.0.1:5000/api/health
```

新库用初始管理员 `admin` 和初始密码 `123456` 登录，立即通过用户菜单修改密码。需要交付给客户时，将 `APP_ENV` 改为 `production`，保持 `DEBUG=0`，重启后端并用新密码重新登录。该启动方式适用于本机安装演练，两个服务窗口保持运行。

## 4. 验收 Web 和线上模型

1. 在管理后台新建知识库并上传一份文本资料，等状态变为「已向量化」。
2. 打开「检索原文」，核对能找到这份资料。进入「智能问答」，问一个答案就在文档中的问题，再点开引用核对出处。
3. 如需用 DeepSeek，打开「管理后台 → 模型服务」。选择 OpenAI 兼容 API，地址填 `https://api.deepseek.com`，模型填 `deepseek-v4-flash` 或 `deepseek-v4-pro`，填写官方 API Key。先测试连接，再保存并重新提问。线上问答会发送当前问题和检索到的原文，本地 Ollama 仍承担向量化。

### 4.1 启用本地图片和扫描 PDF 识别

需要识别 PNG、JPG、JPEG 或扫描版 PDF 时，在项目根目录打开 PowerShell，把 CPU 版 PaddleOCR 安装到项目虚拟环境。下面的版本已在本机验证。

```powershell
Set-Location server
uv pip install --python .\.venv\Scripts\python.exe "paddlepaddle==3.3.1" "paddleocr==3.7.0"
.\.venv\Scripts\python.exe -c "import paddleocr, paddle; print(paddleocr.__version__, paddle.__version__)"
```

这两个包不在 `pyproject.toml` 和 `uv.lock` 中，属于可选 OCR 依赖。把它们装进项目 `.venv` 后，正常启动仍使用 `uv run --locked python app.py`（`uv run` 默认不会删除未声明的包）。但 `uv sync` 默认做精确同步，会移除这些包；更新项目依赖时执行 `uv sync --locked --inexact` 保留已安装的可选 OCR 包，再重启后端。若 OCR 包被移除，重新执行上面的安装命令。

```powershell
$root = 'E:\work\project\study-python\EnterpriseQABase'
Set-Location "$root/server"
uv run --locked python app.py
```

首次识别会下载模型，模型缓存由运行后端的 Windows 账号使用。正常启动日志中应只有一处索引任务执行器，`Invoke-RestMethod http://127.0.0.1:5000/api/health` 返回 `ok`。

在「文档管理」上传一张带清晰文字的截图及一份扫描 PDF。等状态变为「已向量化」后，用图中的编号在「检索原文」验证。混合 PDF 中带文字层的页会提取原文，检测到的扫描页会走 OCR。扫图页识别失败时，任务会提示页码，可在修复环境或更换清晰文件后重试。

## 5. 安装 Windows 原生 Hermes

没有 PowerShell 7 时，先双击本地的 `PowerShell-7.4.14-win-x64.msi`，再打开新的终端。执行下方命令运行本地 Hermes 脚本，脚本会联网获取源码和依赖。[PowerShell 7 下载](https://github.com/PowerShell/PowerShell/releases/tag/v7.4.14)

```powershell
$root = 'E:\work\project\study-python\EnterpriseQABase'
$installer = Join-Path $root 'installers/windows-x64/hermes-install-v0.23.5.ps1'
& pwsh -NoProfile -ExecutionPolicy Bypass -File $installer -NonInteractive -SkipBrowser -SkipComputerUse
```

脚本采用官方稳定渠道。上面的脚本来源固定为 v0.23.5，安装器仍会解析当时的稳定版本。本机曾用这条流程安装 v0.23.5，安装会下载和解压多项依赖。重新打开终端，或直接按下列路径运行。

```powershell
$hermes = Join-Path $env:LOCALAPPDATA 'hermes/bin/hermes.exe'
& $hermes --version
& $hermes setup
```

在 Hermes 的模型设置中按界面提示选择已支持的模型服务。若使用本机 Ollama，采用它的 OpenAI 兼容地址 `http://127.0.0.1:11434/v1`，模型名填向导安装的实际标签。先在 Hermes 终端里验证普通对话。Windows 11 22H2 及以上也可通过官方指南选用签名的 MSIX 或 Store 版本。[Hermes Windows 指南](https://github.com/NousResearch/hermes-agent/blob/v0.23.5/website/docs/user-guide/windows-native.md)

### 可选：将 Hermes 装到项目所在的磁盘

在项目根目录运行以下命令。安装器会把 Hermes 的配置、运行时和程序放在项目的 `runtime/hermes` 目录。这两个运行目录已设置为不进入 Git。

```powershell
$installer = (Resolve-Path 'installers/windows-x64/hermes-install-v0.23.5.ps1').Path
$hermesDir = Join-Path (Get-Location).Path 'runtime/hermes'
$tempDir = (New-Item -ItemType Directory -Force 'runtime/hermes-temp').FullName
$env:TEMP = $tempDir
$env:TMP = $tempDir
& pwsh -NoProfile -ExecutionPolicy Bypass -File $installer -HermesHome $hermesDir -InstallDir (Join-Path $hermesDir 'hermes-agent') -NonInteractive -SkipBrowser -SkipComputerUse
$hermes = Join-Path $hermesDir 'bin/hermes.exe'
& $hermes config path
```

后续命令使用这个 `$hermes` 路径。已有 C 盘配置的电脑先保留旧安装，迁移时先停旧微信网关，再迁移配置、凭据和微信登录状态。新网关完成 MCP 和微信收发验证后再清理旧安装。

### 设置简体中文

在 Windows PowerShell 中使用实际安装位置的 `hermes.exe`。默认安装路径如下。如果装在项目的 `runtime/hermes` 目录，使用上一节设置好的 `$hermes`。

```powershell
$hermes = "$env:LOCALAPPDATA\hermes\bin\hermes.exe"
& $hermes config set display.language zh
& $hermes config get display.language
```

第二条命令输出 `zh` 即表示保存成功。微信网关已运行时，执行 `& $hermes gateway restart` 加载设置。如果通过 `gateway run` 在前台运行，在原窗口按 Ctrl+C 后重新运行 `& $hermes gateway run`。

这项设置适用于 Hermes 自带的界面和已翻译的网关错误提示。模型回复的语言可在 Hermes 配置目录的 `SOUL.md` 中指定，例如添加「请始终用简体中文回复用户，遇到工具错误时用中文说明原因和处理方式」。第三方 API 返回的原始错误详情可能仍是英文。

## 6. 接上项目的 MCP

先在管理后台准备专用账号和授权知识库，记下**实际知识库 ID**。它不是用户名或数组下标；本机联调使用 9，示例里的 1 不能照抄。凭据的 `kb_ids`、MCP 调用和微信桥接的 KB ID 必须使用同一个值。以下片段在项目根目录执行。第一次生成令牌后保持此窗口打开，后续注册 MCP 要用其中的 `$token`。若文件已存在，应保留其他客户端并按联调说明增加条目。注册 MCP 和安装桥接时，`KB_API_BASE_URL`/`-ApiBaseUrl` 都填 `http://127.0.0.1:5000`，不要填 5173。[集成授权说明](T12-Hermes联调配置与复跑说明.md#2-服务端配置)

```powershell
$root = 'E:\work\project\study-python\EnterpriseQABase'
Set-Location $root
$python = (Resolve-Path 'server/.venv/Scripts/python.exe').Path
$token = & $python -c "import secrets; print(secrets.token_urlsafe(32))"
```

在 PowerShell 中，用下方命令计算哈希并创建凭据。按提示输入专用账号和上一步记录的实际知识库 ID。只保留实际需要的权限，不需要问答就去掉 `ask`；不使用微信持久偏好就去掉 `memory`（该权限只允许名字/回复语言/回复格式的 CRUD，不授予知识库能力）。`kb_ids` 至少一个且不能为 0。服务端只保存 token 的 SHA-256。

```powershell
$sha = $token | & $python -c "import hashlib,sys; print(hashlib.sha256(sys.stdin.read().strip().encode()).hexdigest())"
$userName = Read-Host '集成账号用户名'
$kbId = [int](Read-Host '允许访问的实际知识库 ID')
if (Test-Path 'server/integration_credentials.json') { throw '已有凭据文件，请保留并按联调说明添加客户端' }
$credentials = @{clients=@(@{name='hermes-local'; token_sha256=$sha; username=$userName; kb_ids=@($kbId); permissions=@('kb:read','document:read','document:write','search','ask','memory')})} | ConvertTo-Json -Depth 6
[IO.File]::WriteAllText((Join-Path $root 'server/integration_credentials.json'), $credentials, [Text.UTF8Encoding]::new($false))
New-Item -ItemType Directory -Path 'server/integration_inbox' -Force
```

编辑 `server/.env` 中对应字段。集成接口默认关闭，至少要有下面三项，然后重启刚才的后端窗口。集成开启后配置不合法会拒绝启动，先看 `server/logs` 中的错误再改。

```dotenv
INTEGRATION_ENABLED=1
INTEGRATION_CREDENTIALS_FILE=integration_credentials.json
INTEGRATION_INBOX_DIR=integration_inbox
```

```powershell
Invoke-RestMethod http://127.0.0.1:5000/api/health
```

回到保存 `$token` 的窗口，执行以下命令注册 MCP，然后重载网关再测试。令牌会写入 Hermes 的本地配置，请保护该配置文件。Hermes 装在项目的 `runtime/hermes` 时，把 `$hermes` 换成第 5 节使用的实际路径。

```powershell
$hermes = Join-Path $env:LOCALAPPDATA 'hermes/bin/hermes.exe'
$mcpScript = (Resolve-Path 'server/integrations/mcp_server.py').Path
& $hermes mcp add enterprise-kb --command $python --env 'KB_API_BASE_URL=http://127.0.0.1:5000' "KB_INTEGRATION_TOKEN=$token" --args $mcpScript
& $hermes gateway restart
& $hermes gateway status
& $hermes mcp test enterprise-kb
```

在 Hermes 中让它调用知识库工具查询刚上传的资料，查询/问答时传同一个实际 `kb_id`；多库授权必须显式传。使用 `knowledge_ask` 时，由知识库后台选定的模型回答。使用 `knowledge_search` 时，Hermes 可用自己的模型根据检索原文组织回复。

## 7. 连接微信并验收

### 语音转写：内部输入，不单独回显

微信语音先在 Hermes 内转写成文字，转写结果作为这一轮用户消息的内容进入同一条 agent 推理链，沿用普通文本的模型和知识库路由；不会新增语音专用分支，也不会把转写结果再作为独立消息发回。模型仍可调用知识库工具查资料。

需要用 DeepSeek 云端识别时，在运行 Hermes 的 Windows 账号下设置 `DEEPSEEK_API_KEY` 用户环境变量。将 `stt.provider` 设为自定义命令型 provider，并用该机器的 Python 和项目路径执行 `server/scripts/hermes_deepseek_transcribe.py {input_path} {output_path}`。微信 SILK 仍需先在本机解码成 WAV。脚本将 WAV 上传到 DeepSeek ASR，接口按音频时长计费。保存配置后重启网关。[DeepSeek ASR 文档](https://api-docs.deepseek.com/zh-cn/guides/asr/)

本机也可用独立 Python 3.11 环境运行微信语音解码和转写。安装 `pilk==0.2.4`、`faster-whisper==1.2.1` 和 `av==17.1.0` 后，将 Hermes 的 `stt.provider` 指向命令型 provider，命令依次传入 `{input_path}`、`{output_path}`、`{language}` 和 `{model}` 给 `server/scripts/hermes_voice_transcribe.py`。本机选用中文和 CPU int8 的 faster-whisper `base` 模型，首次使用会下载模型。SILK 解码还依赖本机 Hermes 的 `tools/transcription_audio.py` 兼容改动，客户机需要一起部署，Hermes 升级后要重新验收。

转写回显要区分 Hermes 版本：

- **stock Hermes v0.23.5**：只支持全局 `stt.echo_transcripts: false`。这是可移植设置，不需要改代码；可执行 `& $hermes config set stt.echo_transcripts false` 后重载网关。关闭后所有平台的 `🎙️ "…"` 转写回显都不再发送，转写仍作为用户消息输入。stock 不支持只关闭微信回显。
- **本地补丁版**：额外支持按平台覆盖 `platforms.weixin.stt_echo_transcripts: false`，只关闭微信回显，其他平台保持原行为。该键不是 stock 配置；它依赖对 `gateway/run_voice.py`（新增 `_stt_echo_enabled_for_source`，读取全局开关和 `PlatformConfig.extra` 覆盖）和 `gateway/run_inbound.py`（`_echo_stt_transcripts` 发送前再次检查）的补丁，以及 `tests/gateway/test_stt_weixin_echo_policy.py`。补丁不新增配置节。补丁不在本项目仓库内，而在 Hermes 安装目录；换机或交付时不能只复制 `config.yaml`，必须一并部署或重做补丁。无法修改 Hermes 安装目录的客户机（例如受保护的 MSIX/Store 安装）只能用 stock 全局设置。Hermes 升级或重装会覆盖补丁，必须重新应用并复跑测试，否则该键被忽略、回显恢复默认开启。
- 验证以一条真实微信语音没有独立 `🎙️ "…"` 回显为准；补丁版还可用 `& $hermes config get platforms.weixin.stt_echo_transcripts` 确认键值。修改后必须重载网关。不要只写按平台键就认为 stock Hermes 会生效。

### 中文 Edge TTS

中文回复使用 Edge TTS 时，Hermes 配置应为：

```yaml
tts:
  provider: "edge"
  edge:
    voice: "zh-CN-XiaoxiaoNeural"
```

stock Hermes 支持这两个键。Edge 默认音色 `en-US-AriaNeural` 对中文会返回 `NoAudioReceived`，必须改成中文音色。用 `& $hermes config get tts.provider` 和 `& $hermes config get tts.edge.voice` 核对，重载网关后让微信发一条明确要求语音的回复，确认收到中文语音且没有 TTS 英文错误。若回复夹带 `text_to_speech` 内部错误，确认附件桥接插件已安装并重载网关，它的语音保护 hook 会拦截未获用户明确要求的 TTS。

### 可选：本地 Ollama keep_alive

本机 Hermes 可给本地 Ollama 加 2 分钟保活，减少微信偶发轮次之间的冷启动。它使用 Ollama 原生 `keep_alive`，经 Hermes 已有的 `extra_body` 透传，不是项目 `server/.env` 开关：

```yaml
providers:
  ollama-local:
    base_url: "http://127.0.0.1:11434/v1"
    model: "qwen3-vl:8b-instruct"
    extra_body:
      keep_alive: "2m"
```

只有主模型实际路由到这个命名 provider 时才会发送；若使用裸 `model.provider: custom`，要确认当前 custom 路由确实应用了该条目，不要只添加一个未被选中的 provider。可用 `& $hermes config get providers.ollama-local.extra_body.keep_alive` 核对为 `2m`，再在两次请求后用 `ollama ps` 看模型是否仍在保活窗口内。不需要时删除该块即可。

### 微信图片的最终回复

图片和扫描 PDF 使用第 4.1 节的本地 OCR 环境。微信端单独发送**文档**时，网关直接返回中文入库回执；单独发送**图片**（无文字说明）时，只显示原生 typing，不再单独发“正在识别”进度气泡。识别完成后，最终 OCR 原文默认合并为**一条消息**发出；只有超过 `KB_BRIDGE_OCR_MESSAGE_LIMIT`（默认 2000 字符）时才按原顺序拆成多条，短结果不会被拆成多个气泡。贴纸/纯图片、损坏图片、OCR 环境故障分别返回固定中文提示；相同图片重复发送按内容哈希复用已有文档，文档编号相同且不重复识别。带文字问题的附件仍由 Hermes 调用知识库工具回答。

从 T20 之前的版本升级时，可在执行 T20 数据库迁移并安装 PaddleOCR 后，从 `server` 目录运行 `uv run --no-sync python scripts/backfill_image_ocr.py`。脚本使用当前后端配置的数据库和上传目录，为仍有原图的已入库图片补录 OCR 原文，沿用已有文档编号。

已有客户数据库升级时，先执行 [T19 数据库迁移](../server/sql/migrations/20261206_t19_content_dedup_up.sql) 添加文件哈希字段，再执行 [T20 数据库迁移](../server/sql/migrations/20261207_t20_ocr_text_up.sql) 添加 OCR 原文字段（仅图片 OCR 回读需要，未执行时旧图片回 `unavailable`，不影响其它导入与回执）。

### 安装微信插件和附件桥接

先安装并启用微信插件，运行配置向导。另开一个 PowerShell 窗口运行前台网关并保持；如果已经把网关装成后台服务，用 `gateway start` 而不是 `gateway run`。

```powershell
$hermes = Join-Path $env:LOCALAPPDATA 'hermes/bin/hermes.exe'
& $hermes plugins install weixin --yes-deps --enable
& $hermes gateway setup
# 另开窗口运行，按提示扫码：
& $hermes gateway run
```

在配置向导中选择 Weixin，用手机微信扫码授权。已有 WSL 网关使用同一账号时，联调期间只运行一个对应网关。若使用前台 `gateway run`，安装桥接或改配置前先按 Ctrl+C 停止，改完再运行，避免两个网关同时连同一账号。

扫码成功后，在项目根目录安装附件桥接。使用第 6 节记录的实际知识库 ID；`-KnowledgeBaseId` 必须与凭据 `kb_ids` 和 MCP 查询一致，不能照抄示例里的 1。脚本会复用该 Hermes 实例已有的集成令牌，首次设置会提示输入客户自己的令牌，并在结束时执行一次 `gateway restart`。

```powershell
$root = 'E:\work\project\study-python\EnterpriseQABase'
$kbId = [int](Read-Host '桥接目标知识库 ID（与凭据一致）')
$hermesDir = (Resolve-Path .\runtime\hermes).Path
& .\server\integrations\weixin_bridge\install.ps1 -HermesHome $hermesDir `
  -KnowledgeBaseId $kbId -ApiBaseUrl http://127.0.0.1:5000 -McpNamespace enterprise-kb
```

桥接有两个 KB ID 来源：`config.yaml` 的 `plugins.entries.enterprise-kb-weixin-bridge.settings.kb_id`（优先）和 Hermes `.env` 的 `KB_BRIDGE_KB_ID`。两处必须相同；如果 `config.yaml` 已有旧值，安装脚本写入的 `.env` 不会覆盖它，需手工改成同一个实际 ID 后重载网关。`KB_BRIDGE_ENABLED=1` 和集成 token 也必须在网关进程可见的 Hermes `.env` 中。

附件的实际落盘位置和消息 ID 需要用该客户的 Hermes 网关验证，并依次检查 `document_import` 返回排队任务、`document_status` 显示完成，以及微信能问到新资料。[附件测试步骤](T12-Hermes联调配置与复跑说明.md#4-附件传输流程)

### 微信持久偏好（T22）

微信只支持显式的名字、回复语言、回复格式三类偏好，保存在项目 MySQL，不保存聊天原文、附件或旧
profile 历史。命令由桥接插件本机处理，不进入模型；在线 profile 只注入本轮允许的偏好数据，并
**保留现有 `deepseek-flash` 模型配置**（不因 T22 重置 profile 或历史）。

已有数据库先执行 [T22 迁移](../server/sql/migrations/20261209_t22_wechat_preference_up.sql)，
并确认集成凭据的 `permissions` 含 `memory`（全新 `init.sql` 已自带表）。随后只复制插件文件到默认
profile 和现有 `wechat-online` profile：

```powershell
$plugin = (Resolve-Path 'server/integrations/weixin_bridge').Path
foreach ($target in @(
    'runtime/hermes/plugins/enterprise-kb-weixin-bridge',
    'runtime/hermes/profiles/wechat-online/plugins/enterprise-kb-weixin-bridge')) {
    New-Item -ItemType Directory -Force $target | Out-Null
    foreach ($file in '__init__.py','bridge.py','followup.py','memory.py','online_guard.py',
                      'reply_guard.py','ocr_response.py','tts_guard.py','plugin.yaml') {
        Copy-Item (Join-Path $plugin $file) $target -Force
    }
}
```

不要为了本功能执行 `online_profile.py install --force-config`。重启/重载网关后在微信私聊发送
`记住我叫张三`、`查看我的偏好`、`忘记我的名字` 验收。完整步骤、回滚和安全边界见
[T22 安装与验收](T22-微信持久偏好-安装与验收.md)。

### 重载网关

修改 Hermes 的 `config.yaml` 或 `.env`（STT、TTS、平台回显、桥接 KB ID、MCP）后都要重载：

```powershell
& $hermes gateway restart
& $hermes gateway status
```

后台服务用 `restart`；前台 `gateway run` 用 Ctrl+C 停止后重新运行。`install.ps1` 结束时已自动重启一次，但之后手工改配置仍需再次重载。桥接安装脚本在前台网关下可能报 `restart` 失败；此时插件和配置通常已写入，确认没有第二个网关后手动运行 `gateway run`（或 `gateway start`），再用 `gateway status` 确认。重载后 MCP 工具和插件 hook 才按新配置生效。

### 验收步骤

1. `Invoke-RestMethod http://127.0.0.1:5000/api/health` 返回 `ok`；`& $hermes gateway status` 显示运行中；`& $hermes mcp test enterprise-kb` 能列出工具。
2. 在微信问一个答案在已上传资料中的问题，确认回复带出处；查询使用实际 `kb_id`。
3. 单独发一张清晰图片：等待期间只有 typing，没有“正在识别”气泡；最终 OCR 原文为一条消息（超长才多条），内容可在「检索原文」核对。同一张图再发一次，确认文档编号相同且不重复识别。
4. 单独发一个文档：收到中文入库回执；`document_status` 到 `indexed` 后再问新资料。
5. 发一条语音：转写文字作为用户消息参与回答，不出现独立的 `🎙️ "…"` 回显；明确要求语音回复时收到中文 Edge TTS 语音，且没有 TTS 英文错误。
6. 启用本地 Ollama 保活时，两次请求后用 `ollama ps` 确认模型仍在 2 分钟窗口内。
7. 启用 T22 后，私聊发送 `记住我叫张三`、`记住用英文回复`、`查看我的偏好`、`忘记我的名字`，确认都由桥接本机回复；换一个发送者或群读不到该偏好。

| 问题 | 处理 |
| --- | --- |
| `t_index_task` 不存在 | 检查是否连到了升级前的旧库，按 README 的旧库升级步骤操作。 |
| 模型找不到或 Ollama 无响应 | 先运行 `ollama list`，再运行模型检查脚本。 |
| MCP 返回 503 | 核对是否启用了集成接口，并检查是否已重启后端。 |
| MCP 返回 401 或 403 | 核对令牌、绑定账号、知识库 ID 和操作权限。 |
| OCR 更新依赖后失效 | `uv sync` 的精确同步移除了可选包；用 `uv sync --locked --inexact` 保留或重新安装 OCR 包，再重启后端。 |
| 语音消息仍出现独立 `🎙️ "…"` 回显 | stock Hermes 只支持全局 `stt.echo_transcripts: false`；按平台键需要本地补丁，升级后要重新应用并重载网关。 |
| 中文 TTS 无音频或 `NoAudioReceived` | 确认 `tts.provider=edge` 且 `tts.edge.voice=zh-CN-XiaoxiaoNeural`，再重载网关。 |
| 微信图片回复被拆成多条 | 短结果应合并为一条；检查是否超过 `KB_BRIDGE_OCR_MESSAGE_LIMIT`（默认 2000），以及是否只运行了一个网关。 |
| 微信偏好命令提示“没有记忆权限” | 集成凭据的 `permissions` 没有 `memory`；追加后重启后端，或按 [T22](T22-微信持久偏好-安装与验收.md) 重新生成凭据。 |
| 微信偏好命令提示“存储不可用” | 确认已执行 T22 up 迁移且后端连的是同一数据库；未迁移时不要删表或手工造表。 |
| 微信说“不能保存偏好/需要 write 工具” | 说明命令被送到了模型。确认 `memory.py` 已同步到 default 和 `wechat-online` 两个插件目录并重载网关；`记住/以后叫我/我叫什么/忘记` 应在本地直接回复。 |
| 语音说“记住/我叫什么”仍被模型回答 | 语音转写后由 `pre_llm_call` 拦截；确认 `bridge.py` 和 `memory.py` 都是最新版本并重载网关。空状态应回“还没有告诉过我”，已存状态才回名字。 |
| 在线 profile 模型被意外改动 | T22 部署只复制插件文件，不运行 `online_profile.py install --force-config`；核对 `profiles/wechat-online/config.yaml` 的 `model.default` 仍为 `deepseek-flash`（或客户原有显式值）。 |
| 微信插件克隆超时或连接重置 | 先确认客户机能访问 GitHub，再重试微信插件安装。本机原生 Hermes CLI 已装成，但插件曾因网络失败。此时可先完成 Web 与 MCP 验收。 |

交付时分别记录软件安装、模型下载、Web 验收和微信联调耗时，后续以同配置客户机的实际结果估算工时。
