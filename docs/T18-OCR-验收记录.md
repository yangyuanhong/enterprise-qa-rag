# T18 OCR 上传、持久索引与检索验收记录

- 验收日期：2026-11-29
- 验收对象：Web 上传 → 真实 PaddleOCR → 持久化索引（MySQL 版本 + Chroma）→ Web 检索
- 验收结论：**通过**
- 结果摘要：3/3 个合成输入入库成功，4/4 个预期 token 检索到精确命中，87/87 项检查通过，0 blocker
- 验收脚本：`server/tests/tools/t18_ocr_acceptance.py`
- 机器可读报告：`server/tests/.runtime/t18/t18_report.json`

## 1. 范围

本轮只验证“上传到检索”的 OCR 主链路，覆盖三类输入：

| 输入 | 类型 | 预期 token | token 来源 | 验收重点 |
| --- | --- | --- | --- | --- |
| `t18_asset_token.png` | PNG 图片 | `PNGQ7X9K` | OCR | 独立图片上传、真实 OCR、入库、精确检索 |
| `t18_mixed_contract.pdf` | 原生文本/表格 + 栅格附件 PDF | `HT-2026-0042` | 原生文本/表格 | 原生文本和表格内容不丢失、可检索 |
| 同上 | 混合 PDF | `RASTERK2M7` | 栅格附件 OCR | 原生页面中的图片区域被真实 OCR 后入库 |
| `t18_scanned_contract.pdf` | 扫描 PDF（无文本层） | `SCANW2P6` | 整页 OCR | 扫描页走 OCR 分支、入库、精确检索 |

### 明确不在本轮范围

- **Ancient PDF 延后**：按本轮要求不生成、不解析、不验收，报告中记录为 `deferred`。
- 不改 OCR 服务、图片服务、索引/检索产品逻辑，也不改 Hermes/MCP 桥接。
- 不验证问答生成、引用标记、前端页面或浏览器闭环；本轮只到 `POST /api/search` 的检索结果与 provenance。
- 不使用真实资料、真实账号、真实数据库或真实上传/索引目录。

## 2. 隔离边界

| 资源 | 本轮取值 | 说明 |
| --- | --- | --- |
| MySQL 库 | `db_enterprise_qa_t18_ocr` | `--reset` 只删除/重建该库；启动时校验 `Config.DB_NAME` |
| Chroma | `server/tests/.runtime/t18/chroma` | 不写 `server/chroma_db` |
| 上传目录 | `server/tests/.runtime/t18/uploads` | 不写 `server/uploads` |
| 图片导出目录 | `server/tests/.runtime/t18/uploads/images` | 本轮关闭视觉模型，不使用该目录 |
| 日志 | `server/tests/.runtime/t18/logs` | 不写 `server/logs` |
| 模型配置 | `server/tests/.runtime/t18/model-provider.enc`（不存在） | 不读真实 `server/model-provider.enc` |
| HTTP 服务 | `127.0.0.1` 临时端口（Werkzeug `make_server`，本轮 50336） | 不占用、不重启 5000/5173 上的现有服务 |
| 索引执行器 | 测试库作用域的 `GET_LOCK`：`db_enterprise_qa_t18_ocr:index_task_executor` | 与线上库的 `db_enterprise_qa:index_task_executor` 不同名 |
| 模型 | 本机 Ollama `qwen3-embedding:4b`；本机 fastembed rerank `BAAI/bge-reranker-v2-m3-int8` | 只访问 `127.0.0.1:11434`，不访问外部模型服务 |
| OCR | `%TEMP%\enterprise-ocr-probe` 中的 PaddleOCR 3.7.0 / PaddlePaddle 3.3.1 | 追加到 `sys.path` 使用，不修改 `server/.venv` |

隔离核验（运行后）：

- 真实库 `db_enterprise_qa` 文档数仍为 23，测试库 `db_enterprise_qa_t18_ocr` 为 3。
- `server/chroma_db`、`server/uploads` 的修改时间保持运行前状态。
- 端口 5000（现有 Flask 服务）、5173（Vite）、3306、11434 仍在监听，未被本探针停止或接管。

## 3. 运行环境

