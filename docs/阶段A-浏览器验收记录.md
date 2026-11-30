# 阶段 A 浏览器闭环验收记录

日期：2026-11-28（本机时间）
执行器：DeepSeek Harness / deepseek-flash
范围：只做 `docs/个人知识库优化与MCP接入规划.md` 的阶段 A 放行验收；不进入 T09 及后续任务。

## 1. 结论

阶段 A 的 **Web 浏览器闭环已通过**：真实启动 Flask（单进程 + 唯一索引执行器）和 Vite 前端，用 Microsoft Edge headless（Playwright）完成登录 → 上传 → 持久化排队 → 停服 → 重启恢复 → 检索原文 → 引用问答 → 无答案拒答 → 重建索引 → 删除 → 空文件失败反馈。浏览器侧 11 个步骤全部通过，`pageerror=0`、控制台 error=0。

同时复跑 T08 停机备份/恢复隔离演练：6 pass / 0 fail。

> 在 T09～T11 集成代码合并后，本浏览器验收脚本又完整复跑一次，结果仍为 11/11、pageerror=0；最终报告已覆盖为最新运行结果。

## 2. 隔离边界

| 项目 | 实际值 |
| --- | --- |
| MySQL 库 | `db_enterprise_qa_phasea` |
| Chroma | `server/tests/.runtime/phasea/chroma` |
| 上传目录 | `server/tests/.runtime/phasea/uploads` |
| 后端 | `127.0.0.1:5000`（仅本次验收进程） |
| 前端 | `127.0.0.1:5173`（Vite dev server） |
| 资料 | `server/tests/fixtures/t01_reading_notes.txt`、`t01_empty.txt`（均为合成内容） |
| 账号 | `phasea_admin`，只存在于隔离库，口令为验收临时值 |
| 模型 | 本机 Ollama `qwen3:8b`、`qwen3-embedding:4b`，rerank 使用本机缓存模型 |

未读写真实库 `db_enterprise_qa`、真实 `server/chroma_db`、真实 `server/uploads`；未读取或打印 `server/.env` 中的密钥。脚本启动前校验库名，`--reset` 只删除上述专用库和 `.runtime/phasea` 下的目录。

## 3. 复跑命令

在仓库根目录执行：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\phasea_browser_acceptance.py --reset
```

前置：本机 MySQL、Ollama 可用；Edge 已安装；`server/.venv` 已按 `pyproject.toml` 的 dev 组安装 Playwright（`cd server && uv sync`，验收使用 `playwright==1.65.2`，通过 `channel="msedge"` 复用系统 Edge，不下载浏览器）。脚本会占用 5000/5173；启动前发现端口被占用会直接拒绝，避免连到非验收服务。

备份/恢复演练在仓库根目录单独执行：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t08_backup_restore_probe.py --reset
```

## 4. 浏览器逐步骤结果

报告：`server/tests/.runtime/phasea/phasea_browser_report.json`；截图：`server/tests/.runtime/phasea/artifacts/01_login_admin.png` ～ `09_empty_file_failed.png`。

| # | 步骤 | 结果 | 实测证据 |
| --- | --- | --- | --- |
| 1 | 登录并进入管理后台 | 通过 | `/admin/home` |
| 2 | 浏览器上传 `t01_reading_notes.txt` 后进入持久化排队 | 通过 | UI 显示“排队中”；数据库任务 `queued` |
| 3 | 停服后 queued 任务仍存在 | 通过 | 停止 Flask 后任务仍为 `queued` |
| 4 | 以执行器开启重启后恢复任务并完成索引 | 通过 | 任务 `succeeded`，文档 `status=1`，有 active 版本 |
| 5 | 刷新页面看到“已向量化” | 通过 | 文档列表状态与数据库一致 |
| 6 | 检索原文页展示真实片段和稳定 chunk_id | 通过 | 命中 `t01_reading_notes.txt`，原文含“25 分钟”“5 分钟”，页面显示 `chunk_id` |
| 7 | 问答返回原文事实、来源和后端校验的引用 | 通过 | 回答含“25 分钟专注和 5 分钟休息”；1 条来源被标为“答案引用”，引用链接 1 个，重排分数 0.999；HTML 中无 `<script>` |
| 8 | 无答案问题明确拒答且不挂来源 | 通过 | 回答“知识库中暂未找到相关内容”，来源数 0 |
| 9 | 重建索引产生新版本并成功 | 通过 | 新任务 `#2 succeeded`；版本 v1=`retired`，v2=`ready` |
| 10 | 删除文档并清理索引记录 | 通过 | UI 行消失，数据库无该文档 |
| 11 | 空文件失败反馈可见、原因可读且可删除 | 通过 | 文档与任务均为“失败”；任务 `attempts=3/3`，错误“文件内容为空：未读取到可入库内容（已达到最大尝试次数 3，请手工重试）” |

浏览器页面未出现未捕获异常或控制台 error。

## 5. 备份恢复演练

`t08_backup_restore_probe.py --reset` 实际结果：6 pass / 0 fail。

- 备份：2 篇合成文档、4 条向量片段、MySQL dump、uploads 2 个文件、Chroma 5 个文件。
- 恢复：清库/清目录模拟故障后按 `kb_backup.py restore` 恢复。
- 一致性：文档/版本记录一致；向量与关键词检索 chunk_id、分数一致；uploads、Chroma 文件摘要一致。

该演练使用 T08 独立隔离库 `db_enterprise_qa_t08` 和固定 8 维合成向量，**不是**对本次浏览器库的在线备份；阶段 A 的备份结论仅覆盖停机一致性演练本身。

## 6. 本次修复/改动

| 文件 | 改动 | 原因 |
| --- | --- | --- |
| `server/config.py` | 新增 `APP_PORT`、`UPLOAD_DIR` 环境变量支持 | 让真实进程可把上传目录和端口切到隔离位置；默认值不变 |
| `server/app.py` | 监听端口改用 `Config.APP_PORT` | 同上 |
| `server/tests/tools/phasea_browser_acceptance.py` | 新增阶段 A 浏览器验收脚本 | 可复跑真实前端闭环；自动清理遗留 Vite/node 进程树 |

验收过程中发现并修复的是**验收工具自身**的问题（Element Plus 对话框有两个“关闭”按钮、任务弹窗异步加载、Vite 子进程退出后 node 仍占用日志/端口），不是业务阻塞问题；业务侧未发现需要修改的正常流程缺陷。

## 7. 实测限制与未覆盖项

- 使用 Edge headless + Playwright，不等同于用户手工在可见浏览器操作；截图和 DOM 断言已留存。
- 本轮的合成资料只有文本 TXT 和空文件；**未验证真实图片、扫描 PDF、视觉模型**。文本 PDF/DOCX/CSV 的解析与边界已由 T01/T03 离线检查覆盖，但不能替代真实图片验收。
- 问答依赖本机弱模型 `qwen3:8b`；本轮固定问题一次通过，不代表所有问法稳定。无答案拒答只测了 1 个问题。
- 空文件失败会按 T05 的自动重试策略尝试 3 次后才落为 `failed`（页面显示 `尝试 3/3`）。这是现有持久任务策略的实测行为，不是本次修改；会延迟失败提示，但不会产生错误索引。
- 备份恢复是 T08 的独立隔离演练，未对本次浏览器运行的库执行在线备份；正式使用前仍需按 `docs/停机备份与恢复.md` 做一次真实停机演练。
- 未执行微信/Hermes 联调；未执行 MCP 工具验收（属于后续 T09/T10/T11/T12）。
- 未提交 git；未访问密钥内容；未读写真实知识库、真实索引或真实上传资料。
