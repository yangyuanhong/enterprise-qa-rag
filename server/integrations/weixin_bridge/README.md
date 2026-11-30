# Weixin 附件桥接（Hermes 插件）

把 Hermes 网关收到的**微信图片/文档附件**自动导入 EnterpriseQABase。这是 `server/integrations/` 下
`mcp_server.py`（MCP stdio 适配层）的**网关侧**补充：`mcp_server.py` 把工具暴露给模型，本插件则在网关
入口把微信附件落库，两者共享同一套 Flask 集成接口和集成 token。

- 只接受**可信网关附件事件**：`source.platform == "weixin"`、`message_type` 为 photo/document、
  且附件是 Weixin 适配器已经落盘的本地缓存文件。模型输出、工具结果和 CLI/TUI 会话永远不会触发本 hook。
- 只处理图片（png/jpg/jpeg）和 EnterpriseQABase 支持的文档（pdf/docx/txt/md/csv）；视频、语音及
  xlsx/zip 等不支持的扩展会被跳过（并写入 stderr 日志）。
- 附件按配置走**受控上传接口**（默认，`/api/integration/uploads` → `upload_id`）或**同机收件目录**
  （`KB_BRIDGE_MODE=inbox`）。
- 导入使用稳定幂等键 `source + source_message_id = "<KB_BRIDGE_SOURCE>:<微信消息ID>:<附件序号>"`：
  重复投递命中同一行不重复入库，同一消息里的多个附件因序号不同而互不覆盖。
- **仅图片（无文字）**消息：网关先显示“正在识别”进度并等待本地 PaddleOCR 完成，然后把识别出的
  **原文按顺序拆成有界消息**发回用户（Weixin 不能编辑已发消息，PaddleOCR 返回整批结果，所以先等待、
  再一次性拆分发送）。没有文字的贴纸/纯图片、图片损坏/格式不支持、OCR 引擎故障分别返回固定中文文案，
  且不通过检索拼凑原文。相同图片重复发送复用已有文档，不重复 OCR。
- 单独发送**文档**（pdf/docx/txt/md/csv）时，网关返回固定中文回执。附件带文字问题时，Hermes 可以用
  MCP 查询进度和内容。

本插件**不**收发真实微信消息、**不**重启网关、**不**读取或打印集成 token；验证用合成事件 + mock 后端完成。

### 微信语音回复保护

同一插件还注册了四个窄范围 hook（仅 `weixin` 会话生效），用于修复 2026-11-29 20:47 的
`text_to_speech` 故障外泄：

- `pre_llm_call`：记录本轮用户原话，并向用户消息注入一条中文规则（长生命周期会话的系统提示
  不会自动感知后来新增的 SOUL.md 规则）。只有用户明确要求“语音/朗读/发语音”时才允许 TTS。
- `pre_tool_call`：用户没有明确要求语音时阻断模型主动发起的 `text_to_speech`，把中文指令作为
  工具结果返回，让模型直接用文字回答。
- `transform_tool_result`：把原始 TTS 英文错误替换成中文、用户安全的指令。
- `transform_llm_output`：最后一道防线。若回复仍夹带 `text_to_speech`/`output_path`/
  `speed`/`instructions` 等内部排障内容，保留其中有用的中文，否则改用固定中文兜底文案；
  绝不把内部工具错误当成助手内容发给用户。

真正的 TTS 根因是 Edge TTS 默认英文音色 `en-US-AriaNeural` 对中文文本返回
`NoAudioReceived`。Hermes `config.yaml` 已改为 `tts.edge.voice: zh-CN-XiaoxiaoNeural`。
代码 hook 需要网关重新加载插件后生效；本仓库不会主动重启网关。

### 微信语音输入与 ASR 回显

语音消息的 ASR 转写只作为**内部输入**进入同一轮 agent 推理；识别出的文字仍以普通用户文本的
形式参与现有路由（本地模型直接回答、需要知识库时继续走已有 `mcp__enterprise_kb__*` 工具），
没有新增语音专用路由或硬编码分支。

