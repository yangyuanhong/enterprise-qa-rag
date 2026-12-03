# server/tests — T01～T11 验证基线

本目录放 T01 的合成资料、固定题集和验证工具，T02 的切分配置/提示词离线检查，T03 的文件/图片边界回归，T04b 的索引版本/切换离线检查和隔离探针，T05 的持久化任务/租约/代次/重试离线检查和隔离 MySQL/Chroma 探针，T06 的统一检索/原文过滤/去重/检索 API 离线检查和隔离检索探针，T07a 的答案引用校验/流式标记过滤/历史兼容离线检查和隔离真实问答探针，T07b 的多轮检索改写/回退/会话隔离离线检查和隔离真实 Ollama 召回对比探针，以及 T07c 的消息状态持久化/同会话并发/删除与断流恢复/安全渲染离线检查和迁移 DDL 探针。

## 文件

| 路径 | 用途 |
| --- | --- |
| `fixtures/t01_reading_notes.txt` | TXT 资料（番茄工作法笔记） |
| `fixtures/t01_project_guide.md` | Markdown 资料（含表格） |
| `fixtures/t01_equipment_table.docx` | 带表格的 DOCX 资料 |
| `fixtures/t01_travel_plan.pdf` | 文本型 PDF 资料 |
| `fixtures/t01_expenses.csv` | CSV 资料 |
| `fixtures/t01_empty.txt` | 0 字节失败样本 |
| `fixtures/t01_corrupt.pdf` | 损坏 PDF 失败样本 |
| `fixtures/t01_subsidy_2025.md` | 2025 版远程办公补贴（与 2026 版冲突） |
| `fixtures/t01_subsidy_2026.md` | 2026 版远程办公补贴（与 2025 版冲突） |
| `fixtures/t01_prompt_injection.md` | 客户反馈模板，含嵌入指令的示例原文 |
| `fixtures/t01_questions.json` | 52 题固定题集：覆盖多轮追问、表格、冲突文档、提示注入与无答案 |
| `test_t01_offline.py` | 不依赖模型/数据库的离线检查 |
| `test_t02_splitter.py` | T02 切分参数、校验、表格/标题回归和提示词/前端文案检查 |
| `test_t03_image_boundary.py` | T03 图片目录/网络/符号链接边界、源文件保护及类型/大小/空/损坏反馈 |
| `test_t04b_versioning.py` | T04b 稳定 ID、首次失败、部分失败、重试、切换、清理/删除、迁移/回滚和候选过滤 |
| `test_t05_tasks.py` | T05 原子入队/领取、同文档排他、容量、租约/代次、接管后禁止发布、失败重试、重启恢复和任务 API |
| `test_t06_retrieval.py` | T06 统一检索、版本/知识库/文档过滤、空集短路、chunk_id 去重、精确正文去重与重复来源保留、编号补召回、检索 API 和旧来源/SSE 兼容 |
| `test_t07a_citations.py` | T07a 稳定片段 ID 引用、预检索/工具结果上下文、伪造与越界标记、流式拆分、无有效引用、未找到清理、历史刷新和前端契约 |
| `test_t07b_query_rewrite.py` | T07b 追问识别、独立问题跳过、超时/异常/空值回退、原问题保留、会话隔离、检索接线、引用/SSE 兼容 |
| `test_t07c_messages.py` | T07c 状态持久化、同会话并发、生成中删除、取消/断流恢复、stale generating 归一化、旧历史兼容、前端清洗接线 |
| `test_t08_security.py` | T08 专用密码哈希/旧 MD5 透明迁移、生产默认密钥与默认密码防护、维护模式拦截、安全错误响应 |
| `test_t09_integration.py` | T09/T11 集成凭据、范围强制、检索 parity、chunk 有效版本、导入幂等/同内容去重复用、收件目录边界、受控上传和可选问答 |
| `test_t22_wechat_memory.py` | T22 微信显式偏好：名字/语言/格式 CRUD、跨会话、发送者/群/账号/安装隔离、`memory` 权限拒绝、无聊天/附件内容、T22 迁移与 `init.sql` 契约 |
| `test_t27_image_generation.py` | T27 AICodeWith 私有生图：专用 `image` 权限、固定 `gpt-image-2/1:1/1K/n=1/medium`、稳定键幂等/单次付费创建、同聊天 `chat_scope` 绑定、`图生图` 只引用同凭据/账号/私聊的 completed 任务官方 URL 并作为 `image_urls`、跨聊天/账号/凭据/缺失/非法/未完成引用拒绝且不建付费任务、客户端 `image_urls` 拒绝、官方 `.com`→`.ai` 结果 URL 重写、HTTPS 精确主机允许列表、禁用重定向、有界轮询/期限、重启续查、超时 `uncertain`、后端密钥 fail closed、提示词/非法 URL 不回传 |
| `test_t28_image_delivery.py` | T28/T29 完成私聊生图：原生 `/SendImgMsg {wxidorgid,path}` + 账号头/native token、官方下载边界与 `outgoing-images/eqa-*.png`、type-3/MD5/serverId 图片回执、确定性失败回退官方链接、提交后不确定结果只核对 type-3 且绝不改发链接、`preparing` 安全重试/`sending` 重启只核回执、`readerAccountId` 与 Hook basename live-shaped 绑定、账号切换/目录不一致拒绝、白名单/工作模式/`image` 权限复核、群聊/撤销/映射跳过、链接 `pending→checking→sending` at-most-once、手动 `生图结果` 保留、worker 先图后链接 |
| `test_doubao_tts.py` | 豆包 TTS 3.0 OpenAI 兼容 `/v1/audio/speech`：专用 token/回环 peer/请求响应上限、SSE base64 解析、MP3/WAV 转换和错误脱敏（全部 mock，不访问上游或 ffmpeg） |
| `test_t13_security_hardening.py` | T13 登录限流、JWT 主动失效（token_version）、模型配置密钥/URL 校验/Key 保留/解密失败 |
| `test_t14_online_guard.py` | T14 知识库线上外发限制：开关/范围/守卫前置（SQLite + mock） |
| `test_t15_ops.py` | T15 waitress 单进程执行器生命周期、分页上限与 LIKE 转义、日志轮转 |
| `test_t16_image.py` | T16 认证原图接口路径边界、重复图片去重 |
| `test_t17_retrieval.py` | T17 中文 BM25+RRF 融合与关键词配额，默认旧策略 |
| `test_t19_dedup.py` | T19 同一知识库字节级 SHA-256 去重：复用已索引/在途文档、失败/删除/重试、知识库隔离、集成幂等优先、旧数据保留与迁移契约 |
| `client/tests/citations.test.mjs`（仓库根目录） | 前端引用展示规则（Node 内置测试，不启动浏览器） |
| `client/tests/markdown.test.mjs`（仓库根目录） | 前端 Markdown 清洗与链接协议白名单（Node 内置测试，不启动浏览器） |
| `tools/make_fixtures.py` | 重新生成合成资料（仅在需要改资料时运行） |
| `tools/t01_isolated_run.py` | 隔离测试库/索引的登录、上传、可选问答基线 |
| `tools/t01_http_smoke.py` | 临时端口上的真实 HTTP health/login/profile/document_list 冒烟 |
| `tools/t01_retrieval_probe.py` | 复现 PDF 日期/预算问题的向量与 rerank 分数 |
| `tools/t04b_version_switch_probe.py` | 专用 MySQL/Chroma 上跑产品版本切换、迁移、回填和候选过滤 |
| `tools/t04b_migration_ddl_probe.py` | 临时隔离库验证 T04b up/down 迁移 SQL，运行后删除临时库 |
| `tools/t05_task_probe.py` | 专用 MySQL/Chroma 上跑上传入口、重启恢复、旧代次接管、失败重试和任务 API |
| `tools/t05_migration_ddl_probe.py` | 临时隔离库验证 T05 up/down 迁移和 `init.sql` 全新初始化，运行后删除临时库 |
| `tools/t06_search_probe.py` | 复用 T01 隔离库/Chroma 验证真实 `POST /api/search` 的中文、编号、文档过滤和失效版本隐藏 |
| `tools/t07a_citation_probe.py` | 复用 T01 隔离库/Chroma 和本机 Ollama，验证真实 SSE 问答里的引用完整性、无答案场景和历史刷新 |
| `tools/t07b_rewrite_probe.py` | 复用 T01 隔离库/Chroma 和本机 Ollama，验证真实追问改写、原问题保留、超时回退、会话隔离和改写前后召回 |
| `tools/t07c_migration_ddl_probe.py` | 临时隔离库验证 T07c up/down 迁移和 `init.sql` 全新初始化，运行后删除临时库 |
| `tools/t08_migration_ddl_probe.py` | 临时隔离库验证 T08 密码哈希列宽 up/down 迁移和 `init.sql` 全新初始化，运行后删除临时库 |
| `tools/t08_backup_restore_probe.py` | 专用 MySQL/Chroma 上跑真实 `kb_backup.py` 备份与恢复，比对恢复前后文档与检索结果 |
| `tools/t09_migration_ddl_probe.py` | 临时隔离库验证 T09 集成表 up/down、幂等唯一键和 `init.sql` 全新初始化 |
| `tools/t13_migration_ddl_probe.py` | 临时隔离库验证 T13 `token_version` up/down 迁移和 `init.sql` 全新初始化，运行后删除临时库 |
| `tools/integration_e2e_probe.py` | 真实隔离 MySQL/Chroma/Flask + MCP stdio 顺序验证 T09/T10/T11 |
| `tools/phasea_browser_acceptance.py` | 阶段 A 真实 Flask+Vite+Edge headless 浏览器闭环（隔离库/索引/合成资料，自动选隔离端口） |
| `tools/t14_retrieval_matrix.py` | 52 题隔离检索对照：默认/BM25+RRF/关键词配额三组 Recall@K、MRR 与复跑指纹 |
| `tools/t14_qa_citation.py` | 52 题隔离问答与引用准确率：独立会话、多轮上下文、本地 Ollama |
| `tools/t18_ocr_acceptance.py` | 隔离 Web 上传 + 真实 PaddleOCR（PNG/混合 PDF/扫描 PDF）+ 持久索引 + 检索精确命中与 provenance 验收 |