| 项 | 值 |
| --- | --- |
| 项目 Python | `server/.venv/Scripts/python.exe`，Python 3.12.11 |
| OCR Python | `%TEMP%\enterprise-ocr-probe\Scripts\python.exe`（同一 Python 3.12.11） |
| PaddleOCR | 3.7.0 |
| PaddlePaddle | 3.3.1 |
| OCR 设备 | CPU，`enable_mkldnn=False` |
| OCR 模型缓存 | `C:\Users\<user>\.paddlex\official_models`（PP-OCRv6_medium_det/rec 等已缓存） |
| 嵌入模型 | `qwen3-embedding:4b`（Ollama 0.40.19，本地） |
| Rerank | `BAAI/bge-reranker-v2-m3-int8`（fastembed，本地缓存，`RERANK_LOCAL_ONLY=1`） |
| 视觉模型 | 本轮显式为空字符串，PDF 图片区域走 PaddleOCR，不走视觉大模型 |

`server/.venv` 没有 PaddleOCR。探针在导入项目代码前检测 `paddleocr`，缺失时把
`--ocr-venv`（默认 `%TEMP%\enterprise-ocr-probe`）的 `Lib/site-packages` **追加**到
`sys.path` 末尾：项目包仍优先从 `server/.venv` 加载，只从隔离 OCR venv 补充
PaddleOCR/Paddle 及其依赖。这样不需要往 `server/.venv` 安装 Paddle，也不影响正在运行的服务。

## 4. 合成数据

所有内容均为虚构，不含真实合同、客户或个人信息。探针每次运行在
`server/tests/.runtime/t18/fixtures/` 重新生成：

| 文件 | 生成方式 | 关键内容 |
| --- | --- | --- |
| `t18_asset_token.png` | Pillow 白底黑字，1400×500 | `ASSET TOKEN PNGQ7X9K`、`资产编号 PNGQ7X9K 保管人 李明` |
| `t18_raster_attachment.png` | Pillow | `附件编号 RASTERK2M7`、`RASTER ATTACHMENT RASTERK2M7` |
| `t18_mixed_contract.pdf` | PyMuPDF：SimHei 原生文本 + 表格 + 嵌入上面的栅格 PNG | 原生 `HT-2026-0042`、表格行“付款节点 / 验收后 30 日”、图片区域 |
| `t18_scanned_page.png` | Pillow，1240×1754 整页图 | `SCANNED CONTRACT`、`SCANW2P6`、签署日期、甲乙方 |
| `t18_scanned_contract.pdf` | PyMuPDF：整页只嵌入图片，无文本层 | 扫描页 |

混合 PDF 的原生文本层只包含 `HT-2026-0042`，不包含 `RASTERK2M7`；扫描 PDF 的
`page.get_text()` 为空。因此 `RASTERK2M7` 和 `SCANW2P6` 只可能来自真实 OCR，
`HT-2026-0042` 则用于证明原生文本/表格没有被 OCR 流程覆盖或丢失。

## 5. 执行命令

在仓库根目录、PowerShell 下执行：

```powershell
$env:PYTHONIOENCODING='utf-8'

# 使用已有的隔离 OCR venv（默认会自动找 %TEMP%\enterprise-ocr-probe）
server\.venv\Scripts\python.exe server\tests\tools\t18_ocr_acceptance.py --reset

# 显式指定 OCR venv
server\.venv\Scripts\python.exe server\tests\tools\t18_ocr_acceptance.py --reset `
    --ocr-venv "$env:TEMP\enterprise-ocr-probe"

# 如需排除本地 rerank、只验证向量+关键词补召回：
server\.venv\Scripts\python.exe server\tests\tools\t18_ocr_acceptance.py --reset --no-rerank
```

`--reset` 只删除 `db_enterprise_qa_t18_ocr` 和 `server/tests/.runtime/t18/`。
`--report` 只能指向 `server/tests/.runtime/t18/` 下。

退出码：`0` 全部通过；`1` 有检查失败；`2` 环境/隔离前置条件不满足（例如找不到 PaddleOCR）。

本轮实际命令：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t18_ocr_acceptance.py --reset
```

退出码 `0`。总耗时约 30 秒；其中 PNG 索引 7.38 秒、混合 PDF 4.96 秒、扫描 PDF 11.59 秒
（首次 PaddleOCR 初始化约 4 秒，之后复用引擎）。

## 6. 验收方法

