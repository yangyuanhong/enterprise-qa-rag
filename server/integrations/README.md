# 内部集成接口与 MCP 工具契约

本目录的 `mcp_server.py` 是 MCP stdio 适配层。它不直接读写 MySQL/Chroma，也不启动索引执行器；所有业务都通过带集成 token 的 Flask 内部接口完成。

完整的部署、Hermes 配置和复跑说明见 [`docs/T12-Hermes联调配置与复跑说明.md`](../../docs/T12-Hermes联调配置与复跑说明.md)。

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `KB_API_BASE_URL` | Flask 地址，默认 `http://127.0.0.1:5000` |
| `KB_INTEGRATION_TOKEN` | 必填；与 `server` 凭据文件中的 SHA-256 对应；不要提交 |
| `KB_MCP_TIMEOUT_SECONDS` | 普通工具超时，默认 30 |
| `KB_MCP_ASK_TIMEOUT_SECONDS` | 可选问答超时，默认 300 |

MCP 进程的 stdout 只允许协议消息；日志必须写 stderr。业务代码不要 `print()`。

## 工具

| 工具 | 参数 | 行为 |
| --- | --- | --- |
| `kb_list` | 无 | 只列授权知识库 |
| `document_import` | `kb_id`，`inbox_file` 或 `upload_id` 二选一，可选 `source`/`source_message_id`/`idempotency_key` | 只入队，返回 `doc_id/task_id/status`；`source+source_message_id` 形成稳定幂等键 |
| `document_status` | `doc_id` | 返回文档阶段、最近任务、尝试次数/错误 |
| `document_list` | `page`/`size`/`kb_id`/`file_name` | 授权库内分页筛选 |
| `knowledge_search` | `query`/`kb_id`/`doc_ids`/`limit` | 返回真实原文、稳定 chunk_id、分数类型；多库授权时必须显式 kb_id |
| `chunk_get` | `chunk_id` | 只返回当前 active 版本片段；越界/失效拒绝 |
| `knowledge_ask` | `question`/`kb_id`/`session_id` | 可选，复用项目 Agent；一次性 JSON |

## 微信偏好集成接口（非 MCP 工具）

仅桥接插件使用，需要集成凭据的 `memory` 权限：

| 接口 | 参数 | 行为 |
| --- | --- | --- |
| `POST /api/integration/memory/list` | `identity` | 只列显式偏好（名字/回复语言/回复格式） |
| `POST /api/integration/memory/remember` | `identity` + `preference.key/value` | 记住/覆盖一个允许的偏好；不接收聊天原文 |
| `POST /api/integration/memory/update` | `identity` + `preference.key/value` | 只更新已存在的偏好 |
| `POST /api/integration/memory/forget` | `identity` + 可选 `key` | 删除一项；省略 `key` 删除该身份当前范围全部偏好 |

`identity` 只接受 `account_id`/`sender_id`/`chat_id`/`chat_type`，必须由可信网关从 Hermes
事件和 `WEIXIN_ACCOUNT_ID` 得到；`user_id`/`username`/`client_name` 等账号覆盖字段一律忽略。
服务端按 token 对应的安装/绑定账号 + WeChat bot 账号 + 发送者 + 会话范围计算 SHA-256，DM 与群、
不同群、不同 bot 账号、不同安装之间互相隔离；数据库不保存聊天/附件/文档/历史内容。

成功结构：`{"ok": true, "data": ...}`；失败结构：`{"ok": false, "error": {"code": "...", "message": "...", "status": 400}}`。

常见错误码：`unauthorized`、`scope_denied`、`invalid_request`、`not_found`、`queue_full`、`upload_not_found`、`upload_consumed`、`previous_import_deleted`、`kb_required`、`integration_disabled`、`integration_misconfigured`、`service_unreachable`。

## 安全边界