## 离线检查

在 `server/` 下执行：

```powershell
# T01 基线
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_t01_*.py" -v
# T02 切分/提示词/前端文案
.\.venv\Scripts\python.exe -m unittest tests.test_t02_splitter -v
# T03 图片/文件边界
.\.venv\Scripts\python.exe -m unittest tests.test_t03_image_boundary -v
# T04b 版本生命周期（SQLite + 内存替身）
.\.venv\Scripts\python.exe -m unittest tests.test_t04b_versioning -v
# T05 持久任务/租约/代次/重试（SQLite + 内存替身）
.\.venv\Scripts\python.exe -m unittest tests.test_t05_tasks -v
# T06 统一检索/过滤/去重/检索 API（SQLite + mock 向量结果）
.\.venv\Scripts\python.exe -m unittest tests.test_t06_retrieval -v
# T07a 答案引用/流式标记/历史刷新（SQLite + 假 Agent）
.\.venv\Scripts\python.exe -m unittest tests.test_t07a_citations -v
# T07b 追问改写/回退/会话隔离（SQLite + 假 Agent/替身模型）
.\.venv\Scripts\python.exe -m unittest tests.test_t07b_query_rewrite -v
# T07c 消息状态/并发/取消/断流/归一化/旧历史兼容（SQLite + 假 Agent）
.\.venv\Scripts\python.exe -m unittest tests.test_t07c_messages -v
# T08 密码哈希/迁移/生产防护/维护模式/安全响应（SQLite + 内存应用）
.\.venv\Scripts\python.exe -m unittest tests.test_t08_security -v
# T09/T11 集成凭据/范围/幂等/传输边界（SQLite + 临时目录 + mock 检索）
.\.venv\Scripts\python.exe -m unittest tests.test_t09_integration -v
# T13 登录限流/JWT 主动失效/模型配置密钥（SQLite + 临时加密文件）
.\.venv\Scripts\python.exe -m unittest tests.test_t13_security_hardening -v
# T14 知识库线上外发限制（SQLite + mock）
.\.venv\Scripts\python.exe -m unittest tests.test_t14_online_guard -v
# T15 waitress/分页上限/LIKE 转义/日志轮转（SQLite + mock waitress）
.\.venv\Scripts\python.exe -m unittest tests.test_t15_ops -v
# T16 认证原图接口/重复图片去重（SQLite + 临时图片目录）
.\.venv\Scripts\python.exe -m unittest tests.test_t16_image -v
# T17 中文 BM25+RRF 融合/关键词配额（SQLite + mock 检索）
.\.venv\Scripts\python.exe -m unittest tests.test_t17_retrieval -v
# T19 同一知识库字节级 SHA-256 去重（SQLite + 临时上传目录）
.\.venv\Scripts\python.exe -m unittest tests.test_t19_dedup -v
# T27 AICodeWith 生图任务/权限/幂等/URL 允许列表/有界轮询（SQLite + mock 上游）
.\.venv\Scripts\python.exe -m unittest tests.test_t27_image_generation -v
# T28 完成私聊生图的自动链接投递（临时 WeChatAgent 工作区 + 假 token/HTTP）
.\.venv\Scripts\python.exe -m unittest tests.test_t28_image_delivery -v
# 豆包 TTS 3.0 OpenAI 兼容语音接口（全 mock，不访问上游/ffmpeg）
.\.venv\Scripts\python.exe -m unittest tests.test_doubao_tts -v
# 全部离线回归
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_t*.py" -v
```

