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
  绝不把内部工具错误当成助手内容发给用户。它还会识别“好的，我为您合成语音，请稍等片刻”
  这类**整条只有进度承诺、没有回答**的最终回复（2026-12-01 22:53 的 final 回复）：有音频时
  改成附件确认并保留 `MEDIA:`，没有音频时改用中文兜底；正文里同时有诗/答案等实质内容时不会
  整条替换，避免误删有用回答。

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

### 微信在线模型隔离（DeepSeek）

网关当前**未启动**；以下改动在下次启动/重载后生效。实现采用 Hermes 原生独立 profile，而不是把默认
profile 的历史、记忆或 MCP 临时过滤：

- 新 profile `wechat-online` 拥有独立的 `sessions/`、`memories/`、`skills/`、`workspace/` 和
  `state.db`；`memories/`、`sessions/` 为空，不复制默认 profile 的 `SOUL.md`。Hermes 可能给新
  profile 补一个**通用内置** SOUL（不含任何默认 profile 的历史/记忆）；`verify` 会区分“内置通用”
  与“带有本地内容”。
- 该 profile 的 `mcp_servers` 为空，`platform_toolsets.weixin` 只有 `tts`；在线回合可用普通聊天和
  用户明确要求的 `text_to_speech`。`stt`/`tts`/`tools` 的非密钥段从默认 profile 原样复制，
  `tools.tool_search.enabled` 保持 `off`，因此 `text_to_speech` 直接出现在工具列表里，不需要经
  `tool_call` 代理；即使将来打开代理，插件也会检查包装后的目标，非 TTS 目标一律拒绝。
- 默认 profile 的 `gateway.profile_routes` 把 `platform: weixin` 路由到 `wechat-online`。共享
  bot/adapter 仍由默认 profile 持有；在线 profile 只复制 WeChat 授权相关环境变量（原值不变），
  不复制 `WEIXIN_TOKEN`，不会启动第二个微信轮询器。
- **入口 hook 的实际归属**：Hermes 的 `pre_gateway_dispatch` 在 ingress 阶段通常仍运行在默认
  profile 的插件作用域，而不是路由后的在线 profile。因此默认 profile 的桥接插件带
  `require_online_profile: true` 和 `online_profile: wechat-online`：只有
  `source.profile == wechat-online` 的事件才走在线入口规则（本地直答、无片段注入、无状态编号）；
  路由缺失/未命中的 WeChat 事件在默认 profile 本地拒绝（固定中文提示，`skip`，不调用模型）。
  `gateway` 已判定为 parked/disabled 的显式路由会在入口直接丢弃，不会回退默认 profile。
- 默认 profile 的 `pre_llm_call` 对未命中在线路由的 WeChat 回合返回 `block`（在推理前终止），
  对已标记为 routed-online 的发送者返回在线上下文；`pre_tool_call` 对 routed-online 会话仍执行
  “仅 TTS”白名单，`transform_llm_output` 对未命中在线路由的 WeChat 输出做固定替换。即使 ingress
  规则被绕过，默认 profile 也不会把 WeChat 回合送进 DeepSeek/MCP/私有历史。
- 桥接插件在在线 profile 中带 `online_mode: true`。除 TTS 外的所有工具（包括任何
  `mcp__enterprise_kb__*`）都会被 `pre_tool_call` 拒绝；`pre_gateway_dispatch` 不再调用
  `_ground_document_follow_up`，也不再向在线回合注入文档片段、文档/任务编号或导入回执原文。
- **Phase 2（本地直答）**：显式的本地知识库问题、最近 PDF 的后续问题由桥接插件直接调用
  `/api/integration/search`（同一 `kb_id`，文档后续还会限定 `doc_ids`）和
  `/api/integration/documents/<id>/excerpts`，在本机拼装**原文摘录**回复，通过 adapter 直接发送
  并丢弃该事件（`skip`，不进入 agent 回合、不写在线历史）。它不调用任何模型 provider，因此结果、
  页码/文件名引用、文档回执和该轮对话都不会进入在线历史；下一轮普通聊天也不会带上这些内容。
  adapter 不可用或发送失败时直接丢弃该消息（默认拒绝），绝不回退到在线模型。检索失败/无结果时
  同样只发固定中文提示。