### 6.1 Web 上传与持久任务

1. 探针用真实 `POST /api/auth/login` 登录隔离测试管理员。
2. 通过真实 `POST /api/documents/upload` 以 multipart 上传合成文件，取得 `doc_id` 和 `task_id`。
3. `POST /api/documents/upload` 只入队；探针为测试库启动产品自带的持久化索引执行器，
   由执行器完成 `t_index_task` → 解析/OCR → 切分 → Chroma 写入 → MySQL 版本切换。
4. 轮询 `t_document.status` 和 `t_index_task.status`，直到 `done` / `succeeded`。

### 6.2 真实 OCR

- PNG：`DocumentService.extract_text(..., "png")` → `ocr_service.read_uploaded_image`。
- 混合 PDF：页面有原生文本，`is_scanned_page=False`；`image_regions` 发现 1 个
  足够大的栅格区域；`recognize_page(clip=...)` 对图片区域执行 OCR，并把结果追加为
  “图片识别文字”。
- 扫描 PDF：`page.get_text()` 为空且图片覆盖整页，`is_scanned_page=True`；
  `recognize_page(page)` 对整页执行 OCR。

探针记录了 OCR 前后的对照：混合 PDF 原生文本层不含 `RASTERK2M7`，扫描 PDF
原生文本为空，但最终索引片段包含对应 token；这排除了“伪造 OCR 文本”或“只读文本层”的假通过。

### 6.3 精确命中

对每个 token 调用真实 `POST /api/search`：

```json
{"query": "<token>", "kb_id": 1, "limit": 8}
```

精确命中的定义为：返回结果的 `content` 中**大小写敏感的完整 token** 出现，且
`doc_id`/`file_name` 与预期文档一致；同时检查没有任何其他文档的片段包含该 token。

### 6.4 provenance（归属链）

每个被选中的精确命中都要通过以下核对：

1. **API 字段**：`doc_id`、`file_name`、`version` 与 MySQL 当前 active 版本一致。
2. **chunk_id**：符合 `"{doc_id}:v{version}:c{seq}"` 稳定 ID 格式。
3. **MySQL 文档/版本**：`t_document.status=1`，`active_version_id` 指向该版本；
   `t_document_version.status=ready`，`chunk_count == expected_chunk_count > 0`；
   `t_index_task.status=succeeded`。
4. **Chroma 行**：用 `chunk_id` 直接读取，正文必须与 API 返回正文完全相等；
   metadata 的 `doc_id/file_name/version/ver_key/chunk_id/seq` 全部匹配。
5. **active 版本快照**：该 `chunk_id` 属于 `VectorStore.inspect_version(ver_key)` 返回的
   当前 active 版本片段集合。
6. **上传源文件**：`t_document.file_path` 指向隔离上传目录，文件仍存在，SHA-256
   与生成时的 fixture 完全一致。

## 7. 结果

### 7.1 汇总

| 指标 | 结果 |
| --- | --- |
| 输入 fixture | 3/3 入库成功 |
| 预期 token | 4/4 精确命中 |
| 检查项 | 87/87 通过 |
| Blocker | 0 |
| 失败检查 | 0 |
| 退出码 | 0 |

### 7.2 精确命中与索引归属

| 文件 | token | 来源 | 精确命中排名 | 选中 chunk | 版本 | rerank 分数 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `t18_asset_token.png` | `PNGQ7X9K` | OCR | 1 | `1:v1:c0` | v1 | 0.9944 | PASS |
| `t18_mixed_contract.pdf` | `HT-2026-0042` | 原生文本/表格 | 1、2 | `2:v1:c1`（表格块） | v1 | 0.9938 | PASS |
| `t18_mixed_contract.pdf` | `RASTERK2M7` | 栅格附件 OCR | 1 | `2:v1:c2` | v1 | 0.9810 | PASS |
| `t18_scanned_contract.pdf` | `SCANW2P6` | 整页 OCR | 1 | `3:v1:c0` | v1 | 0.9791 | PASS |

说明：`HT-2026-0042` 同时出现在页眉段和原生表格行，因此有两个精确命中。探针没有假定
“第一条精确命中就是表格”，而是选择**包含表格行标记（付款节点、验收后 30 日）的精确命中**
（`2:v1:c1`）做 provenance；该块 metadata `type=table`，正文保留了
`条款: 付款节点；内容: 验收后 30 日`。这不是失败，而是混合 PDF 的正常多块命中。