前端引用展示规则和 Markdown 安全渲染用 Node 内置测试，不依赖浏览器或网络：

```powershell
cd client
npm run test:citations
npm run test:markdown
```

检查内容：文件存在性与格式、DOCX 表格结构、PDF 文本层、CSV 行、空/损坏文件错误、题集结构，以及每题锚点确实出现在预期资料中。T02 检查包括：长度/重叠非法配置被拒绝、Config 参数确实改变正文/表格片段数量与边界、表格重叠行、默认片段数与 T01 一致、中文表格和标题路径不回退、问答提示词与前端文案不再限定企业制度。T03 检查包括：当前文档导出目录内的合法图片可进入描述流程；真实 `pymupdf4llm` 从合成 PDF 导出的图片路径可被处理且源 PDF 不变；目录外、父目录穿越、URL/UNC/设备路径和 mock 的符号链接逃逸不会触发读取或删除；父目录外小图不会被删除；上传源文件即使位于导出目录也不会被当作图片处理；类型/大小/空/损坏文件反馈统一；错误图片不阻塞合法图片。全部使用临时合成文件、mock 和本机解析库，不连接 MySQL、Chroma、Ollama，也不访问网络或真实上传目录。

T04b 离线检查使用内存 SQLite 和内存替身，不连接真实数据库/Chroma：稳定 ID 可重入；首次入库失败不产生有效版本；重建部分失败时旧 active 仍可查、残片不进入快照；失败重试产生新版本且不重复；成功后旧版本保留并标记 retired；清理只删 retired；删除文档清理所有版本；向量/关键词使用同一快照和候选阶段过滤；空有效集短路；旧索引 dry-run/回填/幂等迁移、回滚及清理后必须重建。

