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