另外两项独立检查用于固定混合 PDF 的验收语义：原生表格 token 所在 Chroma 块的
metadata `type` 必须为 `table`；栅格附件 OCR 文本必须带有解析器追加的
`**图片识别文字**` 段标记。

### 7.3 入库与 OCR 证据

| 文件 | 文档状态 | 版本 | 片段数 | 任务 | Chroma 行 | 关键证据 |
| --- | --- | --- | --- | --- | --- | --- |
| PNG | done (1) | v1 ready | 1 | succeeded | `1:v1:c0` | 原生文本层为空；索引正文含 `PNGQ7X9K` |
| 混合 PDF | done (1) | v1 ready | 3 | succeeded | `2:v1:c1`、`2:v1:c2` | 原生文本含 `HT-2026-0042`、不含 `RASTERK2M7`；表格块 + OCR 图片块均入库 |
| 扫描 PDF | done (1) | v1 ready | 1 | succeeded | `3:v1:c0` | 原生文本为空；索引正文含 `SCANW2P6` |

每个文档的上传源文件 SHA-256 与 fixture 一致；Chroma 正文与 API 正文逐字相等；
`chunk_id` 均能在 active 版本集合中找到。

### 7.4 隔离核验

- `db_enterprise_qa`：23 个文档，运行前后一致；本探针未写入。
- `db_enterprise_qa_t18_ocr`：3 个文档、3 个版本、3 个任务。
- `server/chroma_db`、`server/uploads`：未写入（修改时间未变化）。
- `server/logs`：未写入（本探针日志固定到 `server/tests/.runtime/t18/logs`）。
- 端口 5000/5173 原有服务保持运行；探针使用临时端口，退出后关闭自己的 HTTP 服务与执行器。

## 8. Blockers 与说明

本轮没有阻塞项。以下是执行过程中确认的环境事实，供复跑参考：

1. **`server/.venv` 没有 PaddleOCR/PaddlePaddle**。探针通过追加隔离 OCR venv 的
   `site-packages` 解决，不安装、不修改 `server/.venv`。复跑时必须保证
   `%TEMP%\enterprise-ocr-probe`（或 `--ocr-venv` 指向的 venv）仍存在且包含
   `paddleocr`、`paddlepaddle`。
2. **首次 OCR 初始化需要几秒**。探针按顺序处理三个文档，PaddleOCR 引擎在第一个文档时
   初始化，后续复用；单文档等待超时默认 420 秒，足够覆盖 CPU OCR。
3. **混合 PDF 的 token 可能命中多个块**（页眉 + 表格）。探针会遍历所有精确命中，
   选择包含预期上下文的块做 provenance，而不是只看第一条。
4. **Ancient PDF 延后**：没有生成、没有运行；报告 `deferred` 字段保留该决定。

## 9. 复跑与清理

复跑（会重建测试库/目录）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t18_ocr_acceptance.py --reset
```

快速核对报告：

```powershell
$r = Get-Content server\tests\.runtime\t18\t18_report.json -Raw | ConvertFrom-Json
$r.summary
$r.checks | Where-Object { -not $_.pass }
```

只清理本轮资源（确认没有正在运行的 T18 探针）：

```sql
DROP DATABASE IF EXISTS db_enterprise_qa_t18_ocr;
```

```powershell
Remove-Item -Recurse -Force server\tests\.runtime\t18
```

不要删除 `db_enterprise_qa`、`server/chroma_db`、`server/uploads` 或 `server/logs`。

## 10. 变更文件

本轮只新增验收探针及其文档，不修改 OCR 服务或 Hermes/MCP 桥接：

| 文件 | 变更 |
| --- | --- |
| `server/tests/tools/t18_ocr_acceptance.py` | 新增：隔离 Web 上传 + 真实 OCR + 持久索引 + 检索 provenance 验收 |
| `docs/T18-OCR-验收记录.md` | 新增：本记录 |
| `server/tests/README.md` | 更新：登记 T18 工具、运行命令和清理项 |

未修改：`server/services/ocr_service.py`、`server/services/document_service.py`、
`server/services/image_service.py`、`server/integrations/`、Hermes/MCP 配置。