- 请求体不能传 user_id/username 覆盖身份；身份来自 token 绑定的 `username`。
- `kb_ids` 是服务端固定范围，越界文档/片段/导入一律拒绝。
- `inbox_file` 只能是 `INTEGRATION_INBOX_DIR` 内的相对标识；绝对路径、`..`、URL/UNC/设备路径、符号链接逃逸被拒绝。
- 受控上传先返回 `upload_id`，不开放任意文件读取；不提供任意 URL 下载。
- 幂等键只保证“同一稳定来源消息”不重复入库；文件哈希只作提示。
- `memory` 权限只允许三类有界偏好 CRUD；不授予 KB/文档/检索/问答权限，也不保存聊天原文、附件或历史。
- 不打印 token/密码；错误响应不返回内部绝对路径。

## WeChatAgent DSH 私有文本与生图接入

[`wechat_dsh/`](wechat_dsh/README.md) 是独立的、项目自有的 DSH 本地插件，只服务**已授权私聊**的显式前缀命令：
`查知识库：<问题>`（支持 ASCII 冒号、口语逗号、ASR 空白分隔）、
`保存个人信息：<支持的值>`、`查看个人信息`、`忘记个人信息：<支持字段>`。
没有前缀的普通文本（包括 `总结我的项目经验`）不会调用分类器、知识库检索或 memory，直接走原有
上游聊天/安全历史重建；群聊、未授权、assistant 和未映射会话完全保持原路径。
它在 DSH 进程内直接调用
`POST /api/integration/search`（回环地址 + 集成 token），把有可靠正文证据的原文渲染成本地回复，
并通过合成的 `llm/stream` 直接结束本轮，**不调用在线模型**。意图判断前先从 bridge 的
`<untrusted_chat>` 块提取当前用户行，去掉说话人前缀和语音转写标注，避免把窗口/历史包装文本
当成用户问题。轮次结束时会替换 DSH surface 上的
本地 user/assistant 事件，并在 `sourceEventSeqs` 中列入被遮蔽的全部 surface 节点（当前
`dsh-session` 的替换契约）。若替换不受支持，后续本地私聊问题仍走本地回复；后续**普通**私聊消息
不再被永久拦截，而是在 `llm/stream` 中重建为“可信系统/人格 + 当前用户行”的干净请求，并删除工具、
旧 user/assistant、bridge 窗口/摘要和本地原文；如果本轮 host 在 `<untrusted_chat>` 之后附加了可信的
`SOCIAL_VOICE_NOTICE`，重建请求会保留其 `RESPOND_VOICE` 能力，否则只给固定文字 `RESPOND` 提示。
辅助、seed、repair 或无当前用户行的请求仍得到固定安全提示，不抛 `turn_error`。本地回复按文件/页/章节
聚合并保留来源，只在确实省略/截断时附带“节选”说明，避免中途断句或假装完整。每个会话另有一个不含
原文的持久标记，用来识别可能带回本地答案的历史 seed/window/repair 提示。显式前缀命令在
在线模型和污染历史门禁之前处理，只复用现有 `POST /api/integration/memory/{list,remember,forget}`
和 `memory` 权限；身份由 DSH 会话映射的私聊 key、账号目录和 `dm` 范围派生，命令原文不会发送到线上。
前缀解析在解析前只对**已授权私聊**生效；群聊、未授权、assistant 及未映射会话保持原上游路径，
前缀形状的文本不调用 memory/classifier/search，也不打标记。已授权私聊中空/非法前缀、缺少账号/发送者
身份或缺少 `memory` 权限时 fail closed（本地用法/拒绝回复）。原始音频和自由文本记忆不在本阶段范围内；
bridge 提供的语音转写文本仍按普通文本处理。无法确认授权时一律 fail closed。