T05 离线检查同样使用内存 SQLite 和内存替身：入队/同文档幂等和唯一键、queued 容量、claim 的 generation/attempts/租约、租约过期接管、旧代次写 Chroma 前停止、进度/心跳/发布守卫拒绝、发布失败回滚文档字段、自动重试到上限、人工重试创建新任务、重启恢复 queued/running/耗尽/孤儿文档、任务 API、文档列表附带最近任务，以及 init.sql/旧数据里 pending 但没有任务的文档仍可手工重建。

T06 离线检查使用内存 SQLite 和 mock 的向量/关键词结果：中文检索字段完整、页码只在 metadata 提供时出现、完全相同正文在排序后/limit 前精确去重且保留另一来源的 chunk_id/归属、不同标题/章节前缀及大小写/空白差异不合并、同一 chunk_id 跨向量/关键词去重、关闭 rerank 时编号片段在 limit 内优先保留（score=None、score_type=keyword）、常见词不补召回、启用 rerank 时编号片段低于阈值仍保留、知识库/文档过滤同时传到两条路径、空快照/空文档集合不访问 Chroma、writing/failed/retired/计数不一致版本不可见、登录后才可调用检索 API，以及旧来源字段和 SSE sources 事件不变。

T07a 离线检查同样使用内存 SQLite 和假 Agent：检索上下文确实带稳定片段 ID，来源带 in_context/cited；预检索与工具结果都能成为引用；伪造、越界、未进入上下文和非法片段 ID 被丢弃；引用标记跨 token 拆分可重组；重复引用复用序号；未闭合标记不展示；没有有效引用时来源只标检索参考；模型回答“未找到”时清空来源并移除引用链接；持久化后通过消息历史 API 刷新内容与引用状态一致；旧来源没有 cited/in_context 时不会被升级为引用。前端引用规则另用 Node 测试，覆盖旧记录、排序和点击查找。

T07b 离线检查使用内存 SQLite、假 Agent 和可替换的改写模型：首轮和独立问题不调用改写模型；代词“它”、省略句“那休息多久”/“那上海呢”会进入改写路径；改写查询只用于检索，原问题仍用于提示词、数据库和历史展示；空输出、超长/拒答输出、异常和超时都回退原问题；两个会话的改写提示词互不含对方历史；`sources` 事件保留原有 `answer`/`sources` 字段和 `token`/`sources`/`done` 事件类型，并附带可选的 `retrieval_query`/`query_rewrite` 观测字段；引用校验和流式引用链接继续有效。

T07c 离线检查使用内存 SQLite 和假 Agent：assistant 消息状态持久化（completed/failed/cancelled/generating），`done` 事件携带 `status`；同会话并发由内存注册表限制，ask 接口快速失败；生成中删除会话被拒绝，停止后可删除；取消接口把 generating 消息落为 cancelled；客户端断流（GeneratorExit）落为 cancelled 并保留部分内容；刷新历史时残留的 generating 归一化为 failed，真正生成中的不变；失败/取消的回答不进入下一轮历史；旧记录默认 completed 向后兼容；completed 流程保持 T07a 引用与 SSE 契约。前端 Markdown 清洗与链接协议白名单另用 Node 测试覆盖。

## 隔离上传/问答

在仓库根目录执行：

```bash
server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset
server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset --qa
server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset --qa --questions q01,q05,q11
```

脚本的安全边界：

- 数据库名固定为 `db_enterprise_qa_t01`，启动时校验 `Config.DB_NAME`；不会连接/写入 `db_enterprise_qa`。
- Chroma 固定为 `tests/.runtime/chroma_t01`，上传目录固定为 `tests/.runtime/uploads`；不会写入 `server/chroma_db` 或 `server/uploads`。
- `--reset` 只删除上述专用测试库和 `tests/.runtime/` 下的索引/上传目录，不会删除真实数据。
- 测试管理员 `t01_admin` 和密码只存在于临时测试库，不使用真实账号。
- 模型调用只访问本机 Ollama；视觉模型在该脚本中关闭（资料不含图片）。
- `MODEL_PROVIDER_FILE` 固定到 `tests/.runtime/model-provider.enc`（不存在），不会读取真实 `server/model-provider.enc`，provider 固定为本地 ollama。
- 报告默认写入 `tests/.runtime/t01_report.json`，可用 `--report` 指定；T03 复跑使用 `tests/.runtime/t03_report.json`，未覆盖 T01/T02 报告。