- `allow_online_excerpts` 仅为**保险丝**，默认 `false`；当前没有“把云端摘录发给在线模型”的实现，
  即使误开也不会注入原文。任何未来的云端片段路径必须同时满足该开关和知识库的显式
  `allow_online`，不得削弱现有 scope。
- 在线模式不获取本地模型 lease（`resource_admission: false`），不会占用 Ollama GPU。

安装/验证/回滚（在仓库根目录执行；不会启动网关）：

```powershell
cd server
.\.venv\Scripts\python.exe integrations\weixin_bridge\online_profile.py install --home ..\runtime\hermes
.\.venv\Scripts\python.exe integrations\weixin_bridge\online_profile.py verify  --home ..\runtime\hermes
# 回滚：移除 route，并把 profile 目录改名为 profiles/.removed-wechat-online-<时间戳>
.\.venv\Scripts\python.exe integrations\weixin_bridge\online_profile.py uninstall --home ..\runtime\hermes
```

`install` 会备份 `config.yaml` 为 `config.yaml.bak-online-<时间戳>`；重复执行是幂等的。profile 的
`.env` 只包含 `DEEPSEEK_API_KEY`、`KB_INTEGRATION_TOKEN`、原样复制的 WeChat 授权变量和
`WEIXIN_ACCOUNT_ID`（非 secret），并尽量收紧为当前用户可读写；脚本只打印变量名，不打印值。
`runtime/hermes/` 被 `.gitignore` 忽略，profile 是激活产物，不随提交分发。网关未启动时
`gateway_state.json` 的 `served_profiles` 仍是旧的 `["default"]`；下次启动会按
`profiles_to_serve` 重新计算，不要手工改该运行时文件。

Phase 2 的“本地 RAG”目前是**检索 + 原文摘录拼装**（extractive），不调用本地生成模型；这样能保证
任何 provider 都不会收到原文。若以后要接本地 Ollama 生成，必须另行验证 provider 确为本地且失败
时默认拒绝，不能复用当前在线 provider。

### 微信文档意图路由（最近文件 / 概览 / 内容）

同一条微信文本或语音转写会先按规则分成四类，再决定本地路径，避免把文件信息或原文交给在线模型：

| 意图 | 示例 | 本地路径 |
| --- | --- | --- |
| 最近文件身份/状态 | `刚刚上传的文件你没法知道吗`、`我刚发了哪个文件`、`上传成功了吗` | 只读本会话最近上传映射 + `GET /api/integration/documents/<id>`；**不调用 `/search`，不读 excerpts** |
| 文档概览 | `总结一下这份简历`、`刚刚上传的内容有啥，简要说明` | 现有本地摘要路径（`/api/integration/summarize`，显式 `kb_id` + `doc_id`） |
| 具体内容 | `这份简历里有没有 Kubernetes 经验？`、`简历里有哪些项目经历` | 同一文档限定检索/摘要路径；无最近映射时保留显式知识库范围 |
| 身份/状态 + 内容 | `我刚发的文件上传成功了吗？里面写了什么` | 先给本机确认的文件名/状态，再走内容路径，两问都答 |
| 第一人称个人问题 | `我的项目经历`、`我做过哪些项目`、`我的学历是什么` | 本地单次有界检索（`/api/integration/search`，配置的 `kb_id`，即 MCP `knowledge_search` 的底层接口）；命中直接回复原文摘录，未命中/故障只回本地固定提示 |

- 身份/状态只使用**同一 chat** 的持久映射（`recent_documents.json`）和服务端重新授权的文档元数据；
  回复只含文件名与状态，不含 `doc_id`、`kb_id`、`task_id`。
- 没有最近映射时，身份/状态问题直接本地说明“没有可确认的上传记录”，不会去云端猜文件。
- 只有文档指代、没有明确问身份还是内容的消息（如 `刚才那个文件呢`）在本地请求澄清，不读取或发送
  文件元数据。`这个文档怎么删除` 这类操作问题不算文档意图，仍走普通聊天/操作路径。