已授权私聊的 `生图：<描述>` / `生图,<描述>` 使用独立的 `image` 权限调用
`POST /api/integration/image/generate`，服务端固定使用 AICodeWith 官方异步协议
（`gpt-image-2`、`1:1`、`1K`、`n=1`、`medium`），密钥只从后端环境变量
`AICODEWITH_API_KEY` 读取。`图生图：任务 <编号>，<描述>` 在同一私聊/账号/凭据下
引用一个已完成的生图任务，服务端校验其官方结果 URL 后把该 URL 作为
`image_urls` 传给 AICodeWith；不接受客户端直接传 URL，也不上传图片字节。接口创建任务后
立即返回任务编号，不等待图片生成；
插件先回复排队确认；`生图结果：<编号>` 再调用
`GET /api/integration/image/tasks/<id>`，只把服务端校验并重写的官方 HTTPS
结果 URL 作为本地文字发送。稳定消息幂等键在
`(client_name, idempotency_key)` 上唯一，重复请求不会再次创建付费任务；任务状态
持久化在 `t_integration_image_task`，重启后可继续轮询。结果 URL 只接受精确官方主机
（`.com` 重写为 `.ai`），所有上游请求禁用重定向、受总期限和最大轮询次数约束；
手动链路径不下载结果 URL，也不把提示词/结果 URL 写入日志或返回给模型；T29 图片路径仅在
官方主机、禁重定向、无凭据和有界字节/期限/像素上限内下载，并归一化为本地 PNG。

T28 为已完成的私聊任务增加自动同聊天链接投递：插件创建任务时附带
`recipient_key`（原始 `wechat:private:<id>`）和 `account_id`（installed
`readerAccountId`：完整 reader 账号目录路径的 SHA-256，不是 Hook 的短账号文件夹名）；
Flask 后台线程复用同一 T27 轮询预算，完成后重新读取 WeChatAgent 白名单、社交工作
模式、原生 Hook 健康/账号、reader 会话映射和集成凭据 `image` 权限，再通过本机
原生 `POST /SendTextMsg` 发送一次官方 HTTPS 链接，并按其文档轮询 reader
`/api/v1/messages` 核对新的出站精确文本和非零 `serverId`。账号绑定按 installed 公式复核：
`active-account.json.id == account_id == sha256(readerAccountDirectory)`，
reader status 的 `accountDirectory` 是同一目录的 basename，Hook 的
`databaseAccounts` 只与该 basename 比较；任何账号切换/不一致都记
`account_changed` 并跳过，不会把 64 位哈希和 wxid 文件夹直接比较。安装的适配器没有暴露可调用的
durable OneBot 文本 HTTP API，原生 `/SendTextMsg` 只表示提交被接受、本身不返回服务器
回执；实现随后按 adapter 文档轮询 reader messages，出现同账号/同聊天/精确文本的
新出站行且 `serverId` 非零才记 `confirmed`，否则有界窗口后记 `unconfirmed`。采用
持久 `delivery_id` + **at-most-once**：超时/5xx/结果不明也只做一次同样的回执检查，
绝不自动重发；`accepted` 仅保留给历史行。任务在重启后按
`pending/checking/sending` 状态恢复：`checking` 可安全回到 `pending`，`sending`
直接记 `unconfirmed`。群聊、撤销授权、账号变化、映射不唯一或 Hook 不可用一律
跳过自动发送，`生图结果` 手动返回链接的路径保持不变。自动投递需要后端环境变量
`WECHATAGENT_ROOT` 指向 WeChatAgent `data/workspace`，且 `runtime.sender` 为
`wechat-hook`；前台 `wechat-input` 发送后端不支持该 seam。可选的
`WECHATAGENT_DSH_PATCH` 指向 DSH profile 的 `cordis.patch.yml`，设置后会额外重读
插件 managed block 的 `allowedPrivateChats`；未设置时插件级 opt-in 只在创建任务时
生效，服务端仍会复核 installed 白名单、工作模式、账号和 `image` 权限。