该脚本通过 Flask 测试客户端调用真实路由，但不启动浏览器或真实端口；这属于应用内联调，不等同于浏览器/微信/MCP 验收。

## 真实 HTTP 冒烟

先执行一次 `t01_isolated_run.py --reset`，再运行：

```bash
server/.venv/Scripts/python.exe server/tests/tools/t01_http_smoke.py
```

脚本使用 `create_app()` + `make_server` 在临时端口启动真实 HTTP 服务，验证 `/api/health`、登录、`/api/auth/profile` 和 `/api/documents`（预期 4/4）。它不启动前端、不占用 5000 端口，也不通过 HTTP 上传文件。

## T04b 隔离版本切换探针

在仓库根目录执行（会重建专用库和专用目录）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t04b_version_switch_probe.py --reset
```

安全边界：

- 数据库名固定为 `db_enterprise_qa_t04b`，`--reset` 只删除该专用库；启动时校验 `Config.DB_NAME`。
- Chroma 固定为 `tests/.runtime/t04b/chroma`，上传目录为 `tests/.runtime/t04b/uploads`；不写真实 `server/chroma_db` 或 `server/uploads`。
- 使用固定 8 维合成向量，不调用 Ollama、不解析真实资料、不读取真实账号。
- 报告写入 `tests/.runtime/t04b/t04b_report.json`，`--report` 只能指向该目录。
- 覆盖产品代码 `DocumentService`、`IndexVersionService`、`VectorStore`、`IndexMigrationService` 的首次失败、部分失败、重试、切换、清理、删除、旧数据迁移和回滚。

迁移 SQL 的 up/down 结构用临时库验证，运行后自动删除专用库：

```powershell
server\.venv\Scripts\python.exe server\tests\tools\t04b_migration_ddl_probe.py --reset
```

## T05 持久任务隔离探针

在仓库根目录执行（会重建专用库和专用目录）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t05_task_probe.py --reset
```

安全边界：

- 数据库名固定为 `db_enterprise_qa_t05`，`--reset` 只删除该专用库；启动时校验 `Config.DB_NAME`。
- Chroma 固定为 `tests/.runtime/t05/chroma`，上传目录为 `tests/.runtime/t05/uploads`；不写真实 `server/chroma_db` 或 `server/uploads`。
- 使用固定 8 维合成向量和合成上传文本，不调用 Ollama、不读取真实资料或账号。
- 报告写入 `tests/.runtime/t05/t05_report.json`。
- 覆盖：正常上传入口、queued 任务重启后完成、running 任务恢复并递增代次、租约过期接管、旧代次心跳/进度/发布/状态全部被拒、自动重试上限、任务 API 人工重试、同文档唯一活动和队列容量。
- 单执行器锁使用 MySQL `GET_LOCK`；探针会验证第二次启动和第二个 MySQL 执行器锁都被拒绝。

迁移 SQL 的 up/down 和 `init.sql` 全新初始化用临时库验证，运行后自动删除临时库：

```powershell
server\.venv\Scripts\python.exe server\tests\tools\t05_migration_ddl_probe.py --reset
```

## T06 隔离检索探针

先执行一次 `t01_isolated_run.py --reset`（建好隔离库和 Chroma），再运行：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t06_search_probe.py
server\.venv\Scripts\python.exe server\tests\tools\t06_search_probe.py --no-rerank
```

安全边界：

- 固定使用 `db_enterprise_qa_t01`、`tests/.runtime/chroma_t01` 和 `tests/.runtime/uploads`；启动时校验库名，不接触真实库/索引/上传目录。
- 通过 Flask 测试客户端走真实 `POST /api/search`，实际调用本机 Ollama 嵌入模型和可选的 rerank 模型。
- 验证登录要求、中文原文、编号（EQ-204）命中、限定文档过滤、writing 版本不可见；报告写入 `tests/.runtime/t06/search_probe.json`。
- 探针只在隔离库中临时插入一个失效版本文档，验证后删除。

## T07a 隔离引用探针

先执行一次 `t01_isolated_run.py --reset`（建好隔离库、Chroma 和上传资料），再运行：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t07a_citation_probe.py
server\.venv\Scripts\python.exe server\tests\tools\t07a_citation_probe.py --questions q03,q09,q12 --report server\tests\.runtime\t07a\citation_probe_more.json
```

安全边界：

- 固定使用 `db_enterprise_qa_t01`、`tests/.runtime/chroma_t01` 和 `tests/.runtime/uploads`；启动时校验库名，不接触真实库/索引/上传目录。
- 通过 Flask 测试客户端走真实 `POST /api/chat/ask` SSE，实际调用本机 Ollama 模型、嵌入和 rerank；失败时明确记录，不伪造通过。
- 校验引用链接与来源的 cited/in_context/citation_index 一致、伪造标记不进入最终答案、无答案题不把检索参考当引用，并通过消息历史 API 复核刷新结果。
- 报告只写入 `tests/.runtime/t07a/`；不会重建隔离库，需先跑 T01 上传。