Hermes 的 `_echo_stt_transcripts` 默认会把转写内容作为独立的 `🎙️ "…"` 消息回显到微信。这里用
Hermes 现有的按平台覆盖配置关闭该回显：

```yaml
platforms:
  weixin:
    stt_echo_transcripts: false
```

实现位置：

- `gateway/run_voice.py::_stt_echo_enabled_for_source`：先看全局 `stt.echo_transcripts`，再看
  `platforms.<platform>.stt_echo_transcripts` 覆盖（该键经现有 `PlatformConfig.extra` 提升）。
- `gateway/run_inbound.py::_echo_stt_transcripts`：发送前再次检查，确保关闭后不会误发。

ASR 转写失败仍保留原有的中性失败标记（`voice message could not be transcribed…`），由模型用中文
提示用户重发或改发文字；不会新增硬编码失败回执。该改动不触碰上一节的 TTS guard。

**激活方式**：`GatewayConfig` 在网关启动时加载，修改 `platforms.weixin.stt_echo_transcripts` 后
需要重启/重载网关；本仓库不会主动重启。插件 hook 同样在网关重载后生效。

## 安装

Windows 部署使用本目录的 `install.ps1`。传入客户机上的 Hermes 目录、目标知识库 ID、后端地址和 MCP 服务名。安装命令见[Windows 联网安装手册](../../../docs/Windows联网安装手册.md#7-连接微信并验收)。

插件是项目自有的 Hermes 独立插件（`kind: standalone`）。把它放到 Hermes 会扫描的插件目录，例如：

```powershell
# 复制（或符号链接）到用户插件目录
New-Item -ItemType Directory -Force $env:USERPROFILE\.hermes\plugins | Out-Null
Copy-Item -Recurse -Force E:\work\project\study-python\EnterpriseQABase\server\integrations\weixin_bridge `
  $env:USERPROFILE\.hermes\plugins\enterprise-kb-weixin-bridge
```

也可放在项目目录 `./.hermes/plugins/`（配合 Hermes 的项目插件开关）或发布为 pip entry point。
安装后重启 Hermes 网关以加载插件（本仓库联调时**不会**主动重启你的真实网关）。

## 配置（opt-in，默认关闭）

插件只有在以下三项同时满足时才会动作，否则静默 no-op（fail closed）：

1. `KB_BRIDGE_ENABLED`（默认 `0`，置 `1`/`true` 才启用）；
2. `KB_BRIDGE_KB_ID`（目标知识库 ID，正整数）；
3. `KB_INTEGRATION_TOKEN`（与 `server/integration_credentials.json` 中某个客户端 SHA-256 对应的明文
   token；**只放 Hermes 的 `.env`，绝不写进代码/日志/模型**）。

在 Hermes 的 `~/.hermes/.env`（或网关进程环境）里：

```dotenv
# 只放密钥的 .env
KB_INTEGRATION_TOKEN=<集成 token 明文，不要提交>
# 以下为非敏感设置，也可放在 config.yaml 的 plugins.entries.<id>.settings 下
KB_BRIDGE_ENABLED=1
KB_BRIDGE_KB_ID=1
KB_API_BASE_URL=http://127.0.0.1:5000
KB_BRIDGE_MODE=upload
# 仅 inbox 模式需要（绝对路径，Flask 进程可读；不要指向用户主目录/系统目录）
# KB_BRIDGE_INBOX_DIR=E:\work\project\study-python\EnterpriseQABase\server\integration_inbox
KB_BRIDGE_SOURCE=hermes-weixin
KB_BRIDGE_NOTIFY=1
KB_BRIDGE_TIMEOUT_SECONDS=30
KB_BRIDGE_MAX_ATTACHMENTS=20
# 仅图片 OCR 回读的超时/轮询/单条消息上限（可选，均有默认值）
KB_BRIDGE_OCR_TIMEOUT_SECONDS=180
KB_BRIDGE_OCR_POLL_SECONDS=1
KB_BRIDGE_OCR_MESSAGE_LIMIT=2000
```

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `KB_BRIDGE_ENABLED` | `0` | 总开关，置 `1`/`true`/`on` 启用 |
| `KB_BRIDGE_KB_ID` | 空 | 目标知识库 ID，必填且为正整数 |
| `KB_INTEGRATION_TOKEN` | 空 | 集成 token（Bearer），只从 `.env` 读取，绝不写日志 |
| `KB_API_BASE_URL` | `http://127.0.0.1:5000` | Flask 集成服务地址 |
| `KB_BRIDGE_MODE` | `upload` | 附件暂存方式：`upload`（受控上传）或 `inbox`（同机收件目录） |
| `KB_BRIDGE_INBOX_DIR` | 空 | inbox 模式的绝对收件目录（Flask 进程可读） |
| `KB_BRIDGE_SOURCE` | `hermes-weixin` | 幂等键的 `source` 段 |
| `KB_BRIDGE_NOTIFY` | `1` | 是否把导入状态追加到消息文本 |
| `KB_BRIDGE_TIMEOUT_SECONDS` | `30` | 单次 HTTP 请求超时（秒） |
| `KB_BRIDGE_MAX_ATTACHMENTS` | `20` | 单条消息最多导入的附件数 |
| `KB_BRIDGE_OCR_TIMEOUT_SECONDS` | `180` | 等待图片 OCR 完成的超时（秒），超时按“识别失败”回复 |
| `KB_BRIDGE_OCR_POLL_SECONDS` | `1` | 等待图片 OCR 时的轮询间隔（秒） |
| `KB_BRIDGE_OCR_MESSAGE_LIMIT` | `2000` | 每条 OCR 回复消息的最大字符数（与 Weixin 上限一致） |

非敏感设置也可写进 `config.yaml` 的 `plugins.entries.enterprise-kb-weixin-bridge.settings`（优先级高于环境变量），
但 token 只放 `.env`。

## 端到端流程

```text
微信用户 → Weixin 适配器（下载/解密媒体到本地缓存，DM/群策略已放行）
  → gateway pre_gateway_dispatch hook（本插件，仅 weixin 图片/文档）
       → 受控上传 / 收件目录 → document_import（稳定幂等键）
       → 仅图片（无文字）→ 显示 typing + “正在识别”进度 → 轮询回读 OCR 原文 → 拆成有界消息发回
       → 文档 / 带文字消息 → 追加一行状态 → 模型正常回复 → document_status 查进度
```

## 图片 OCR 原文回读

仅图片（`message_type=photo` 且无文字说明）消息走 OCR 回读，不启动模型回合：

1. 插件先按既有流程把图片导入知识库（受控上传 + `document_import`），拿到 `doc_id`；
2. 网关显示原生 typing，并发送一条中文进度“正在识别图片文字，请稍候…”；
3. 插件轮询 `GET /api/integration/documents/<doc_id>/ocr`（Bearer token 授权、知识库范围校验、
   原文按 `OCR_TEXT_MAX_CHARS` 有界截断），直到后端返回终态；
4. 清理时 `stop_typing`，然后按顺序把 OCR 原文拆成不超过 `KB_BRIDGE_OCR_MESSAGE_LIMIT` 的有界消息发回。

后端 `ocr_status` 与固定中文文案的对应关系：

| `ocr_status` | 回复 |
| --- | --- |
| `available` | 识别出的原文（按顺序拆成有界消息） |
| `empty` | 图片中没有识别到文字（可能是贴纸或纯图片） |
| `invalid_image` | 图片无法识别：文件损坏或格式不支持 |
| `infrastructure` | 图片识别服务暂时不可用（OCR 引擎缺失/初始化/识别失败） |
| `failed` | 图片识别失败（超时或其它原因） |
| `unavailable` | 已复用较早入库的图片，可检索内容或补录 OCR 原文 |

原文来自图片文档索引时落库的 `t_document.ocr_text`（**绝不通过检索拼凑**）。相同图片重复发送时，
服务端按内容 SHA-256 复用已有文档，插件回读同一 `doc_id` 的已存原文，不触发第二次 OCR。此回读依赖
服务端 T20 迁移（`server/sql/migrations/20261207_t20_ocr_text_up.sql`），未迁移时旧图片返回
`unavailable`，不影响其它导入与回执。

## 幂等与多附件

- 有稳定消息 ID：`source_message_id = "<微信消息ID>:<附件序号>"`，服务端组合为
  `<KB_BRIDGE_SOURCE>:<微信消息ID>:<附件序号>`；重复投递返回 `deduplicated=true` 与同一个
  `doc_id/task_id`。同一消息的多个附件序号不同，因此各自独立、互不合并。
- 无稳定消息 ID：仍会导入，但返回服务端的 `no_stable_idempotency_key` 警告（不假装已去重）。
- 同一消息内因引用（ref_msg）重复出现的相同内容只桥接一次（按内容 SHA-256 去重）。
- 服务端 `(client_name, idempotency_key)` 唯一约束是权威去重；插件另持 300s TTL 内存集合，
  避免同一网关进程内重复上传字节。

## 验证（不碰真实网关/微信）

```powershell
cd server
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_bridge -v
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_bridge_ocr -v
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_tts_guard -v
# 或
.\.venv\Scripts\python.exe -m unittest discover -s integrations\weixin_bridge\tests -v

# Hermes 侧语音回显策略（需要能 import gateway 的 Hermes 解释器；不连接网关）
cd ..\runtime\hermes\hermes-agent
python tests\gateway\test_stt_weixin_echo_policy.py
```

测试全部使用合成 `MessageEvent`（weixin 平台、本地临时图片/文档文件）和 mock 的 HTTP 后端
（拦截 `urllib.request`，返回受控 `upload_id` 与 `document_import` 结果），不连接 MySQL/Chroma/Ollama，
不读取真实凭据，不发送任何真实消息。

## 故障排查

| 现象 | 排查 |
| --- | --- |
| 附件没有导入 | `KB_BRIDGE_ENABLED` 是否为 1；`KB_BRIDGE_KB_ID` 是否为正整数；token 是否在网关进程可见的 `.env` 中 |
| 返回 `integration_disabled`/`integration_misconfigured` | 服务端 `.env` 的 `INTEGRATION_ENABLED=1` 与凭据文件是否就绪（见 `docs/T12-Hermes联调配置与复跑说明.md` §2） |
| `unsupported_type` | 附件扩展不在 `txt/md/pdf/docx/csv/png/jpg/jpeg`；视频/语音/压缩包不桥接 |
| `inbox_not_configured` | inbox 模式要求 `KB_BRIDGE_INBOX_DIR` 为绝对路径且已创建、Flask 进程可读 |
| `service_unreachable` | Flask 是否运行、`KB_API_BASE_URL` 是否正确、是否只跑了一个业务进程 |
| 仅图片不返回 OCR 原文 | 服务端是否执行了 T20 迁移（`20261207_t20_ocr_text_up.sql`）；旧图片回 `unavailable`；确认图片文档成功索引（`document_status`=indexed）且后端已安装 PaddleOCR |
| 重复投递不重复入库 | 确认消息带稳定 `message_id`；服务端幂等键为 `<source>:<消息ID>:<序号>` |

边界与安全模型详见 [`server/integrations/README.md`](../README.md) 与
[`docs/T12-Hermes联调配置与复跑说明.md`](../../../docs/T12-Hermes联调配置与复跑说明.md)。
