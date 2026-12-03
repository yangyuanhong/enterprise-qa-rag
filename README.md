# EnterpriseQABase 个人知识库问答系统

基于 Flask + Vue 3 的个人知识库 RAG 问答系统。上传读书笔记、学习资料、工作文档和生活记录后，系统自动解析、切分并写入向量库；提问时检索相关原文，由本地大模型依据原文生成带引用来源的回答，资料中没有依据时明确说明。问答、向量化和重排默认在本机运行，数据不出内网；识图默认也走本地 Ollama，语音识别/合成与微信生图需另行配置外部服务。管理员也可以把问答模型切换到 OpenAI 兼容中转站，此时当前问题和检索到的原文会发送到第三方，见“使用 OpenAI 兼容中转站”。

核心目标不是「接一个大模型」，而是**在本地弱模型上把回答的可信度做出来**：先检索再生成、混合召回、重排过滤、没资料就说没找到。过程中踩到的 16 类真实问题记录在 [docs/面试案例.md](docs/面试案例.md)。

## 微信 AI 好友部署（仅供学习使用）

**[打开 WeChatAgent 与 DSH 部署手册](docs/WeChatAgent与DSH部署手册.md)**

**[在线观看微信 AI 好友演示](https://github.com/yangyuanhong/enterprise-qa-rag/issues/1#issue-6777015098)**

手册涵盖微信小号桥接、本项目后端接入、女娲人格卡，以及豆包语音复刻与合成。WeChatAgent/DSH 路径只处理已授权私聊的显式前缀；Hermes 路径的自动探测/摘要见 [T12 说明](docs/T12-Hermes联调配置与复跑说明.md)。只做 `查知识库` 不需要 T22–T29（但需已启用 T09 集成接口）；偏好需 T22，生图另需 T27→T28→T29，完整功能按 T22→T27→T28→T29 执行，全新库用 `server/sql/init.sql`。

## 处理流程

```mermaid
flowchart LR
    subgraph 入库
        A[上传文档] --> B[统一转 Markdown]
        B --> C[按章节 / 表格 / 图片切分]
        C --> D[图片交视觉模型<br/>转文字描述]
        D --> E[分批嵌入<br/>64 条一批 + 重试]
        E --> F[(Chroma)]
    end
    subgraph 问答
        Q[用户提问] --> R1[向量检索<br/>召回 20 条]
        Q --> R2[专有名词<br/>原文匹配]
        R1 --> S[rerank 重排<br/>sigmoid 归一]
        R2 --> S
        F --> R1
        F --> R2
        S --> T[前 4 条作参考资料]
        T --> U[LangChain Agent]
        U -->|资料不足| V[search_knowledge_base<br/>换词重查]
        V --> S
        U --> W[SSE 流式回答<br/>+ 引用来源]
    end
```

入库走后台单线程队列，前端轮询进度；问答走 SSE 流式输出。两条链路互不阻塞。

## 功能

- 文档入库：支持 txt / md / pdf / docx / csv 及 png / jpg / jpeg，统一转成 Markdown 后按章节、表格、图片分别切分；图片/扫描件可走 OCR
- 个人资料问答：覆盖学习、工作和生活资料，只依据原文回答；资料无依据时明确拒答，不把无关片段当依据
- 图片识别：用视觉模型把文档中的图片转成文字描述，图片内容也能被检索到
- 混合检索：向量检索 + 专有名词关键词检索召回，bge-reranker 重排序后过滤低分片段
- RAG Agent：基于 LangChain 1.x `create_agent`，先预检索再回答，资料不足时模型可调用检索工具换关键词重查
- 流式问答：SSE 流式输出，支持多会话、历史记录、引用来源展示
- 语音消息（T21）：浏览器录音提问（getUserMedia + MediaRecorder），DeepSeek ASR 转写后走既有 RAG 问答，助手回答可选 Edge TTS 语音回复；两侧语音气泡随会话历史持久化。需配置 `DEEPSEEK_API_KEY` 和 ffmpeg，详见 [docs/T21-语音消息-验证记录.md](docs/T21-语音消息-验证记录.md)
- 后台任务：文档解析与向量化由 MySQL 持久任务表 + 单执行器执行，支持重启恢复、租约/执行代次、自动重试和 Web 进度查询
- 后台管理：数据概览（ECharts 图表）、用户管理、知识库管理、文档管理、模型服务
- 模型服务：管理员可在本地 Ollama 与 OpenAI 兼容中转站之间切换问答模型，保存前测试连接和工具调用
- 权限控制：JWT 认证，区分管理员（admin）和普通用户（user）

## 近期优化

- **Web 整体样式**：登录、问答、检索与后台统一为中性灰底加单一蓝色强调的设计系统，统一字体、间距、圆角、阴影和 Element Plus 主题变量；后台表格、表单、图表重新排版，窄屏侧栏改为抽屉。
- **4K / 超宽屏**：管理后台内容区上限 `2400px`，问答与检索列保持可读宽度；留白、侧栏和图表高度用 `clamp()` 自适应，4K 下表格和图表随宽度展开而不横跨整屏。
- **路由兼容**：全局前置守卫把带尾部斜杠的路径规范化为无斜杠形式（保留 query/hash，使用 `replace`），修复 `/admin/model-settings/` 等地址的侧栏高亮和重复导航问题。
- **语音消息交互**：助手语音支持拖动进度（原生 range，可键盘操作）；用户语音转写默认收起，可通过省略号或右键菜单手动展开/收起，转写中与失败分别显示真实状态，不伪造重试。
- **DeepSeek 模型预设**：Web“模型服务”的 OpenAI 兼容表单增加“DeepSeek 官方”预设，固定 `https://api.deepseek.com/v1`，模型只列 `deepseek-flash` / `deepseek-v4-pro`；更换 API 地址会清空旧 Key，测试连接只校验表单、不切换线上模型。
- **Hermes 模型保存测试与网关重载**：后台“模型服务”新增“Hermes（微信）”页签，只改隔离的 `wechat-online` profile；保存为原子 YAML 写入且不自动重载，测试连接用合成请求直连 `api.deepseek.com`、不发送知识库内容；重载是独立确认操作，只应用已保存模型，并同时展示保存值和实际运行模型（无法确认时显示未知）。
- **微信语音（Hermes + 豆包 3.0）**：Hermes 网关后台 ASR 转写，桥接只取文本，音频路径不写入知识库、不发给后端，并关闭独立转写回显；豆包 3.0 TTS 通过 `POST /v1/audio/speech` 供 WeChatAgent 调用，只接受回环 + 独立本地 Bearer，豆包 Key 仅在 Flask 环境。支持 MP3/WAV，单次上限 500 字，文本、响应和错误体均有界。
- **微信 AI 好友（WeChatAgent/DSH）**：仅已授权私聊的显式前缀 `查知识库`、个人信息、生图/图生图/结果查询生效；群聊、未授权、assistant 和未映射会话保持原路径。偏好存 MySQL `t_wechat_preference`，生图任务固定 AICodeWith 模型/尺寸，图生图只引用同凭据、账号和私聊的已完成任务官方 URL；偏好按安装/账号/发送者/会话 SHA-256 隔离，不保存聊天原文/附件/历史。自动发图优先原生 `/SendImgMsg`，仅提交前确定性失败才回退官方链接且至多一次，`生图结果` 保留手动查询。旧库按 T22→T27→T28→T29 迁移，详见 [部署手册](docs/WeChatAgent与DSH部署手册.md) 与 [DSH 集成说明](server/integrations/wechat_dsh/README.md)。
- **最近上传文档意图识别与本地摘要（Hermes 路径）**：同一聊天内按规则和本地模型把“最近文件”问题分为身份/状态、概览、具体内容、歧义等类型，并支持身份与内容同时提问；身份/状态只读本会话上传映射和文档元数据，概览走本地摘要，内容限定到该文档。`/api/integration/summarize` 只使用本地 Ollama 和最多 8 段、每段 400 字的原文片段，先过滤目录/标题等非正文，资源忙或失败时返回明确状态，不调用云端模型。
- **有条件自动查库（Hermes 路径）**：普通事实问题在未点名知识库或文档时最多做一次有界本地探测；问候、闲聊、创作、上传状态、偏好命令和操作类问题不探测。共享 GPU 租约忙时直接跳过，只有命中可靠正文证据才本地回复；未命中或繁忙时只把原问题交给在线模型，不附带本地片段、编号或历史。
- **个人问题本地优先（Hermes 路径）**：`我的项目经历`、`我做过哪些项目`、`我的学历是什么` 等第一人称问题只走本地授权检索（优先本会话最近文档，其次配置的 `kb_id`），直接回复原文摘录，不调用在线模型；无结果或服务故障只返回本地固定提示，在线 profile 仍不注册 MCP。

## 技术栈

| 层 | 技术 |
| --- | --- |
| 前端 | Vue 3、TypeScript、Vite、Element Plus、Pinia、Vue Router、ECharts、marked |
| 后端 | Python 3.12、Flask、waitress（单进程）、Flask-SQLAlchemy、PyJWT |
| 数据库 | MySQL（业务数据）、Chroma（向量数据） |
| AI | LangChain 1.x、Ollama（qwen3:8b / qwen3-embedding:4b / qwen3-vl:8b-instruct）、fastembed（bge-reranker-v2-m3-int8）；可选 OpenAI 兼容中转站（仅问答模型） |
| 文档解析 | pymupdf4llm、python-docx、firecrawl-anydoc |

## 目录结构

```
EnterpriseQABase/
├── client/                 # 前端（Vue 3 + Vite）
│   └── src/
│       ├── api/            # 接口封装（axios）
│       ├── components/     # 消息、图表、用户菜单等组件
│       ├── layouts/        # 后台布局
│       ├── router/         # 路由与登录守卫
│       ├── stores/         # Pinia 状态
│       ├── utils/sse.ts    # SSE 流式解析
│       └── views/          # 登录、问答、后台管理页面
├── server/                 # 后端（Flask）
│   ├── api/                # 接口层，每个模块一个蓝图
│   ├── models/             # SQLAlchemy 模型
│   ├── services/           # 业务逻辑：Agent、文档处理、向量库、rerank、识图、统计
│   ├── utils/              # 文本切分、权限装饰器、统一响应
│   ├── integrations/       # MCP stdio、WeChatAgent DSH 与微信桥接适配
│   ├── scripts/            # 模型检查、相似度阈值测定、备份等脚本
│   ├── tests/              # 离线检查、合成资料、固定题集与隔离联调脚本
│   ├── sql/init.sql        # 数据库初始化脚本（含测试数据）
│   ├── data/samples/       # 示例文档
│   ├── config.py           # 配置（读取 .env）
│   └── app.py              # 应用入口
└── docs/                   # 验证记录、部署手册与面试案例
```

## 环境要求

- Python 3.12+，[uv](https://docs.astral.sh/uv/)
- Node.js 20+
- MySQL 8+
- [Ollama](https://ollama.com/)，建议有 GPU（识图和问答模型对显存要求较高）
- 语音消息/微信 TTS 另需 ffmpeg/ffprobe；微信 AI 好友另需 WeChatAgent 0.4.6、匹配微信 4.2.0.12 和 DSH 桌面程序，见部署手册

## 快速开始

### 1. 准备模型

```bash
ollama pull qwen3:8b
ollama pull qwen3-embedding:4b
ollama pull qwen3-vl:8b-instruct   # 可选，不需要识图时可不拉取，并把 VISION_MODEL 置空
```

rerank 模型由 fastembed 首次使用时自动从 Hugging Face 下载到 `server/models_cache/`。

#### 按客户电脑选择模型

部署人员在客户的 Windows 电脑上双击项目根目录的 `install-models.cmd`。向导会显示 CPU 核数、内存、NVIDIA 显存和 Ollama 模型盘的剩余空间，并推荐问答模型。客户没有指定模型时，回车使用推荐档。有明确需求时，可选其他档或输入已注册的自定义模型标签。仅查看建议时可运行 `install-models.cmd -ReportOnly`。

先安装并启动 Ollama。向导会复用已安装的模型，征得确认后才下载缺少的模型，并在保存前检查模型能力。无代理时可以先导入交付包中的模型，再打开向导保存设置。已有部署会保留向量模型和独立的追问改写设置。修改后重启后端。

建议用客户的一份文档实际验证上传、入库、问答和原文引用。若现场等待时间偏长，可在向导里改选轻一档后复测。验证通过后，把知识库网页或桌面入口交给客户日常使用。

在客户电脑的 Ollama 上执行 `ollama pull <模型名:标签>`，然后修改 `server/.env` 中的模型配置。模型名接受 Ollama 上实际安装的任意标签，也支持通过 `ollama create` 注册的自定义名称。

| 配置 | 用途 |
| --- | --- |
| `OLLAMA_BASE_URL` | Ollama 服务地址 |
| `LLM_MODEL` | 问答模型，需要支持工具调用 |
| `EMBEDDING_MODEL` | 文档和查询向量化模型 |
| `VISION_MODEL` | 图片理解模型，留空关闭图片识别 |
| `QUERY_REWRITE_MODEL` | 追问改写模型，留空复用问答模型，也可指定较小的模型 |
| `RERANK_MODEL` | FastEmbed 重排模型，留空关闭重排 |

问答可以从 `qwen3:4b`、`qwen3:8b` 起步，再按客户机器实测选择 `qwen3:14b` 或 `qwen3:32b` 等。以 [Ollama 官方标签列表](https://ollama.com/library/qwen3/tags) 为准。若客户提供 16B 或 24B 的自定义模型，注册后直接填写实际名称。选型时用客户常用的文档和问题试跑，记录响应时间和资源占用。模型量化、上下文长度，以及同时加载向量与视觉模型都会影响显存需求。

安装项目依赖后，在 `server/` 运行配置检查，通过后重启项目后端使设置生效。

```bash
uv run python scripts/check_models.py
```

在客户机器上加 `--smoke` 可实跑问答、追问改写所用的文本模型及向量模型，并显示耗时。检查期间可以另开终端运行 `ollama ps` 查看模型的 CPU/GPU 分配。识图只检查已安装及声明能力，长文档和真实问答仍用客户样本试跑。

更换问答或追问改写模型可以沿用现有向量索引。更换向量模型时，应使用新的 Chroma 集合并为全部文档重新建索引，再用固定题集复测召回和阈值。不同向量模型即使维度相同，向量空间也可能不同。

#### 客户机器无代理时部署

1. 在能访问模型仓库的交付机按客户硬件选好模型并执行 `ollama pull`。将 Ollama 模型目录中的 `manifests` 和 `blobs` 一起拷入交付包。Windows 默认目录是 `%USERPROFILE%\.ollama\models`，也可用 `OLLAMA_MODELS` 指定目录。客户现场安装 Ollama 后，退出 Ollama、把两部分合并到客户的模型目录，再启动 Ollama，用 `ollama list` 确认标签。自定义 GGUF 可连同 Modelfile 交付，通过 `ollama create` 注册。客户机的 `OLLAMA_BASE_URL` 可指向本机或已有模型的内网 Ollama。
2. 重排可预置或关闭。预置时，在交付机先跑一次启用重排的检索，再打包 `MODEL_CACHE_DIR` 指定的整个缓存目录。若目录包含符号链接，打包时保留相对链接，或将链接目标复制为实际文件。在客户的 `server/.env` 设置 `RERANK_LOCAL_ONLY=1`，并配置缓存路径。手头没有缓存时可将 `RERANK_MODEL` 留空，继续使用向量与关键词检索。
3. 若依赖源也不可达，提前准备客户系统及架构对应的 Ollama、MySQL、Python 安装包。后端在同平台交付机按当前锁文件预热 uv 缓存和 Python 运行时，拷贝缓存后在客户机用 `uv sync --locked --offline` 安装。前端可直接交付 `npm run build` 生成的 `client/dist`，由静态站点托管并把 `/api` 转发到后端，客户机无需下载前端构建依赖。
4. 在客户机的 `server/` 目录执行 `uv run --locked --offline python scripts/check_models.py --smoke`。启用本地重排模式时，检查也会实跑缓存中的重排模型。用客户样本验收一次上传和问答后再交付。

#### 使用 OpenAI 兼容中转站

管理员打开「模型服务」，选择「OpenAI 兼容 API」，填写服务商提供的 HTTPS API Base URL（通常以 `/v1` 结尾）、模型 ID 和 API Key。先测试连接及工具调用，再保存。新发起的 Web 问答和 MCP `knowledge_ask` 会立即采用新设置，也可在同一页面切回本地 Ollama。线上问答会发送当前问题和检索到的原文。文档向量化、识图和追问改写仍由本地配置处理。

API Key 加密保存在服务端的 `server/model-provider.enc`。首次启用前设置至少 32 字符的随机 `MODEL_SETTINGS_SECRET`。**开发环境未单独设置时会回退用 `JWT_SECRET` 派生加密密钥；生产环境保存中转站配置时必须单独设置 `MODEL_SETTINGS_SECRET`，不能依赖回退。之后轮换 `JWT_SECRET` 会导致已有配置无法解密，需要重新填写。** 换机时需保留加密文件及对应密钥，或重新在后台配置。

### 2. 初始化数据库

首次部署到空库时执行下面的初始化命令。已有知识库升级时，先停服务和备份，再按文件名顺序应用 `server/sql/migrations/` 中尚未执行的 `*_up.sql`；核心链路涉及 T04b/T05/T09/T13，微信 AI 好友另需 T22→T27→T28→T29（见部署手册）。升级到索引版本功能时，按 [T04b 迁移说明](docs/T04b-验证记录.md) 回填现有 Chroma 索引。遇到 `t_index_task` 不存在时，说明迁移未执行完整。

```bash
mysql -uroot -p < server/sql/init.sql
```

脚本会创建 `db_enterprise_qa` 库和测试数据。注意它会先删除同名表，重复执行会清空已有数据。

### 3. 启动后端

把 `server/.env.example` 复制为 `server/.env` 并按需修改（配置项见下文），然后：

```bash
cd server
uv sync
uv run python app.py
```

服务监听 `http://127.0.0.1:5000`，可访问 `/api/health` 检查是否启动成功。

T05 起后端必须**单进程**运行，`app.py` 已关闭 debug reloader；已有数据库在启动新代码前先完成上一节的迁移（至少包含 `server/sql/migrations/20261201_t05_index_tasks_up.sql`）。完整说明见下文“持久化任务与重启恢复（T05）”。

### 4. 启动前端

```bash
cd client
npm install
npm run dev
```

访问 `http://localhost:5173`。开发环境下 Vite 会把 `/api` 请求代理到后端。

### 5. 向量化示例文档

`init.sql` 预置的 4 份示例文档状态为“排队中”，尚未写入向量库。用管理员账号登录后，进入“文档管理”，对这些文档点击“重建索引”即可；这些旧数据没有持久任务，T05 仍允许手工重建，成功后可在“任务”弹窗查看尝试次数、代次和失败原因。

## 本地验证基线（T01）

T01 固定了后续模型验收使用的合成资料、问题集、环境版本和验证脚本；完整记录、逐题结果和未核实项见 [docs/T01-验证基线.md](docs/T01-验证基线.md)。

- 固定资料：`server/tests/fixtures/` 下的 TXT、Markdown、带表格 DOCX、文本 PDF、CSV，以及空文件和损坏 PDF。全部为合成内容，不含真实敏感信息。
- 固定题集：`server/tests/fixtures/t01_questions.json`，共 14 题，其中 10 题给出预期文件与原文锚点，4 题给出无答案判定理由。
- 离线检查不连接 MySQL、Chroma、Ollama，也不访问网络；隔离联调只使用专用测试库和 `server/tests/.runtime/` 下的索引/上传目录。

不依赖模型的离线检查（在 `server/` 下执行）：

```bash
uv run python -m unittest discover -s tests -p "test_t01_*.py" -v
```

隔离测试库/索引的上传与问答基线（在仓库根目录执行）。脚本会拒绝使用非测试库，`--reset` 只删除专用测试库 `db_enterprise_qa_t01` 和 `server/tests/.runtime/` 下的索引/上传目录：

```bash
server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset
server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset --qa
# 只跑部分题目：
server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset --qa --questions q01,q05,q11
```

报告默认写入 `server/tests/.runtime/t01_report.json`。该脚本通过 Flask 测试客户端调用登录、上传、后台任务和 SSE 问答接口，不等同于真实浏览器联调；T01 当次未进行微信/MCP 接入，当前相关能力见 T09–T29 与部署手册。

另有真实 HTTP 冒烟脚本，在临时端口验证 health、登录、profile 和文档列表（需先执行一次 `--reset`）：

```bash
server/.venv/Scripts/python.exe server/tests/tools/t01_http_smoke.py
```

本次结果 4/4 通过（临时端口）；没有启动 `app.py` 默认的 5000 端口或前端。

T01 实测环境：Windows 11、Python 3.12.11、uv 0.12.9、Node.js 25.9.0、MySQL 26.7.0、Ollama 0.40.19；模型为 `qwen3:8b`（8.2B，Q4_K_M，digest `500a1f06…`）、`qwen3-embedding:4b`（4.0B，Q4_K_M，digest `df5bd2e3…`），rerank 为 `BAAI/bge-reranker-v2-m3-int8`（fastembed 0.9.0，本地缓存 revision `6f5ff652…`）。T01 基线当时上传 7/7 符合预期；问答 14 题中 12 题通过，q07/q08 因 PDF 日期/预算片段未被召回、模型改用 CSV 数据编造而失败。T02 修改后的复跑结果见 [docs/T02-验证记录.md](docs/T02-验证记录.md)，T01 原始结果仍保留在基线文档中。

## 个人知识库与切分配置（T02）

T02 把问答范围从企业制度扩展为用户自己的学习、工作和生活资料，并把正文/表格切分参数改为可配置；完整验证结果见 [docs/T02-验证记录.md](docs/T02-验证记录.md)。

问答行为（`server/services/agent_service.py`）：

- 只依据检索到的原文回答；资料必须直接支持问题，无关片段不得当作依据。
- 不得把一个文档里的日期、金额、人名或结论套用到另一个文档或对象上。
- 检索后仍无依据时，明确回答“知识库中暂未找到相关内容”并说明缺少哪方面资料，不用模型自身知识补答。

切分规则（`server/utils/text_splitter.py`）：

- 正文按 `CHUNK_SIZE` 个字符递归切分，相邻片段重叠 `CHUNK_OVERLAP` 个字符；要求 `0 <= CHUNK_OVERLAP < CHUNK_SIZE`。
- 不超过 `TABLE_SMALL_ROWS` 行的小表整表作为一个片段；更大的表按行打包，每块表体不超过 `TABLE_CHUNK_SIZE` 个字符（单行超长时该行单独成块），相邻块重复上一块末尾的行，累计不超过 `TABLE_CHUNK_OVERLAP` 个字符；要求 `0 <= TABLE_CHUNK_OVERLAP < TABLE_CHUNK_SIZE`。
- 每个片段保留“文件名 > 章节 > 小节”的标题路径；表格片段额外记录 `row_start` / `row_end`。
- 默认值 `500 / 50 / 500 / 0 / 5` 与 T02 之前写死的切分结果一致。配置在 `create_app()` 启动时校验，长度或重叠非法会直接抛 `ValueError`，不会静默退回默认值。

离线验证（不连接 MySQL/Chroma/Ollama，在 `server/` 下执行）：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_t02_splitter -v
# 同时回归 T01：
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_t0*.py" -v
```

## 文件与图片处理边界（T03）

T03 约束解析器导出的图片和上传文件处理边界；完整验证记录见 [docs/T03-验证记录.md](docs/T03-验证记录.md)。

- 图片只处理当前文档导出目录 `uploads/images/<doc_id>/` 内的文件；Markdown 中的目录外路径、URL/UNC 网络位置和符号链接逃逸一律跳过，不读取、不删除，也不阻塞后续入库。
- 视觉模型只接收通过真实路径和类型/大小/空/损坏检查的图片；装饰性小图只在导出目录内删除，原始上传文件始终保留。
- 上传和入库使用统一反馈：类型不支持、超过大小限制、内容为空、文件损坏分别给出明确原因；后台状态仍为 `0 排队中 / 1 已完成 / 2 失败 / 3 处理中`。

离线边界检查（在 `server/` 下执行，使用临时合成文件，不访问网络或真实上传目录）：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_t03_image_boundary -v
# T01/T02/T03 一起回归：
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_t0*.py" -v
```

## 持久化任务与重启恢复（T05）

T05 把原来的进程内线程池改成 **MySQL 任务表 + 单执行器**，不引入 Redis/Celery。完整实现、迁移和验收记录见 [docs/T05-验证记录.md](docs/T05-验证记录.md)。

- 上传/重建只做原子入队，立即返回任务 ID；唯一执行器按 `queued` / 过期 `running` 领取任务。
- 同一文档由 `t_index_task(doc_id, active_slot)` 唯一键保证最多一个未完成任务；排队数受 `INDEX_TASK_QUEUE_CAPACITY` 限制。
- 每次领取生成新的执行代次并写租约；心跳续租。租约过期后新代次可接管，旧代次在进度更新、Chroma 写入前和发布前都会被拒绝。
- 发布守卫与 `active_version_id` 切换在同一个 MySQL 事务中提交；旧执行者即使写完 Chroma，也不能把结果发布成有效索引。
- 失败会按 `INDEX_TASK_MAX_ATTEMPTS` 自动重试；达到上限后任务 `failed` 并保留原因，Web 的“任务”弹窗可人工重试（创建新任务，尝试次数从 0 开始）。
- 重启时 queued 任务保留，running 任务重新排队；停机/启动时清理死进程留下的非 active 候选版本。

部署约束：

- **只运行一个业务进程**：`uv run python app.py`（或 `python app.py`）。执行器启动时会用 MySQL `GET_LOCK` 加单执行器锁，第二个进程会拒绝启动执行器。
- `app.py` 已关闭 Werkzeug debug reloader（reloader 会再起一个进程，形成两个执行器）。不要用 gunicorn 多 worker 或 `flask run` 启动后台执行；需要多进程时必须重新设计执行器。
- 现有库升级顺序：停服 → 备份 MySQL/Chroma/上传文件 → 执行 `server/sql/migrations/20261201_t05_index_tasks_up.sql` → 部署新代码 → 启动单进程。SQL 只新增 `t_index_task`，不动文档和向量。
- 部署 T09/T11 前，已有库还需执行 `server/sql/migrations/20261204_t09_integration_up.sql`（只新增集成暂存/幂等两张表，不动文档、版本、任务和会话数据）。
- 回退顺序：停服确认没有执行器 → 备份 → 执行 `20261201_t05_index_tasks_down.sql` → 部署旧代码。回退会丢失任务进度/尝试记录；已成功的 active 索引仍有效，非 active 候选版本按 T04b 的有效版本过滤隐藏。

隔离验证（只使用专用库 `db_enterprise_qa_t05` / `db_enterprise_qa_t05_*` 和 `server/tests/.runtime/t05/`，不会迁移真实库）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t05_task_probe.py --reset
server\.venv\Scripts\python.exe server\tests\tools\t05_migration_ddl_probe.py --reset
```

清理隔离环境（确认没有探针在运行）：

```sql
DROP DATABASE IF EXISTS db_enterprise_qa_t05;
DROP DATABASE IF EXISTS db_enterprise_qa_t05_migration;
DROP DATABASE IF EXISTS db_enterprise_qa_t05_init;
```

再删除 `server/tests/.runtime/t05/`。不要删除真实 `db_enterprise_qa`、`server/chroma_db`、`server/uploads`。

## 统一检索与原文入口（T06）

T06 把聊天问答里的检索逻辑抽到 `server/services/retrieval_service.py`，Web 检索 API、聊天 Agent 和未来的 MCP 共用同一个入口。完整验收记录见 [docs/T06-验证记录.md](docs/T06-验证记录.md)。

- 登录用户可在前端“检索原文”页（`/search`）或 `POST /api/search` 直接查看命中的真实片段，不经过大模型生成。
- 向量和关键词路径共用一次有效版本快照；知识库、文档过滤和 `ver_key` 过滤都在 Chroma 候选阶段执行，空有效集合/空文档集合直接返回空。
- 先按稳定 `chunk_id` 去重；排序完成、套用 `limit` 之前，再对完全相同的正文做精确去重。比较时去掉切片器添加的标题和章节前缀，正文仍区分大小写和空白。
- 精确正文重复时保留排序最靠前的片段作为代表，其稳定 `chunk_id` 不变；其余片段的 `chunk_id` 和归属写入 `duplicate_chunk_ids` / `duplicate_sources`。Web、MCP 和聊天引用都可继续追溯到被合并的授权来源。
- 每条结果返回 `chunk_id`、`doc_id`、`file_name`、`section`、`content`、`version`、`score`、`score_type`；页码只在解析器确实提供 `page` 时返回。没有精确重复时不会输出空的新字段，旧调用方读取方式不变。
- 关闭 rerank（`RERANK_MODEL` 为空）时仍执行编号/专有名词补召回：编号片段优先保留并排在向量-only 结果之前，用向量结果补足 `limit`。编号片段没有可比较的向量分数，`score=null`、`score_type=keyword`；向量结果标为 `vector`，启用 rerank 时标为 `rerank`。这些分数只表示检索排序方式，不是答案可信度。
- 聊天 SSE 的 `sources` 事件和数据库里的旧来源记录仍兼容；旧记录只有 `file_name/content/score` 时前端照常展示，新记录额外带 `chunk_id` 等字段，供后续 T07 使用。

检索 API 示例：

```bash
curl -X POST http://127.0.0.1:5000/api/search \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"query":"EQ-204 的负责人是谁？","kb_id":1,"doc_ids":[2],"limit":4}'
```

隔离验证（需先完成 T01 隔离上传）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t06_search_probe.py
server\.venv\Scripts\python.exe server\tests\tools\t06_search_probe.py --no-rerank
```

## 阶段 A 浏览器闭环（本机实测）

阶段 A 使用隔离 MySQL `db_enterprise_qa_phasea`、`server/tests/.runtime/phasea/` 下的 Chroma/上传目录和 T01 合成资料，真实启动 Flask + Vite，用 Microsoft Edge headless（Playwright `channel="msedge"`）完成：

登录 → 上传 → 持久化排队 → 停服 → 重启恢复 → 检索原文 → 引用问答 → 无答案拒答 → 重建索引 → 删除 → 空文件失败反馈。

复跑（需端口 5000/5173 空闲、Edge 已安装；脚本启动前会拒绝占用端口的非隔离服务）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\phasea_browser_acceptance.py --reset
# T08 停机备份/恢复独立演练
server\.venv\Scripts\python.exe server\tests\tools\t08_backup_restore_probe.py --reset
```

本次结果：浏览器 11/11 通过，`pageerror=0`、控制台 error=0；T08 备份恢复 6/6。逐项证据、实测限制（未验证真实图片/扫描 PDF、备份是独立演练等）见 [docs/阶段A-浏览器验收记录.md](docs/阶段A-浏览器验收记录.md)。

## 内部集成接口与 MCP（T09～T12）

Web、Hermes 微信桥接和知识库 MCP 共用 `5000` 后端的文档、任务、检索和问答接口。MCP 通过 stdio 提供工具并调用后端 API，索引由同一后端的任务执行器负责。

- T09：`/api/integration/*`，集成凭据只保存 token 的 SHA-256，绑定用户和允许知识库；上传、任务、文档、检索、chunk、可选问答均强制知识库范围。记录见 [docs/T09-验证记录.md](docs/T09-验证记录.md)。
- T10：`server/integrations/mcp_server.py`，基于本机 `mcp==2.3.0` 的 `MCPServer` stdio；工具 `kb_list`、`document_import`、`document_status`、`document_list`、`knowledge_search`、`chunk_get`、`knowledge_ask`。记录见 [docs/T10-验证记录.md](docs/T10-验证记录.md)。
- T11：同机可信收件目录（相对标识，服务端真实路径校验）和异机受控上传（upload_id）两种附件方式；稳定 `source+source_message_id` 幂等，文件哈希只提示不去重。记录见 [docs/T11-验证记录.md](docs/T11-验证记录.md)。
- 微信桥接支持附件入库、图片 OCR 合并回包、语音后台转写，以及同会话上传文档的状态查询和原文概览。本地回复与图片/PDF 索引通过资源租约协调执行。安装、配置与验收见 [Windows 联网安装手册](docs/Windows联网安装手册.md)，联调接口和工具契约见 [T12 联调说明](docs/T12-Hermes联调配置与复跑说明.md)。
- 微信已授权私聊的显式命令由 WeChatAgent DSH 插件本地处理：`查知识库` 检索并渲染原文、不调用在线模型，`保存个人信息` / `查看个人信息` / `忘记个人信息` 使用项目 MySQL 偏好；名字/回复语言/回复格式按安装/账号/发送者/会话 SHA-256 隔离，不保存聊天原文、附件或历史，普通无前缀消息仍走原路径。安装与回滚见 [T22 安装与验收](docs/T22-微信持久偏好-安装与验收.md)。
- 微信私有生图命令（`生图` / `图生图：任务 <编号>，<描述>`）只对已授权私聊生效，使用后端 `image` 权限和 AICodeWith 官方异步接口；服务端固定模型与尺寸，图生图仅接受同凭据、账号和私聊的已完成任务官方 URL。任务完成后优先通过原生 `/SendImgMsg` 自动发图并按 type-3/MD5/serverId 回执确认，只有提交前确定性失败才回退官方链接，至多一次；`生图结果` 保留手动查询。
- 旧库在 T22 之后依次执行 `20261210_t27_image_task_up.sql`、`20261211_t28_image_delivery_up.sql`、`20261212_t29_native_image_up.sql`，全新库用 `server/sql/init.sql`；接口、安装与回滚见 [WeChatAgent DSH 集成说明](server/integrations/wechat_dsh/README.md)。

隔离联调命令（合成资料，不接触真实库/索引）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe -m unittest tests.test_t09_integration -v
server\.venv\Scripts\python.exe server\tests\tools\t09_migration_ddl_probe.py --reset
server\.venv\Scripts\python.exe server\tests\tools\integration_e2e_probe.py --reset
```

本次实际结果：T09 13/13、T10 11/11、T11 9/9；T09 离线 21/21；集成表迁移 9/9。全部使用 `db_enterprise_qa_integration` 和 `server/tests/.runtime/integration/`。

## 登录限流、JWT 主动失效与模型密钥（T13）

T13 落实 [docs/后续优化清单.md](docs/后续优化清单.md) 第 3～5 项防御性优化；完整验证记录见 [docs/T13-安全加固-验证记录.md](docs/T13-安全加固-验证记录.md)。

- **登录限流**（第 3 项）：`api/auth.py` 的 `/login` 按账号和来源 IP 计数，`LOGIN_WINDOW_SECONDS` 窗口内连续失败达到 `LOGIN_MAX_FAILURES` 后锁定 `LOGIN_LOCKOUT_SECONDS`，锁定期间返回 429 并写日志；成功登录清空计数。实现见 `services/login_limiter.py`（仅内存，符合单进程部署边界，重启清零）。
- **JWT 主动失效**（第 4 项）：`t_user.token_version` 写入 JWT 的 `ver` 字段，`utils/decorators.py` 每次请求比对；修改密码、管理员重置密码或修改角色时 `token_version +1`，该用户所有旧 token 立即失效。
- **模型配置密钥**（第 5 项）：生产环境保存中转站配置时强制单独设置 `MODEL_SETTINGS_SECRET`，禁止回退 `JWT_SECRET`；旧版用 `JWT_SECRET` 派生密钥加密的 `server/model-provider.enc` 在首次读取时透明升级为独立密钥。`prepare_settings` 的 URL 校验、Key 保留与解密失败已补离线用例。

### 应执行的迁移（旧库升级）

已有知识库升级时，停服 → 备份 MySQL/Chroma/上传文件 → 执行下面这条迁移（只新增一列，不改数据、不强制重新登录）：

```bash
mysql -uroot -p db_enterprise_qa < server/sql/migrations/20261129_t13_security_hardening_up.sql
```

回滚（确认不再需要主动吊销后）：

```bash
mysql -uroot -p db_enterprise_qa < server/sql/migrations/20261129_t13_security_hardening_down.sql
```

全新库用 `server/sql/init.sql` 初始化即可，`t_user` 已自带 `token_version`。迁移 SQL 的 up/down 与 `init.sql` 全新初始化可用隔离临时库验证（需本机 MySQL，运行后自动删除临时库）：

```powershell
$env:PYTHONIOENCODING='utf-8'
server\.venv\Scripts\python.exe server\tests\tools\t13_migration_ddl_probe.py --reset
```

### 模型配置密钥轮换（T13）

轮换 `MODEL_SETTINGS_SECRET` 的推荐顺序：

1. 停服并备份 `server/model-provider.enc`。
2. 用旧的 `MODEL_SETTINGS_SECRET` 启动一次（或先不轮换），进入「模型服务」确认能读取；然后把 `server/.env` 里的 `MODEL_SETTINGS_SECRET` 改为新值。
3. 用新密钥启动后，首次进入「模型服务」读取时，服务端会自动用新密钥重写 `server/model-provider.enc`（透明升级），随后把旧的 `.enc` 备份安全销毁。
4. 若同时轮换了 `JWT_SECRET` 且旧文件是用 `JWT_SECRET` 派生的密钥加密的，旧文件将无法解密，需重新填写中转站配置——因此 `JWT_SECRET` 与 `MODEL_SETTINGS_SECRET` 不要同时轮换。

离线检查（不连接 MySQL/Chroma/Ollama，SQLite + 临时文件）：

```powershell
cd server
.\.venv\Scripts\python.exe -m unittest tests.test_t13_security_hardening -v
```

## 测试账号

所有账号密码均为 `123456`：

| 账号 | 角色 | 说明 |
| --- | --- | --- |
| admin | 管理员 | 可进入后台管理 |
| zhangsan | 普通用户 | |
| lisi | 普通用户 | |
| wangwu | 普通用户 | 已禁用，无法登录 |

部署到正式环境前请修改密码和 `JWT_SECRET`。这些预置密码是 `123456`，而 `APP_ENV=production` 会拒绝默认口令登录；请在切换到生产模式前先在开发模式改好密码（或直接在 `init.sql` 中预置 PBKDF2 强密码），否则预置账号会无法登录。

## 配置说明

配置写在 `server/.env`，未配置的项使用 `server/config.py` 中的默认值。

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| DB_HOST / DB_PORT | 127.0.0.1 / 3306 | MySQL 地址 |
| DB_NAME | db_enterprise_qa | 数据库名 |
| DB_USER / DB_PASSWORD | root / 空 | 数据库账号 |
| APP_PORT | 5000 | Flask 监听端口 |
| APP_ENV | development | 设为 production 时启用安全启动校验 |
| DEBUG | 0 | 调试开关；production 必须为 0 |
| WEB_ORIGINS | 空 | Web 来源，逗号分隔；production 必须明确填写且禁止 `*` |
| UPLOAD_DIR | uploads | 上传根目录（相对 server/） |
| JWT_SECRET | dev-secret | JWT 签名密钥；production 要求至少 32 字符且不能是 dev-secret |
| JWT_EXPIRE_HOURS | 24 | token 有效期（小时） |
| LOGIN_MAX_FAILURES | 5 | 登录窗口内允许的连续失败次数，达到后短时锁定 |
| LOGIN_WINDOW_SECONDS | 900 | 登录失败计数窗口（秒），窗口外失败自动过期 |
| LOGIN_LOCKOUT_SECONDS | 300 | 登录失败锁定时长（秒），仅内存、单进程重启清零 |
| MODEL_SETTINGS_SECRET | 空 | 模型配置加密密钥，至少 32 字符；production 保存中转站配置时强制单独设置，禁止回退 JWT_SECRET |
| OLLAMA_BASE_URL | http://127.0.0.1:11434 | Ollama 地址 |
| LLM_MODEL | qwen3:8b | 问答模型 |
| EMBEDDING_MODEL | qwen3-embedding:4b | 嵌入模型 |
| VISION_MODEL | qwen3-vl:8b-instruct | 识图模型，留空则不识别图片 |
| CHROMA_DIR | chroma_db | 向量库目录（相对 server/） |
| CHROMA_COLLECTION | enterprise_kb | 向量库集合名 |
| CHUNK_SIZE / CHUNK_OVERLAP | 500 / 50 | 正文切分长度和重叠字符数，重叠必须小于长度 |
| TABLE_CHUNK_SIZE | 500 | 大表格每个片段允许的表体字符数 |
| TABLE_CHUNK_OVERLAP | 0 | 相邻大表片段重复上一块末尾的行字符数，必须小于 TABLE_CHUNK_SIZE |
| TABLE_SMALL_ROWS | 5 | 不超过该行数的小表整表作为一个片段 |
| TOP_K | 4 | 最终交给大模型的片段数 |
| SCORE_THRESHOLD | 0.45 | 向量相似度阈值，仅在未启用 rerank 时生效 |
| RERANK_MODEL | BAAI/bge-reranker-v2-m3-int8 | rerank 模型，留空则不启用 |
| RERANK_CANDIDATES | 20 | 向量检索召回的候选数 |
| RERANK_THRESHOLD | 0.3 | rerank 分数阈值（0~1） |
| KEYWORD_MAX_HITS | 3 | 专有名词命中片段数不超过该值时强制保留这些片段 |
| MODEL_CACHE_DIR | models_cache | rerank 模型缓存目录 |
| IMAGE_MIN_SIZE | 100 | 宽或高小于该像素的图片视为装饰，不识别 |
| INDEX_TASK_WORKER_ENABLED | 1 | 是否在本进程启动唯一任务执行器 |
| INDEX_TASK_QUEUE_CAPACITY | 100 | queued 任务上限；running 不占队列名额 |
| INDEX_TASK_MAX_ATTEMPTS | 3 | 单任务自动尝试上限，达到后需人工重试 |
| INDEX_TASK_LEASE_SECONDS | 120 | 任务租约秒数，过期后允许新代次接管 |
| INDEX_TASK_HEARTBEAT_SECONDS | 20 | 心跳间隔，必须小于租约 |
| INDEX_TASK_POLL_SECONDS | 1 | 执行器空闲轮询间隔 |
| INTEGRATION_ENABLED | 0 | 是否启用内部集成接口；启用时必须配置凭据文件 |
| INTEGRATION_CREDENTIALS_FILE | 空 | 集成凭据 JSON（只存 token SHA-256），相对 server/ |
| INTEGRATION_INBOX_DIR | 空 | 同机可信收件目录；留空则只允许 upload_id 导入 |
| INTEGRATION_UPLOAD_DIR | integration | 受控上传暂存目录（相对 UPLOAD_DIR） |
| INTEGRATION_MAX_PAGE_SIZE | 50 | 集成分页上限 |
| INTEGRATION_MAX_UPLOAD_BYTES | 20971520 | 集成单文件上限（字节） |

阈值和所用模型强相关，更换 embedding 或 rerank 模型后，建议用脚本重新测定：

```bash
cd server
uv run python scripts/eval_threshold.py --kb-id 1            # 测向量相似度，对应 SCORE_THRESHOLD
uv run python scripts/eval_threshold.py --kb-id 1 --rerank   # 测 rerank 分数，对应 RERANK_THRESHOLD
```

## 问答流程

1. 用户提问后，先用原问题做向量检索，同时用问题中的专有名词/编号做关键词检索；两条路径共用同一份有效版本快照
2. 启用 rerank 时，候选片段交给 rerank 模型重新打分并过滤；关闭 rerank 时，向量结果按 `SCORE_THRESHOLD` 过滤，编号片段强制保留并优先占位
3. 片段作为参考资料随问题交给 Agent；资料不够时，模型可调用 `search_knowledge_base` 工具换关键词再查
4. Agent 只依据直接相关的原文回答；资料没有依据或只有无关片段时明确说明，不把无关资料当依据
5. 回答通过 SSE 流式返回前端，问题、答案和引用来源保存到 MySQL

## 检索效果与评测

| 阶段 | 相关问题分数 | 无关问题分数 | 两组间隔 |
| --- | --- | --- | --- |
| 仅向量检索 | 0.46 ~ 0.75 | 0.21 ~ 0.41 | 0.05 |
| 加 rerank 后 | 大部分 0.94 以上 | 大部分低于 0.03 | 0.24 |

- **阈值标定**：`scripts/eval_threshold.py` 用两组问题（库里有答案 / 没有答案）分别统计检索最高分，阈值取在两组之间。当前 `SCORE_THRESHOLD=0.45`（相关问题最低 0.463，无关问题最高 0.412）。阈值和 embedding 模型强相关，所以做成配置项而不是写死在代码里。
- **端到端**：52 道合成题的隔离问答测试，逐题检查答案事实、来源证据和引用状态；本机 Ollama 实测 47 pass / 1 partial / 4 fail，引用 micro precision 0.9756（40/41），无答案题 0/8 挂引用。
- **Recall@K / MRR（隔离 52 题）**：默认策略 Recall@4=0.864、MRR=0.852；开启中文 BM25+RRF 后 Recall@4=1.000、MRR=0.977，但 BM25 路径对无答案题也会返回候选，默认仍关闭。复跑工具与逐题结果见 [T14 验证记录](docs/T14-后续优化-验证记录.md)。
- **尚未做**：用 LLM 给回答质量打主观分、在真实业务数据上复测；52 题规模仍有限，统计意义有限。

调参时容易踩的坑：评测集必须和当前入库数据对应。第一次测出的两组分数是重叠的，排查后发现「相关问题」里有 5 个的答案文档根本还没入库，它们实际上是无关问题。

## 关键设计取舍

| 环节 | 选择 | 代价 |
| --- | --- | --- |
| 模型部署 | 默认全部本地 Ollama，数据不出内网；可选 OpenAI 兼容中转站 | 8B 模型能力弱：会跳过检索、会编造出处，必须在工程上补；切到中转站后问题、历史和原文会发往第三方 |
| 召回策略 | 向量检索 + 专有名词原文匹配 | Chroma 正则是全量扫描，文档量大了要换 BM25 |
| 候选精排 | bge-reranker 交叉编码重排 | CPU 上 20 个候选约 1.9 秒 |
| 是否检索 | 由代码预检索，不让模型决定 | 每轮固定多一次检索开销 |
| 后台任务 | MySQL 持久任务表 + 单线程执行器，租约/代次防旧执行者发布 | 仍需单进程部署；多进程要另做执行器调度 |

三个与「可信度」直接相关的实现细节：

1. **预检索**：原本靠 Agent 自己决定要不要调检索工具，实测带 6 条历史时 4 次里有 1 次没调用，回答变成模型自己编。改成每轮先用原问题检索一次，结果作为参考资料一起交给模型；工具保留，资料不够时可以换词重查。
2. **没有资料时明确告知**：不检索到内容时，提示词明确告诉模型「知识库中没有相关内容」；有检索结果但都不能直接支持问题时，也要求说明没有依据，而不是把无关片段或模型自身知识当作答案。
3. **未找到就清空来源**：回答里出现兜底话术时，前端和数据库里的来源都置空，避免「说没找到却挂着来源」。

## 接口概览

业务接口前缀为 `/api`。`GET /api/health` 和 `POST /api/auth/login` 不需要登录；其余业务接口需要 `Authorization: Bearer <JWT>`。集成接口使用集成 token，本地 TTS 使用独立的回环 Bearer（见下文）。

| 模块 | 接口 | 权限 |
| --- | --- | --- |
| 认证 | `POST /auth/login` | 公开 |
| 认证 | `GET /auth/profile`、`PUT /auth/password` | 登录用户 |
| 问答 | `GET/POST /chat/sessions`、`DELETE /chat/sessions/<id>`、`GET /chat/sessions/<id>/messages`、`POST /chat/ask`（SSE） | 登录用户 |
| 语音 | `POST /voice/ask`（SSE）、`GET /voice/audio/<message_id>` | 登录用户 |
| 检索 | `POST /search`（返回真实片段、版本和分数类型） | 登录用户 |
| 知识库 | `GET /knowledge` | 登录用户 |
| 知识库 | `POST /knowledge`、`PUT/DELETE /knowledge/<id>` | 管理员 |
| 文档 | `GET /documents`、`POST /documents/upload`、`POST /documents/<id>/reindex`、`DELETE /documents/<id>` | 管理员 |
| 图片 | `GET /images/<doc_id>/<filename>` | 登录用户 |
| 任务 | `GET /index-tasks`、`GET /index-tasks/<id>`、`POST /index-tasks/<id>/retry` | 管理员 |
| 用户 | `GET/POST /users`、`PUT/DELETE /users/<id>`、`PUT /users/<id>/reset-password` | 管理员 |
| 模型服务 | `GET/PUT /model-settings`、`POST /model-settings/test` | 管理员 |
| 统计 | `GET /stats/overview`、`/stats/trend`、`/stats/doc-distribution`、`/stats/active-users` | 管理员 |
| 集成（T09） | `GET /integration/knowledge`、`GET /integration/documents`、`GET /integration/documents/<id>`、`GET /integration/tasks/<id>`、`POST /integration/search`、`GET /integration/chunks/<chunk_id>`、`POST /integration/uploads`、`POST /integration/documents/import`、`POST /integration/ask` | 集成 token + 权限/知识库范围 |
| 集成（微信） | `POST /integration/memory/{list,remember,update,forget}`、`POST /integration/image/generate`、`GET /integration/image/tasks/<id>` | 集成 token + `memory`/`image` 权限 |

本机语音合成是例外：`POST /v1/audio/speech`（OpenAI 兼容）不在 `/api` 下，只接受回环请求和 `DOUBAO_TTS_LOCAL_TOKEN`，供 WeChatAgent 调用。

## 已知局限

- 关键词检索只要原文含问题中的专有名词就会保留该片段，同名但不相关时可能带出一条无关来源
- 代码块在解析时被压成一行，字段名和注释还在，按关键词能搜到，但格式丢失
- 前端尚未在引用来源中展示原图；后端已有登录校验的 `GET /api/images/<doc_id>/<filename>`，但 chunk 中的图片路径还没有接到前端
- 视觉模型识别约每张 2 秒，图片多的文档处理时间会明显变长
- 单个上传文件不超过 20MB
- 文档任务持久化在 MySQL，由单执行器串行处理；服务重启会恢复 queued/中断任务，但当前仍是单进程部署，不能用 gunicorn 多 worker
- MySQL 与 Chroma 没有跨库原子事务；任务发布依赖 T04b 的“先写候选、校验后切换 active”规则，失败/接管的候选片段由有效版本过滤隐藏
- Hermes 的微信语音回显设置取决于所用版本。安装或升级后按 Windows 联网安装手册验证附件、语音和知识库查询。
- WeChatAgent 0.4.6 + DSH 路径的安装、T22/T27–T29 迁移、真实微信收发、声音复刻和付费 TTS 未在本仓库 CI 中验证；按 [部署手册](docs/WeChatAgent与DSH部署手册.md) 现场验收。
- 集成 token 只支持单进程业务服务；MCP 进程不发起第二个执行器，跨进程并发重复投递未做压力测试

## 安全提醒

当前实现（T08/T13）已包含以下保护：

- 密码使用 **PBKDF2-HMAC-SHA256 + 随机盐**（260,000 次迭代，格式 `pbkdf2_sha256$iterations$salt$hash`）存储；新密码和重置密码不再使用 MD5。旧 32 位 MD5 账号在成功登录后自动改写为 PBKDF2（`server/services/auth_service.py`）。
- `APP_ENV=production` 时，`config.py` 的 `validate_security()` 在启动阶段强制要求 `JWT_SECRET` 至少 32 字符且不是 `dev-secret`、`DEBUG=0`、`WEB_ORIGINS` 明确列出且不含 `*`；任一项不满足都会拒绝启动。
- `/api/*` 的 CORS 来源由 `WEB_ORIGINS` 控制。开发环境未配置时会放开为 `*` 以便 Vite 调试；生产环境不会回退到 `*`。
- 生产环境会拒绝把 `123456` 等已知默认口令用于登录、新建用户、重置密码或修改密码。
- **登录防暴力破解**（T13）：`POST /auth/login` 按账号和来源 IP 计数，`LOGIN_WINDOW_SECONDS` 窗口内连续失败达到 `LOGIN_MAX_FAILURES` 后锁定 `LOGIN_LOCKOUT_SECONDS`，锁定期间返回 429 并写日志；成功登录清空计数。计数在进程内存中，单进程重启后清零。
- **JWT 主动失效**（T13）：`t_user.token_version` 写入 JWT 的 `ver` 字段，每次请求与库中值比对；修改密码、管理员重置密码或修改角色时 `token_version +1`，使该用户所有旧 token 立即失效。旧 token（无 `ver`）按版本 0 兼容，升级后首次改密/重置/改角色前仍有效。

正式部署前仍需检查：

- `init.sql` 的预置账号密码是 `123456`，生产模式会拒绝默认口令登录，重置接口也会拒绝把密码改回默认值。请在切换 `APP_ENV=production` 前先在开发模式改好密码，或直接在初始化 SQL 中写入 PBKDF2 强密码；`JWT_SECRET` 也要换成随机值。
- 如使用 OpenAI 兼容中转站，生产环境保存配置时**必须**单独设置至少 32 字符的 `MODEL_SETTINGS_SECRET`，并备份 `server/model-provider.enc`。已用 `JWT_SECRET` 派生密钥加密的旧文件，在设置 `MODEL_SETTINGS_SECRET` 后首次读取会自动重写为独立密钥；若同时轮换了 `JWT_SECRET`，旧文件将无法解密，需要重新填写中转站配置。密钥轮换步骤见下文“模型配置密钥轮换（T13）”。
- 前端 token 存在 `localStorage`；Markdown 已做原始 HTML 转义和链接协议白名单。开放给更多人使用时，再评估 HttpOnly Cookie + CSRF 防护。