## T07b 隔离改写探针

先执行一次 `t01_isolated_run.py --reset`（建好隔离库、Chroma 和上传资料），再运行：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t07b_rewrite_probe.py
```

安全边界：

- 固定使用 `db_enterprise_qa_t01`、`tests/.runtime/chroma_t01` 和 `tests/.runtime/uploads`；启动时校验库名，不接触真实库/索引/上传目录。
- 通过 Flask 测试客户端走真实 `POST /api/chat/ask` SSE，实际调用本机 Ollama 的 `qwen3:8b` 改写/问答模型和嵌入/rerank 模型。
- 覆盖同会话省略追问（“那休息多久？”）、代词追问（“那它存放在哪里？”）、地点切换（“那上海呢？”）、首轮、独立问题、超时回退，并直接调用 `RetrievalService.search` 记录改写前后召回。
- 通过包装 `_invoke_model` 捕获改写提示词，验证只含本会话历史；报告不写入完整提示词，只记录长度和跨会话标记检查。
- 报告只写入 `tests/.runtime/t07b/rewrite_probe.json`；不会重建隔离库，需先跑 T01 上传。

## T07c 消息状态迁移 DDL 探针

T07c 的 up/down 迁移 SQL 和 `init.sql` 全新初始化用临时隔离库验证，运行后自动删除临时库：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t07c_migration_ddl_probe.py --reset
```

安全边界：数据库名固定为 `db_enterprise_qa_t07c_migration`（及 `db_enterprise_qa_t07c_init`），启动时校验库名，不接触真实 `db_enterprise_qa`；只建旧结构的 `t_chat_session`/`t_chat_message` 并插入一条旧消息，验证 up 加列、旧行回填 `completed`、down 移除列，以及 `init.sql` 全新库自带状态列；报告写入 `tests/.runtime/t07c/`。

## T08 密码哈希迁移 DDL 探针

T08 的密码哈希列宽 up/down 迁移和 `init.sql` 全新初始化用临时隔离库验证，运行后自动删除临时库：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t08_migration_ddl_probe.py --reset
```

安全边界：数据库名固定为 `db_enterprise_qa_t08_migration`（及 `db_enterprise_qa_t08_init`），启动时校验库名，不接触真实 `db_enterprise_qa`；只建旧结构 `t_user`（`CHAR(32)`）并插入一条旧 MD5 行，验证 up 加宽到 `VARCHAR(255)` 且旧值不变、down 缩回 `CHAR(32)`，以及 `init.sql` 全新库密码列已加宽；报告写入 `tests/.runtime/t08/`。

## T08 停机备份恢复隔离探针

在仓库根目录执行（会重建专用库和专用目录，不调用 Ollama）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t08_backup_restore_probe.py --reset
```

安全边界：

- 数据库名固定为 `db_enterprise_qa_t08`，`--reset` 只删除该专用库；启动时校验 `Config.DB_NAME`。
- Chroma 固定为 `tests/.runtime/t08/chroma`，上传目录为 `tests/.runtime/t08/uploads`；不写真实 `server/chroma_db` 或 `server/uploads`。
- 使用固定 8 维合成向量，不调用 Ollama、不读取真实资料或账号；数据库密码只经 `MYSQL_PWD` 环境变量传递，不打印。
- 覆盖真实 `server/scripts/kb_backup.py` 的 `mysqldump` 备份、清库/清目录模拟故障、`mysql` 恢复，并比对恢复前后文档记录与向量/关键词检索结果一致。
- 报告写入 `tests/.runtime/t08/t08_backup_restore_report.json`。

## T09/T11 集成离线检查

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_t09_integration -v
```

使用内存 SQLite、`tests/.runtime` 下的临时上传/收件目录和 mock 检索结果，不连接 MySQL/Chroma/Ollama。覆盖凭据文件 fail closed、缺失/错误 token、权限、知识库/文档/任务/chunk 越界、Web/集成检索一致、导入幂等/同内容提示/无稳定键警告、收件目录穿越和绝对路径拒绝、受控上传/重复 upload_id/跨客户端 upload_id、问答会话归属。

## T09 集成表迁移 DDL 探针

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t09_migration_ddl_probe.py --reset
```

安全边界：数据库名固定为 `db_enterprise_qa_t09_migration`（及 `db_enterprise_qa_t09_init`），启动时校验并运行后删除；不接触真实库。验证 up/down、`(client_name,idempotency_key)` 唯一键、多 NULL 幂等键和 `init.sql` 全新库。