- 在线隔离路径下，文本消息在 `pre_gateway_dispatch` 直接本地回复并丢弃事件；语音在 STT 后由
  `pre_llm_call` 用转写文本走同一套判断，命中时 `block` 在线推理，因此在线 provider 收不到文件名、
  编号或原文。非在线/本地模型路径仍用原有的有界 grounding 注入，不调用在线 provider。
- 显式知识库问题仍走现有 `local_kb_intent` 路径，`kb_id` 只来自桥接配置，不能由文本扩大范围。
- 第一人称个人问题（`我的项目经历` 等）复用 MCP `knowledge_search` 背后的同一授权检索接口
  `/api/integration/search`，但在线 profile **仍不注册任何 MCP server**；只使用配置的 `kb_id`，
  跨 KB 证据被丢弃。与普通自动探测不同，这条路径只返回本地原文摘录（不调用生成模型），在无结果
  或服务故障时只发本地固定提示（`_PERSONAL_KB_NO_MATCH` / `_PERSONAL_KB_UNAVAILABLE`），绝不把
  问题交给云端模型编造个人项目、公司或学历。既有的同会话文档问题仍先走 `doc_id` 限定路径；
  `我的简历里有哪些项目` 这类带文档范围的问法不会被这条路径抢走。
- 激活后可在桥接日志看到仅含元数据的 `weixin-online: personal local route selected|result
  status=... chars=... evidence=...`；没有 `selected` 行表示意图门未命中。

**激活**：只复制/刷新桥接插件文件（`bridge.py`、`followup.py`、`online_guard.py` 等）到现有 profile
并重载/重启 Hermes 网关；本改动不需要数据库迁移、不需要改在线 profile 的 `config.yaml`，也不需要
新增环境变量。网关未启动时不会自动生效。

验证（不连接真实微信/网关/模型）：

```powershell
cd server
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_followup -v
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_online_guard -v
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_auto_probe -v
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_personal_local -v
```

### 微信持久偏好（T22）

显式、有界、可删除的微信偏好保存在**项目 MySQL**，不写 Hermes profile 的 `memories/`，也不保存
聊天原文、附件、文档片段或旧 profile 历史。T22 不改变在线 profile 的模型配置：继续使用现有的
`deepseek-flash`（或客户已显式配置的 model/profile）；只有显式传 `--model` 或设置
`online_model` 才覆盖。

支持且仅支持三个键：

| 键 | 值 | 示例命令 |
| --- | --- | --- |
| `name` | 1–40 个文字/数字/空格/`.·-_'’` | `记住我叫张三`、`更新我的名字为李四` |
| `reply_language` | `zh/en/ja/ko/fr/de/es` 及常见中文/英文名称 | `记住用英文回复`、`更新回复语言为日语` |
| `reply_format` | `plain/markdown/concise/detailed/bullet` | `记住用 Markdown 格式回复` |

复合示例：`please remember my name is Lin, I do frontend, call me brother` 只保存名字 `Lin`；
“I do frontend”和额外称呼 `brother` 不会保存，本地回复会明确列出未保存部分，不会声称已保存。

其他命令：`查看我的偏好`、`我叫什么`、`以后叫我张三`、`忘记我的名字`、
`别再叫我张三了`、`忘记所有偏好`。`记住/更新/查看/忘记` 以及自然的 `以后叫我…` 由桥接插件在
**本机**完成并直接回复，不进入任何模型回合；复合命令只保存允许的键，无法保存的部分（例如职业、
额外称呼）在本地说明，绝不回退到在线模型。语音消息在 STT 转写后由 `pre_llm_call` 用转写文本
拦截同样的命令，音频路径和转写原文不进入身份或数据库。大模型只能被动收到“本轮显式注入的偏好
数据”，不能决定身份，也不能把偏好写进别处。

隔离规则：
- 集成安装在服务端由 token 对应的 `client_name` + 绑定账号固定；请求体里的
  `user_id`/`username`/`client_name` 一律忽略。
- 发送者/会话/WeChat bot 账号只来自可信 Hermes 网关（`source.user_id`/`chat_id`/`chat_type`
  和 `WEIXIN_ACCOUNT_ID`），不从用户文本或模型输出读取；模型不能指定另一个身份。