T29 在 T28 之上优先发送原生图片：官方结果 URL 经同一精确 HTTPS 主机校验后，在
禁重定向/无凭据/总期限/字节/像素边界内下载并归一化为 PNG，写到 WeChatAgent
`state/hook/outgoing-images/eqa-*.png`，然后调用本机
`POST /SendImgMsg`，body 为 `{"wxidorgid":"<wxid>","path":"<absolute PNG>"}`，
携带 native Bearer token 和 `X-WeChatAgent-Account` 账号 basename。`ret=0` 只代表
提交；随后只认 reader messages 中新的出站 `localType=3` 行，且该行的 `md5`/`length`
与本地 PNG 匹配、`serverId` 非零，才记 `confirmed`。下载/PNG/文件系统/HTTP 4xx/
`ret!=0` 等**提交前确定性失败**才回退 T28 官方链接；超时/5xx/畸形响应等提交后不确定
结果只做 type-3 回执核对，绝不改发链接。重启时 `image_state=sending` 只核对回执，
`preparing`（尚未调用 SendImgMsg）可安全重试；不会重复图片或链接。`生图结果` 仍返回
官方链接。数据库同时保留 `image_state/image_error/image_path/image_md5/image_size`
和既有 `delivery_state`，用于崩溃恢复与审计。
已有 T27 表执行 `server/sql/migrations/20261211_t28_image_delivery_up.sql`，
再执行 `server/sql/migrations/20261212_t29_native_image_up.sql`；全新初始化使用
`server/sql/init.sql`（已包含 T28/T29 列）。已因 `account_changed`
跳过的已完成任务，只要其 `account_id` 仍等于当前
`state/weflow/active-account.json.id`，可在部署修复后把该行的
`delivery_state` 和 `image_state` 重置为 `pending`（并清空图片路径/回执字段）；
不会创建新的 AICodeWith 任务或产生新费用。不要重置 `sending`/`unconfirmed`
的链接或图片任务，也不要跨账号重置；详细只读核对与 SQL 见
[`wechat_dsh/README.md`](wechat_dsh/README.md) 的“Recovering a skipped task”。

## 微信私有生图集成接口（非 MCP 工具）

仅桥接插件使用，需要集成凭据的 `image` 权限；不授予知识库/文档/检索/问答/偏好能力：

| 接口 | 参数 | 行为 |
| --- | --- | --- |
| `POST /api/integration/image/generate` | `prompt` + `idempotency_key`（或 `message_id`）+ `chat_scope`；自动投递另需 `recipient_key` + `account_id`；图生图另需 `reference_task_id`，且只接受同凭据/账号/私聊的 completed 任务 | 创建或复用生图任务；图生图把参考任务已校验的官方 URL 作为 `image_urls` 传给上游；立即返回 `task_id/status`，不等待图片完成 |
| `GET /api/integration/image/tasks/<task_id>` | 路径参数 + `chat_scope` 查询参数 | 查询任务；queued/processing 时最多推进一次有界上游轮询；返回 `result_url`、`auto_delivery`、`delivery_state`、`delivery_error` |

`chat_scope` 是已授权私聊 key 的 64 位十六进制 SHA-256；服务端按
`(client_name, chat_scope, task_id)` 查询，其他客户端或其他私聊即使猜到顺序任务号
也只能得到 `not_found`。服务端不保存私聊 key 明文。

错误码包括 `image_not_configured`、`not_found`、`invalid_request`、
`upstream_timeout`、`upstream_network`、`upstream_failed`、`invalid_result_url`、
`poll_limit`、`timeout`、`submit_uncertain`。响应不包含提示词、上游响应正文、
密钥或未经校验的结果 URL。

该插件使用 DSH 受信任的本地插件 seam，而不是 WeChatAgent API v2 ZIP 插件的 `ctx.fetch`；后者只允许
公开 GET，不能访问回环地址或带自定义请求头。安装脚本只修改目标 DSH profile 的
`cordis.patch.yml`（带备份），不修改已安装的 WeChatAgent 程序或 `dsh-social-bridge-plugin`。

DSH 插件不再调用模型分类接口 `POST /api/integration/kb-intent`；该无状态接口仅为其他集成客户端和
既有服务端测试保留，不再影响微信私聊路由。`kb:intent` 不是插件所需权限；`search` 用于 `查知识库`，
`memory` 用于个人信息前缀，`image` 只用于生图任务的创建/状态查询。
`/api/integration/search` 仍然只返回配置 kb 的正文证据，DSH 插件只在
本地渲染这些片段，不把片段发送到在线模型。最近附件/文档身份/上传状态路由不在本阶段支持范围。

完整边界、安装/验证/回滚和未完成项见 [`wechat_dsh/README.md`](wechat_dsh/README.md)。