## T13 登录限流、JWT 主动失效与模型密钥离线检查

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_t13_security_hardening -v
```

使用内存 SQLite、内存登录限流器和 `tests/.runtime` 下的临时加密文件，不连接 MySQL/Chroma/Ollama，也不读写真实的 `server/model-provider.enc`。覆盖：按账号与 IP 的失败计数/锁定/成功重置/窗口剪枝、锁定期间 429、改密/重置/改角色后旧 token 失效、旧 token（无 `ver`）按版本 0 兼容；生产环境保存中转站配置强制 `MODEL_SETTINGS_SECRET`、旧 `JWT_SECRET` 派生密钥的加密文件透明升级、`prepare_settings` 的 URL 校验/Key 保留/解密失败。

## T13 token_version 迁移 DDL 探针

T13 的 `token_version` up/down 迁移和 `init.sql` 全新初始化用临时隔离库验证，运行后自动删除临时库：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t13_migration_ddl_probe.py --reset
```

安全边界：数据库名固定为 `db_enterprise_qa_t13_migration`（及 `db_enterprise_qa_t13_init`），启动时校验库名，不接触真实 `db_enterprise_qa`；只建旧结构 `t_user`（无 `token_version`）并插入一条旧行，验证 up 加列且旧行默认 0、down 移除列，以及 `init.sql` 全新库自带该列；报告写入 `tests/.runtime/t13/`。

## T09/T10/T11 集成 + MCP stdio 联调

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\integration_e2e_probe.py --reset
```

安全边界：

- 数据库固定 `db_enterprise_qa_integration`；Chroma/上传/暂存/收件目录固定在 `tests/.runtime/integration/`。
- 使用合成番茄钟/设备文本，真实调用本机 Ollama 嵌入/rerank/问答模型；不读取真实资料或账号。
- 进程内用 `make_server` 启动临时 HTTP 服务（端口 5010），不启动第二个索引执行器；所有导入只入队。
- MCP 服务用本机 `mcp==2.3.0` 客户端以 stdio 子进程启动，验证发现、导入、状态、检索、chunk、可选问答、重复投递、目录穿越和受控 upload_id。
- 报告写入 `tests/.runtime/integration/t09_integration_report.json`、`t10_mcp_report.json`、`t11_transfer_report.json`。

## T14 52 题检索对照

先运行一次 `t01_isolated_run.py --reset` 建好 52 题对应的隔离语料（8 份合成资料成功、2 份失败样本不入库），再执行：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t14_retrieval_matrix.py
```

安全边界：

- 只读 `db_enterprise_qa_t01`、`tests/.runtime/chroma_t01` 和 `tests/.runtime/uploads`；启动时校验库名和目录。
- 只调用本机 Ollama 嵌入与本地 fastembed rerank；`MODEL_PROVIDER_FILE` 固定到不存在的 `tests/.runtime/t14/model-provider.enc`，不会读取真实 `server/model-provider.enc`。
- 三组配置共用同一次索引：`legacy_default`（默认旧策略）、`bm25_rrf`（`CHINESE_BM25_ENABLED=1`）、`keyword_quota_2`（`KEYWORD_QUOTA=2`）。运行结束恢复默认开关。
- Recall@K 的定义：前 K 条结果中存在一条同时来自 `expected_file` 且正文包含全部 `expected_anchors` 的片段；多轮追问题使用题目原文，不注入历史。
- 报告写入 `tests/.runtime/t14/retrieval_matrix.json`；同索引同题集重复运行应得到相同 `fingerprint`。

## T14 52 题问答与引用准确率

先执行 `t01_isolated_run.py --reset`，确认本机 Ollama 已安装 `qwen3:8b`、`qwen3-embedding:4b`，再执行：

```powershell
$env:PYTHONIOENCODING='utf-8'
# 先跑 2 题冒烟
server\.venv\Scripts\python.exe server\tests\tools\t14_qa_citation.py --ids q01,q43
# 全量 52 题
server\.venv\Scripts\python.exe server\tests\tools\t14_qa_citation.py
```

安全边界：

- 使用与 T01 相同的隔离库/Chroma/上传目录；模型配置路径固定为不存在的隔离文件，provider 必须是本机 `ollama`，否则拒绝运行。
- 每题独立会话；5 道多轮追问题先在同一会话发一条上下文题，再发目标题，避免所有题共用历史串题。
- 引用准确率：只统计后端标记 `cited=True` 的来源；micro precision 的分母是所有引用链接，分子是“来自预期文件且片段本身包含全部证据锚点”的引用。无答案题仍挂引用记为失败。
- 报告写入 `tests/.runtime/t14/qa_citation.json`，逐题进度写入 `qa_citation_progress.jsonl`；Ollama 不可用/模型缺失会明确报错，不伪造通过。

## T18 OCR 上传/索引/检索验收

先确认隔离 OCR venv 存在（项目 `server/.venv` 默认不含 PaddleOCR）：

```powershell
& "$env:TEMP\enterprise-ocr-probe\Scripts\python.exe" -c "import paddleocr, paddle; print(paddleocr.__version__, paddle.__version__)"
```