- 同一发送者的 DM 与群、不同群、不同 WeChat bot 账号之间互相隔离；数据库只保存这些维度的
  SHA-256 `subject_key`，不保存微信身份明文。

启用步骤（不需要本仓库重启网关或执行线上迁移）：

1. 在客户 MySQL 执行
   [`20261209_t22_wechat_preference_up.sql`](../../sql/migrations/20261209_t22_wechat_preference_up.sql)；
   全新安装直接执行 [`init.sql`](../../sql/init.sql) 即自带该表。
2. 给微信桥接使用的集成凭据 `permissions` 增加 `memory`。该权限只开放偏好 CRUD，不授予
   知识库、文档、检索或问答能力。
3. 只复制/刷新桥接插件文件（`bridge.py`、`memory.py`、`online_guard.py` 等）到现有 profile；
   **不要**为了 T22 重写在线 profile 的 `config.yaml`，也不要重置它的 `sessions/`/`memories/`。
   只有客户明确要换模型时才用 `--model` 或 `--force-config`。
4. 重启 Hermes 网关后验收。完整命令见
   [T22 安装与验收](../../../docs/T22-微信持久偏好-安装与验收.md)。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `KB_BRIDGE_MEMORY_ENABLED` | `1`（桥接启用时） | 显式偏好命令与在线偏好注入总开关 |
| `KB_BRIDGE_MEMORY_TIMEOUT_SECONDS` | `5` | 偏好 API 单次请求超时 |
| `KB_BRIDGE_MEMORY_CONTEXT_TTL_SECONDS` | `15` | 在线注入块的短缓存；本地命令后立即失效 |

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
# 显式持久偏好（T22）；不需要时置 0
KB_BRIDGE_MEMORY_ENABLED=1
KB_BRIDGE_MEMORY_TIMEOUT_SECONDS=5
KB_BRIDGE_MEMORY_CONTEXT_TTL_SECONDS=15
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
| `KB_BRIDGE_MEMORY_ENABLED` | `1` | 显式偏好命令与在线偏好注入；关闭后命令只回固定提示 |
| `KB_BRIDGE_MEMORY_TIMEOUT_SECONDS` | `5` | 偏好 API 单次请求超时（秒） |
| `KB_BRIDGE_MEMORY_CONTEXT_TTL_SECONDS` | `15` | 在线注入块的短缓存 TTL；本地命令后立即失效 |
| `KB_BRIDGE_ACCOUNT_ID` | 空（回退 `WEIXIN_ACCOUNT_ID`） | WeChat bot 账号命名空间；只用于偏好隔离，不是 secret |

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
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_online_guard -v
.\.venv\Scripts\python.exe -m unittest integrations.weixin_bridge.tests.test_memory -v
# 或
.\.venv\Scripts\python.exe -m unittest discover -s integrations\weixin_bridge\tests -v

# 用真实 Hermes 解释器从出站 payload 验证在线 profile（loopback 假 provider；不连接网关/微信/真实模型）
$py = '<Hermes 安装目录>\installs\<id>\environments\<id>\venv\Scripts\python.exe'
$env:PYTHONPATH = '<仓库>\runtime\hermes\hermes-agent'
cd server
& $py integrations\weixin_bridge\tests\online_route_probe.py `
  --home ..\runtime\hermes
& $py integrations\weixin_bridge\tests\online_payload_probe.py `
  --online-home ..\runtime\hermes\profiles\wechat-online
$env:HERMES_DISABLE_LAZY_INSTALLS = '1'
& $py integrations\weixin_bridge\tests\gateway_dispatch_probe.py

`gateway_dispatch_probe.py` 使用真实 `GatewayRunner._handle_message`、multiplex profile 路由、
session authority 与 provenance；平台 adapter、agent、STT 和 KB 客户端均为合成替身。它验证：
两轮普通聊天落在同一 `agent:wechat-online:` 会话；带 caption 的文档、语音转写后的本地知识库问题
都由桥接直接回复且不调用 agent；路由缺失时默认 profile 本地拒绝；parked/disabled 路由在入口丢弃。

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
