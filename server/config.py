"""
配置模块：从 .env 文件读取所有配置项，集中管理
"""
import os
from urllib.parse import quote_plus

from dotenv import load_dotenv

# server 目录的绝对路径，所有相对路径都以它为基准
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 加载server/.env中的环境变量
load_dotenv(os.path.join(BASE_DIR, '.env'))


class Config:
    """应用配置类，Flask 通过 app.config.from_object(Config) 加载。"""

    # ---------- 安全与部署 ----------
    @classmethod
    def is_production(cls) -> bool:
        """是否为生产部署；只有 production 才启用安全启动校验。"""
        return cls.APP_ENV == "production"

    @classmethod
    def web_origins_list(cls) -> list[str]:
        """把 WEB_ORIGINS 解析成来源列表；空串返回 []。"""
        return [item.strip() for item in (cls.WEB_ORIGINS or "").split(",")
                if item.strip()]

    @classmethod
    def validate_security(cls) -> None:
        """生产部署的安全前置校验，不满足直接阻止启动。

        只有显式 ``APP_ENV=production`` 才校验；本地开发保持原有宽松行为。
        """
        if not cls.is_production():
            return
        secret = cls.JWT_SECRET or ""
        if not secret or secret == "dev-secret" or len(secret) < 32:
            raise ValueError(
                "生产环境必须设置足够随机的 JWT_SECRET（至少 32 字符），"
                "禁止使用默认值 dev-secret")
        if cls.DEBUG:
            raise ValueError("生产环境禁止开启 DEBUG")
        origins = cls.web_origins_list()
        if not origins or "*" in origins:
            raise ValueError(
                "生产环境必须通过 WEB_ORIGINS 明确限定 Web 来源，禁止使用 *")

    # ---------- 部署入口 ----------
    # Flask 监听端口；隔离验收时用环境变量换端口，不占用默认 5000。
    APP_PORT = int(os.getenv("APP_PORT", "5000"))
    # 监听地址，默认只回环；需要局域网访问时显式设置（如 0.0.0.0）。
    APP_HOST = os.getenv("APP_HOST", "127.0.0.1").strip()
    # waitress 单进程多线程服务的线程数；受单执行器约束不能用多 worker。
    WAITRESS_THREADS = int(os.getenv("WAITRESS_THREADS", "8"))

    # ---------- 数据库 ----------
    DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
    DB_PORT = int(os.getenv("DB_PORT", "3306"))
    DB_NAME = os.getenv("DB_NAME", "db_enterprise_qa")
    DB_USER = os.getenv("DB_USER", "root")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "")

    # 密码做URL编码，防止含@：/ 等特殊字符时连接串解析出错
    SQLALCHEMY_DATABASE_URI = (
        f"mysql+pymysql://{DB_USER}:{quote_plus(DB_PASSWORD)}@{DB_HOST}:{DB_PORT}/{DB_NAME}?charset=utf8mb4"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # 连接池回收时间，防止MySQL 断开空闲连接后报错
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_recycle": 3600, "pool_pre_ping": True}

    # ---------- 部署环境与安全 ----------
    # development 用于本地调试；production 会启用下面的安全启动校验。
    APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
    # 关闭 debug；本地调试需要时可临时设 DEBUG=1。production 强制必须为 False。
    DEBUG = os.getenv("DEBUG", "0").strip().lower() not in ("0", "false", "no", "off")
    # Web 前端来源，逗号分隔。production 必须明确填写，禁止 *；
    # development 未配置时沿用本地 Vite 代理，CORS 允许 * 以方便调试。
    WEB_ORIGINS = os.getenv("WEB_ORIGINS", "").strip()
    # 维护模式：阻止新的上传、删除和重建，供停机备份时使用。
    MAINTENANCE_MODE = os.getenv(
        "MAINTENANCE_MODE", "0").strip().lower() not in ("0", "false", "no", "off")

    # ---------- JWT ----------
    JWT_SECRET = os.getenv("JWT_SECRET", "dev-secret")
    JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "24"))

    # ---------- 登录防暴力破解（T13） ----------
    # 按账号和来源 IP 计数；窗口内连续失败达到上限后短时锁定（仅内存，单进程部署）。
    LOGIN_MAX_FAILURES = int(os.getenv("LOGIN_MAX_FAILURES", "5"))
    LOGIN_WINDOW_SECONDS = int(os.getenv("LOGIN_WINDOW_SECONDS", "900"))
    LOGIN_LOCKOUT_SECONDS = int(os.getenv("LOGIN_LOCKOUT_SECONDS", "300"))

    # ---------- 模型配置加密密钥（T13） ----------
    # 模型服务配置（中转站 API Key 等）的加密密钥。生产环境保存时强制单独配置，
    # 禁止回退 JWT_SECRET，避免轮换 JWT_SECRET 后 server/model-provider.enc 无法解密。
    # 至少 32 字符，不能是 dev-secret。留空时开发环境回退 JWT_SECRET（兼容旧文件）。
    MODEL_SETTINGS_SECRET = os.getenv("MODEL_SETTINGS_SECRET", "").strip()

    # ---------- Ollama 大模型 ----------
    OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    LLM_MODEL = os.getenv("LLM_MODEL", "qwen3:8b")
    EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "qwen3-embedding:4b")
    # 视觉模型：把文档中的图片转成文字描述后再切分入库，设为空字符串则不识别图片
    VISION_MODEL = os.getenv("VISION_MODEL", "qwen3-vl:8b-instruct")

    # ---------- Chroma 向量库 ----------
    CHROMA_DIR = os.path.join(BASE_DIR, os.getenv("CHROMA_DIR", "chroma_db"))
    CHROMA_COLLECTION = os.getenv("CHROMA_COLLECTION", "enterprise_kb")

    # ---------- 持久化索引任务 ----------
    # 单执行器：一个进程只运行一个任务线程；关闭后只入队不执行（仅用于脚本/测试）。
    INDEX_TASK_WORKER_ENABLED = os.getenv(
        "INDEX_TASK_WORKER_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
    # 排队容量只统计 queued；running 最多一个，不占队列名额。
    INDEX_TASK_QUEUE_CAPACITY = int(os.getenv("INDEX_TASK_QUEUE_CAPACITY", "100"))
    # 自动尝试次数上限；达到后任务 failed，需要人工重试（创建新任务，次数重新计算）。
    INDEX_TASK_MAX_ATTEMPTS = int(os.getenv("INDEX_TASK_MAX_ATTEMPTS", "3"))
    # 租约和心跳：心跳必须明显小于租约，否则执行中的任务会被自己判为过期。
    INDEX_TASK_LEASE_SECONDS = int(os.getenv("INDEX_TASK_LEASE_SECONDS", "120"))
    INDEX_TASK_HEARTBEAT_SECONDS = float(os.getenv("INDEX_TASK_HEARTBEAT_SECONDS", "20"))
    INDEX_TASK_POLL_SECONDS = float(os.getenv("INDEX_TASK_POLL_SECONDS", "1"))

    # ---------- 共享 GPU/资源准入 ----------
    # 单后端权威：图片/PDF 索引在 OCR+嵌入期间持有租约；微信本地模型经集成接口租用。
    RESOURCE_QUEUE_LIMIT = max(1, int(os.getenv("RESOURCE_QUEUE_LIMIT", "8")))
    RESOURCE_INDEX_WAIT_SECONDS = max(0.0, float(os.getenv("RESOURCE_INDEX_WAIT_SECONDS", "180")))
    RESOURCE_MODEL_WAIT_SECONDS = max(0.0, float(os.getenv("RESOURCE_MODEL_WAIT_SECONDS", "20")))
    RESOURCE_LEASE_TTL_SECONDS = max(1.0, float(os.getenv("RESOURCE_LEASE_TTL_SECONDS", "300")))
    RESOURCE_POLL_SECONDS = max(0.1, float(os.getenv("RESOURCE_POLL_SECONDS", "1.0")))

    # ---------- 多轮检索改写（T07b） ----------
    # 追问在检索前改写成独立查询；首轮和明显的独立问题直接跳过，不调用改写模型。
    QUERY_REWRITE_ENABLED = os.getenv(
        "QUERY_REWRITE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
    # 留空复用 LLM_MODEL；也可单独指定更小的模型。
    QUERY_REWRITE_MODEL = os.getenv("QUERY_REWRITE_MODEL", "")
    # 硬超时秒数；超时/异常/空输出都回退原问题。
    QUERY_REWRITE_TIMEOUT_SECONDS = float(
        os.getenv("QUERY_REWRITE_TIMEOUT_SECONDS", "8"))
    # 独立查询最大长度，超过视为模型输出异常并回退。
    QUERY_REWRITE_MAX_CHARS = int(os.getenv("QUERY_REWRITE_MAX_CHARS", "200"))

    # ---------- RAG 参数 ----------
    # 正文切分：长度按字符计，重叠必须小于长度；应用启动时由 SplitConfig 统一校验
    CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "500"))
    CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "50"))
    # 表格切分：不超过 TABLE_SMALL_ROWS 行的小表整表一块；大表按行打包，长度和重叠单独配置。
    # 默认值与原先写死的固定值一致（500 字、无重叠、小表 5 行），保证默认切分结果不变。
    TABLE_CHUNK_SIZE = int(os.getenv("TABLE_CHUNK_SIZE", "500"))
    TABLE_CHUNK_OVERLAP = int(os.getenv("TABLE_CHUNK_OVERLAP", "0"))
    TABLE_SMALL_ROWS = int(os.getenv("TABLE_SMALL_ROWS", "5"))
    TOP_K = int(os.getenv("TOP_K", "4"))
    # 相似度阈值：低于该值的片段视为不相关，不交给大模型，也不作为参考来源展示。
    # 与 embedding 模型强相关，更换模型后需用真实问题重新测定（见 scripts/eval_threshold.py）
    SCORE_THRESHOLD = float(os.getenv("SCORE_THRESHOLD", "0.45"))

    # ---------- Rerank 重排序 ----------
    # 向量检索先召回 RERANK_CANDIDATES 条，再由 rerank 模型逐条打分，取前 TOP_K 条。设为空字符串则不启用
    RERANK_MODEL = os.getenv("RERANK_MODEL", "BAAI/bge-reranker-v2-m3-int8")
    RERANK_CANDIDATES = int(os.getenv("RERANK_CANDIDATES", "20"))
    # rerank 分数经 sigmoid 换算到 0~1，低于该值视为不相关；启用 rerank 后不再使用 SCORE_THRESHOLD
    RERANK_THRESHOLD = float(os.getenv("RERANK_THRESHOLD", "0.3"))
    # 关键词检索：问题里的专有名词命中的片段数不超过该值时，这些片段一定进入候选并保留在结果中；
    # 超过说明这个词太常见（如 Python），不作为关键词使用
    KEYWORD_MAX_HITS = int(os.getenv("KEYWORD_MAX_HITS", "3"))
    # 中文关键词召回：引入 jieba 分词 + BM25，与向量结果做 RRF 融合。默认关闭，保持旧检索策略；
    # 开启后中文专有名词不再完全依赖向量召回。
    CHINESE_BM25_ENABLED = os.getenv(
        "CHINESE_BM25_ENABLED", "0").strip().lower() not in ("0", "false", "no", "off")
    # 关键词片段配额：>0 时，rerank 开启下低于阈值的关键词片段最多强制保留该数量，
    # 其余按 rerank 分数参与排序；0 保持旧行为（关键词片段完全绕过 rerank 阈值）。
    KEYWORD_QUOTA = int(os.getenv("KEYWORD_QUOTA", "0"))
    # RRF 融合的秩常量：越大越偏向“只要在任一列表就加分”，默认 60。
    RRF_RANK_CONSTANT = int(os.getenv("RRF_RANK_CONSTANT", "60"))
    # 模型文件缓存目录，首次使用时从 Hugging Face 下载
    MODEL_CACHE_DIR = os.path.join(BASE_DIR, os.getenv("MODEL_CACHE_DIR", "models_cache"))
    RERANK_LOCAL_ONLY = os.getenv("RERANK_LOCAL_ONLY", "0").strip().lower() in {"1", "true", "yes", "on"}

    # ---------- 文件上传 ----------
    # 默认仍是 server/uploads；验收/备份演练可用 UPLOAD_DIR 指向隔离目录。
    UPLOAD_DIR = os.path.join(BASE_DIR, os.getenv("UPLOAD_DIR", "uploads"))
    # 从文档中提取的图片，按文档ID分子目录存放：<UPLOAD_DIR>/images/<doc_id>/
    IMAGE_DIR = os.path.join(UPLOAD_DIR, "images")
    # 宽或高小于该像素的图片视为图标、线条等装饰，不做识别
    IMAGE_MIN_SIZE = int(os.getenv("IMAGE_MIN_SIZE", "100"))
    ALLOWED_EXTENSIONS = {"txt", "md", "pdf", "docx", "csv", "png", "jpg", "jpeg"}
    # 单个文件最大 20MB
    MAX_CONTENT_LENGTH = 20 * 1024 * 1024

    # ---------- 列表分页上限与日志（T15） ----------
    # 列表接口（文档/用户/会话/消息等）每页条数上限，防止一次拉取过多内容。
    LIST_MAX_PAGE_SIZE = int(os.getenv("LIST_MAX_PAGE_SIZE", "100"))
    # 统一日志：按天滚动写文件，目录相对 server/；保留最近 N 份。
    LOG_DIR = os.path.join(BASE_DIR, os.getenv("LOG_DIR", "logs"))
    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "14"))

    # ---------- 内部集成接口（T09） ----------
    # 默认关闭；MCP/Hermes 只在显式配置凭据文件并开启后可用。
    INTEGRATION_ENABLED = os.getenv(
        "INTEGRATION_ENABLED", "0").strip().lower() not in ("0", "false", "no", "off")
    # 凭据文件只保存 token 的 SHA-256，不保存明文 token；路径可相对 server/。
    INTEGRATION_CREDENTIALS_FILE = os.getenv(
        "INTEGRATION_CREDENTIALS_FILE", "").strip()
    # 同机可信收件目录：MCP 只传相对文件标识，服务端解析真实路径并限制在目录内。
    # 留空表示不允许 inbox 导入，只允许受控上传接口返回的 upload_id。
    INTEGRATION_INBOX_DIR = os.getenv("INTEGRATION_INBOX_DIR", "").strip()
    # 受控上传暂存目录，默认在 UPLOAD_DIR/integration 下；导入成功后删除暂存文件。
    INTEGRATION_UPLOAD_DIR = os.path.join(
        UPLOAD_DIR, os.getenv("INTEGRATION_UPLOAD_DIR", "integration"))
    # 分页和单文件上限，避免集成调用一次拉取过多内容。
    INTEGRATION_MAX_PAGE_SIZE = int(os.getenv("INTEGRATION_MAX_PAGE_SIZE", "50"))
    INTEGRATION_MAX_UPLOAD_BYTES = int(
        os.getenv("INTEGRATION_MAX_UPLOAD_BYTES", str(MAX_CONTENT_LENGTH)))

    # ---------- 图片 OCR 原文回读（T20，Weixin 桥接） ----------
    # 图片文档成功索引时，把 OCR 原文写入 t_document.ocr_text 供集成回读接口精确返回
    # （绝不通过检索拼凑）。存储与回读都按此字符数有界截断。
    OCR_TEXT_MAX_CHARS = max(1, int(os.getenv("OCR_TEXT_MAX_CHARS", "20000")))

    # ---------- 语音消息（T21，Web 语音气泡） ----------
    # 语音提问/语音回复总开关；关闭后语音接口返回明确错误，文本问答不受影响。
    VOICE_ENABLED = os.getenv(
        "VOICE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
    # 语音文件目录，默认 <UPLOAD_DIR>/voice；验收/演练可指向隔离目录。
    VOICE_DIR = os.path.join(UPLOAD_DIR, os.getenv("VOICE_DIR", "voice"))
    # 单条录音的原始上传字节上限；超过直接拒绝，不做转码。
    VOICE_MAX_BYTES = int(os.getenv("VOICE_MAX_BYTES", str(10 * 1024 * 1024)))
    # 录音时长边界（秒）。浏览器端同样会按上限自动停止，这里做服务端二次约束。
    VOICE_MAX_DURATION_SECONDS = float(os.getenv("VOICE_MAX_DURATION_SECONDS", "60"))
    VOICE_MIN_DURATION_SECONDS = float(os.getenv("VOICE_MIN_DURATION_SECONDS", "0.3"))
    # FFmpeg/FFprobe 可执行文件名；客户机需安装并加入 PATH，或用绝对路径覆盖。
    VOICE_FFMPEG_PATH = os.getenv("VOICE_FFMPEG_PATH", "ffmpeg").strip()
    VOICE_FFPROBE_PATH = os.getenv("VOICE_FFPROBE_PATH", "ffprobe").strip()
    # 归一化采样率；DeepSeek ASR 与浏览器播放都接受 16k 单声道 PCM。
    VOICE_SAMPLE_RATE = int(os.getenv("VOICE_SAMPLE_RATE", "16000"))
    # 语音识别提供方：deepseek（默认，走 api.deepseek.com/v1/tools/asr）；
    # fake 仅用于离线冒烟，返回固定转写文本，禁止在生产环境使用。
    VOICE_ASR_PROVIDER = os.getenv("VOICE_ASR_PROVIDER", "deepseek").strip().lower()
    # 助手语音回复（TTS）：默认开启，使用微软 Edge TTS（可选依赖 edge-tts）。
    # edge-tts 未安装或合成失败时自动回退为纯文本，不影响文字回答。
    VOICE_TTS_ENABLED = os.getenv(
        "VOICE_TTS_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
    VOICE_TTS_VOICE = os.getenv("VOICE_TTS_VOICE", "zh-CN-XiaoxiaoNeural").strip()
    VOICE_TTS_RATE = os.getenv("VOICE_TTS_RATE", "+0%").strip()

    # ---------- 豆包语音合成 3.0（OpenAI 兼容 /v1/audio/speech） ----------
    # 专用本地 Bearer 令牌；留空时接口一律 503（fail closed），不复用 JWT 或
    # 集成 token。只接受回环 peer，且不信任 X-Forwarded-For/X-Real-IP。
    DOUBAO_TTS_LOCAL_TOKEN = os.getenv("DOUBAO_TTS_LOCAL_TOKEN", "").strip()
    # 豆包语音 3.0 API Key：专用值优先，留空时回退到环境中已存在的 API_KEY
    # （server/.env 由 load_dotenv 加载）。密钥只在进程内使用，不写入日志/响应。
    DOUBAO_TTS_API_KEY = (
        os.getenv("DOUBAO_TTS_API_KEY", "").strip()
        or os.getenv("API_KEY", "").strip()
    )
    # 上游固定官方主机；超时覆盖连接、读取和音频转码。
    DOUBAO_TTS_TIMEOUT_SECONDS = max(
        1.0, float(os.getenv("DOUBAO_TTS_TIMEOUT_SECONDS", "15")))
    # 请求体/上游响应字节上限，避免大请求或异常响应占用内存。
    DOUBAO_TTS_MAX_REQUEST_BYTES = max(
        1024, int(os.getenv("DOUBAO_TTS_MAX_REQUEST_BYTES", "65536")))
    DOUBAO_TTS_MAX_RESPONSE_BYTES = max(
        1024, int(os.getenv(
            "DOUBAO_TTS_MAX_RESPONSE_BYTES", str(12 * 1024 * 1024))))
    # 输入文本字符上限；WeChatAgent 语音回复本身通常不超过 400 字。
    DOUBAO_TTS_MAX_INPUT_CHARS = max(
        1, int(os.getenv("DOUBAO_TTS_MAX_INPUT_CHARS", "500")))

    # ---------- AICodeWith 生图（T27，WeChatAgent 私聊） ----------
    # 仅后端进程读取；留空时 /api/integration/image/* 一律 503（fail closed）。
    # 插件、DSH 配置和凭据文件都不得保存该密钥。
    AICODEWITH_API_KEY = os.getenv("AICODEWITH_API_KEY", "").strip()
    # 单次上游 HTTP 超时（连接/读取）与整个任务的总期限（秒）。
    AICODEWITH_TIMEOUT_SECONDS = max(
        1.0, float(os.getenv("AICODEWITH_TIMEOUT_SECONDS", "15")))
    AICODEWITH_TASK_TIMEOUT_SECONDS = max(
        10.0, float(os.getenv("AICODEWITH_TASK_TIMEOUT_SECONDS", "180")))
    # 状态查询的最小轮询间隔、最大轮询次数；两者共同约束付费上游调用。
    AICODEWITH_POLL_INTERVAL_SECONDS = max(
        0.0, float(os.getenv("AICODEWITH_POLL_INTERVAL_SECONDS", "3")))
    AICODEWITH_MAX_POLLS = max(
        1, int(os.getenv("AICODEWITH_MAX_POLLS", "60")))
    # 创建任务处于 submitting 的宽限期；超过后只标记 uncertain，不自动重发，
    # 避免“上游已创建但响应丢失”时重复扣费。
    AICODEWITH_SUBMIT_GRACE_SECONDS = max(
        1, int(os.getenv("AICODEWITH_SUBMIT_GRACE_SECONDS", "30")))
    # 提示词、结果 URL 和上游 JSON 响应的有界上限。
    AICODEWITH_MAX_PROMPT_CHARS = max(
        1, int(os.getenv("AICODEWITH_MAX_PROMPT_CHARS", "1000")))
    AICODEWITH_MAX_URL_CHARS = max(
        64, int(os.getenv("AICODEWITH_MAX_URL_CHARS", "2000")))
    AICODEWITH_MAX_RESPONSE_BYTES = max(
        1024, int(os.getenv(
            "AICODEWITH_MAX_RESPONSE_BYTES", str(2 * 1024 * 1024))))

    # ---------- T28 生图完成后的同聊天自动链接投递 ----------
    # WeChatAgent data/workspace 绝对路径；为空时只保留手动 生图结果，不自动发送。
    WECHATAGENT_ROOT = os.getenv("WECHATAGENT_ROOT", "").strip()
    # 可选：DSH profile 的 cordis.patch.yml 绝对路径。设置后，发送前还会重新
    # 读取插件 managed block 的 allowedPrivateChats，确认插件级 opt-in 仍存在。
    WECHATAGENT_DSH_PATCH = os.getenv("WECHATAGENT_DSH_PATCH", "").strip()
    # 总开关；关闭后后台仍可轮询任务状态，但不会调用原生发送。
    IMAGE_AUTO_DELIVERY_ENABLED = os.getenv(
        "IMAGE_AUTO_DELIVERY_ENABLED", "1").strip().lower() not in (
            "0", "false", "no", "off")
    # Prefer a native picture; definitive image failure falls back to the link.
    IMAGE_AUTO_IMAGE_ENABLED = os.getenv(
        "IMAGE_AUTO_IMAGE_ENABLED", "1").strip().lower() not in (
            "0", "false", "no", "off")
    # Bounded official HTTPS download; must stay below the hook's 32 MiB limit.
    IMAGE_DOWNLOAD_TIMEOUT_SECONDS = min(
        60.0, max(1.0, float(os.getenv(
            "IMAGE_DOWNLOAD_TIMEOUT_SECONDS", "20"))))
    IMAGE_DOWNLOAD_MAX_BYTES = min(
        32 * 1024 * 1024, max(1024, int(os.getenv(
            "IMAGE_DOWNLOAD_MAX_BYTES", str(16 * 1024 * 1024)))))
    IMAGE_PNG_MAX_BYTES = min(
        32 * 1024 * 1024, max(1024, int(os.getenv(
            "IMAGE_PNG_MAX_BYTES", str(32 * 1024 * 1024)))))
    IMAGE_MAX_PIXELS = min(
        80_000_000, max(1_000_000, int(os.getenv(
            "IMAGE_MAX_PIXELS", "40000000"))))
    IMAGE_OUTGOING_KEEP = min(
        128, max(4, int(os.getenv("IMAGE_OUTGOING_KEEP", "32"))))
    IMAGE_OUTGOING_MAX_AGE_SECONDS = max(
        3600, int(os.getenv("IMAGE_OUTGOING_MAX_AGE_SECONDS", "86400")))
    # 后台任务线程；单进程部署，不与 waitress 线程竞争。
    IMAGE_TASK_WORKER_ENABLED = os.getenv(
        "IMAGE_TASK_WORKER_ENABLED", "1").strip().lower() not in (
            "0", "false", "no", "off")
    IMAGE_TASK_POLL_SECONDS = max(
        1.0, float(os.getenv("IMAGE_TASK_POLL_SECONDS", "3")))
    IMAGE_TASK_BATCH = min(
        20, max(1, int(os.getenv("IMAGE_TASK_BATCH", "4"))))
    # 原生 /SendTextMsg 是提交接口，不返回服务器回执；结果不明时只记
    # unconfirmed，绝不自动重发。
    IMAGE_DELIVERY_TIMEOUT_SECONDS = min(
        30.0, max(1.0, float(os.getenv(
            "IMAGE_DELIVERY_TIMEOUT_SECONDS", "8"))))
    # The adapter's documented receipt check polls the reader's messages endpoint
    # for a new outgoing row with the exact text and a non-zero serverId.
    IMAGE_DELIVERY_RECEIPT_TIMEOUT_SECONDS = min(
        30.0, max(1.0, float(os.getenv(
            "IMAGE_DELIVERY_RECEIPT_TIMEOUT_SECONDS", "18"))))
    IMAGE_DELIVERY_RECEIPT_POLL_SECONDS = min(
        5.0, max(0.1, float(os.getenv(
            "IMAGE_DELIVERY_RECEIPT_POLL_SECONDS", "0.4"))))
    IMAGE_DELIVERY_MAX_RESPONSE_BYTES = min(
        1024 * 1024, max(1024, int(os.getenv(
            "IMAGE_DELIVERY_MAX_RESPONSE_BYTES", "65536"))))
    IMAGE_DELIVERY_MAX_TEXT_CHARS = max(
        128, int(os.getenv("IMAGE_DELIVERY_MAX_TEXT_CHARS", "4096")))