在仓库根目录执行（会重建专用库和专用目录）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t18_ocr_acceptance.py --reset
```

安全边界：

- 数据库固定 `db_enterprise_qa_t18_ocr`；Chroma/上传/日志固定 `tests/.runtime/t18/`，不写真实库/索引/上传目录/日志。
- 通过临时回环端口启动真实 Flask HTTP 服务，用真实 `POST /api/documents/upload` 上传；为测试库启动单执行器，完成真实 OCR、Chroma 写入和 MySQL 版本切换。
- OCR 使用 `--ocr-venv`（默认 `%TEMP%\enterprise-ocr-probe`）中的 PaddleOCR/PaddlePaddle，只追加其 `site-packages` 到 `sys.path`，不修改 `server/.venv`；视觉模型显式关闭。
- 嵌入用本机 Ollama `qwen3-embedding:4b`；rerank 默认使用本地 `BAAI/bge-reranker-v2-m3-int8`，可加 `--no-rerank` 关闭。
- 合成输入与 token：PNG `PNGQ7X9K`；混合 PDF 原生/表格 `HT-2026-0042` + 栅格附件 OCR `RASTERK2M7`；扫描 PDF `SCANW2P6`。
- 每个 token 走真实 `POST /api/search`，核对精确正文、`doc_id/file_name/version/chunk_id`、MySQL active 版本、Chroma 行、active 版本集合和上传文件 SHA-256。
- 报告写入 `tests/.runtime/t18/t18_report.json`；Ancient PDF 明确延后，不在本探针中生成或运行。
- 详细记录见 `docs/T18-OCR-验收记录.md`。

## 阶段 A 浏览器闭环

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\phasea_browser_acceptance.py --reset
```

安全边界：数据库固定 `db_enterprise_qa_phasea`；Chroma/上传目录固定在 `tests/.runtime/phasea/`；只上传 `fixtures/` 下的合成资料；使用 Edge headless（Playwright `channel="msedge"`）连接真实 Flask + Vite。默认优先使用 5000/5173，若已被实际服务占用则自动改选 5500-5599/5273-5373 的空闲端口，不停止、不接管已有进程；前端使用 `client/tests/vite.phasea.config.ts` 把 `/api` 代理到隔离后端，并预热依赖与懒加载路由，避免 Vite 首次预构建重载造成假失败。报告和截图在 `tests/.runtime/phasea/`。

## 检索分数探针

先执行一次 `t01_isolated_run.py --reset`，再运行：

```bash
server/.venv/Scripts/python.exe server/tests/tools/t01_retrieval_probe.py
```

脚本只读取隔离 Chroma 和隔离库 `db_enterprise_qa_t01` 的有效版本映射，调用本地嵌入和 rerank 模型，打印“杭州之行日期”“杭州旅行预算总额”等查询的向量/重排分数，用于复现 q07/q08 的失败原因。不会读写真实索引或真实数据库；需在 T04b 后重新跑一次 `t01_isolated_run.py --reset`，让隔离文档带有版本记录。

## 清理

```sql
DROP DATABASE IF EXISTS db_enterprise_qa_t01;
DROP DATABASE IF EXISTS db_enterprise_qa_t04b;
DROP DATABASE IF EXISTS db_enterprise_qa_t05;
DROP DATABASE IF EXISTS db_enterprise_qa_t05_migration;
DROP DATABASE IF EXISTS db_enterprise_qa_t05_init;
DROP DATABASE IF EXISTS db_enterprise_qa_t07c_migration;
DROP DATABASE IF EXISTS db_enterprise_qa_t07c_init;
DROP DATABASE IF EXISTS db_enterprise_qa_t08;
DROP DATABASE IF EXISTS db_enterprise_qa_t08_migration;
DROP DATABASE IF EXISTS db_enterprise_qa_t08_init;
DROP DATABASE IF EXISTS db_enterprise_qa_t09_migration;
DROP DATABASE IF EXISTS db_enterprise_qa_t09_init;
DROP DATABASE IF EXISTS db_enterprise_qa_t13_migration;
DROP DATABASE IF EXISTS db_enterprise_qa_t13_init;
DROP DATABASE IF EXISTS db_enterprise_qa_integration;
DROP DATABASE IF EXISTS db_enterprise_qa_t18_ocr;
DROP DATABASE IF EXISTS db_enterprise_qa_phasea;
```

再删除 `server/tests/.runtime/` 即可。清理前确认没有正在运行的验证脚本。`db_enterprise_qa_t04a` 由 T04a 记录单独维护。

## 重新生成资料

```bash
server/.venv/Scripts/python.exe server/tests/tools/make_fixtures.py
```

生成器使用 Windows 自带 `simhei.ttf` 生成中文文本 PDF；如果换机器，请先确认字体存在，或修改生成器中的字体路径。生成后重新运行离线检查，并更新 `t01_questions.json` 中受影响的锚点。
