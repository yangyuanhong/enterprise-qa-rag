"""T07b 多轮检索改写。

职责边界：
* 只依据调用方传入的“当前会话历史”和当前问题生成独立检索查询；本服务不访问
  数据库，因此不会把其他会话的历史带进来；
* 首轮问题和已经足够独立的后续问题直接跳过改写，不产生额外的模型调用；
* 改写使用独立的 Ollama 调用，有硬超时；超时、异常、空输出或非法输出都回退到
  原问题；
* 返回值中的 ``query`` 只用于检索，原问题始终由调用方保留，用于生成、展示和
  持久化。

本模块不依赖 Flask 请求上下文，也不读写 Chroma/MySQL。
"""
from __future__ import annotations

import queue
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Sequence

from langchain_ollama import ChatOllama

from config import Config

# 追问信号：句首连接词、代词/指代、句尾省略语气词。宁可少改写独立问题，
# 也不要把“杭州之行的出行日期”这类完整问题改坏。
FOLLOW_UP_PREFIX_RE = re.compile(
    r"^(?:那(?:么|个|些|里|边)?|然后|接着|还有|另外|再|又|所以|但是|可是|不过|继续|同样)"
)
ANAPHORA_RE = re.compile(
    r"(?:它|他|她|这个|那个|这些|那些|上述|前面|上面|刚才|之前|后者|前者|"
    r"该(?:设备|文档|文件|资料|问题|方法|项目|记录|条目)|"
    r"此(?:设备|文档|文件|资料|问题|方法|项目|记录|条目)|其中)"
)
BARE_FOLLOW_UP_RE = re.compile(
    r"^(?:为什么|怎么|如何|多少|哪个|哪里|谁|什么时候|还有吗|是吗|真的吗|"
    r"然后呢|继续|详细说说|展开说说)[？?]?$"
)
# 模型偶尔会加上“独立查询：”“检索词：”等标签，清理后再使用。
LABEL_RE = re.compile(
    r"^\s*(?:独立(?:检索)?(?:查询|问题)|检索(?:查询|词)|改写(?:后)?(?:的)?"
    r"(?:查询|问题)?|查询|问题)\s*[：:]\s*"
)
# 模型常把追问句首的“那/那么”带进独立查询；它只是承接词，检索时去掉更稳定。
# “那个/那些/那里/那边/那家/那种”仍可能承载指代对象，保留。
LEADING_FILLER_RE = re.compile(r"^(?:那么|那(?![个些里边家种])|然后|接着|还有|另外)")
TRAILING_PARTICLE_RE = re.compile(r"呢[？?]?$")
THINK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
FENCE_RE = re.compile(r"^```(?:[A-Za-z0-9_-]+)?\s*|\s*```$")

# 单条历史消息最多带入的字符数，避免把整段长答案塞进改写提示词。
HISTORY_MESSAGE_MAX_CHARS = 300


@dataclass(frozen=True)
class RewriteResult:
    """一次检索改写的结果；``query`` 永远可以直接用于检索。"""

    query: str
    rewritten: bool
    reason: str
    history_messages: int = 0
    elapsed_ms: int = 0
    error: str | None = None
    model: str = field(default="", repr=False)

    def to_dict(self) -> dict:
        """序列化为 SSE 中的可选观测字段。"""
        return asdict(self)


class QueryRewriteService:
    """基于同会话有限历史生成独立检索查询。"""

    # ------------------------------------------------------------------
    # 基线判断
    # ------------------------------------------------------------------
    @staticmethod
    def looks_like_follow_up(question: str) -> bool:
        """判断当前问题是否可能需要结合历史补全指代或省略。"""
        text = (question or "").strip()
        if not text:
            return False
        if BARE_FOLLOW_UP_RE.match(text):
            return True
        if FOLLOW_UP_PREFIX_RE.match(text):
            return True
        if ANAPHORA_RE.search(text):
            return True
        # “预算呢”“上海呢”这类省略句：句尾语气词通常意味着依赖上文。
        if text.endswith(("呢", "呢？", "呢?")):
            return True
        return False

    # ------------------------------------------------------------------
    # 提示词
    # ------------------------------------------------------------------
    @staticmethod
    def _history_pairs(history: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
        """只保留有内容的 user/assistant 历史，并截断单条长度。"""
        pairs: list[tuple[str, str]] = []
        for role, content in history or ():
            if role not in ("user", "assistant"):
                continue
            text = (content or "").strip()
            if not text:
                continue
            pairs.append((role, text[:HISTORY_MESSAGE_MAX_CHARS]))
        return pairs

    @classmethod
    def build_prompt(cls, question: str, history: Sequence[tuple[str, str]]) -> str:
        """构造改写提示词。历史由调用方按会话隔离后传入。"""
        pairs = cls._history_pairs(history)
        lines = [
            "你是检索查询改写器。请结合同一会话的历史，把当前追问改写成"
            "一个不依赖上下文、可以直接用于知识库检索的问题。",
            "",
            "规则：",
            "1. 只补全追问中省略的主语、对象或代词指代，保留用户原意和限定条件。",
            "2. 不要回答问题，不要添加历史中没有的新事实。",
            "3. 只输出改写后的查询本身，不要解释、不要加引号、不要加标签。",
            "4. 如果当前问题已经独立，或无法确定指代，原样输出当前问题。",
            "",
            "【同一会话历史】",
        ]
        if pairs:
            for role, text in pairs:
                lines.append(f"{'用户' if role == 'user' else '助手'}：{text}")
        else:
            lines.append("（无）")
        lines.extend([
            "",
            "【当前问题】",
            question or "",
            "",
            "【独立检索问题】",
        ])
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 模型调用与输出清理
    # ------------------------------------------------------------------
    @classmethod
    def _build_llm(cls) -> ChatOllama:
        """构造短输出、低温度的改写模型；复用项目 Ollama 配置。"""
        timeout = max(0.1, float(Config.QUERY_REWRITE_TIMEOUT_SECONDS))
        return ChatOllama(
            model=Config.QUERY_REWRITE_MODEL or Config.LLM_MODEL,
            base_url=Config.OLLAMA_BASE_URL,
            temperature=0.0,
            # 关闭思考，避免改写也被长推理拖慢。
            reasoning=False,
            num_predict=64,
            sync_client_kwargs={"timeout": timeout},
        )

    @classmethod
    def _invoke_model(cls, prompt: str) -> str:
        """执行一次非流式改写调用；单独抽出便于离线测试替换。"""
        response = cls._build_llm().invoke(prompt, stream=False)
        content = getattr(response, "content", response)
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content)
        return str(content or "")

    @staticmethod
    def clean_output(raw: str) -> str:
        """从模型输出中取出第一行有效查询，清理标签/围栏/引号。"""
        text = THINK_RE.sub("", raw or "").strip()
        text = FENCE_RE.sub("", text).strip()
        if not text:
            return ""
        for line in text.splitlines():
            candidate = LABEL_RE.sub("", line.strip()).strip()
            candidate = candidate.strip(" \t\"'“”‘’`")
            candidate = candidate.rstrip("；;")
            candidate = LEADING_FILLER_RE.sub("", candidate).strip()
            candidate = TRAILING_PARTICLE_RE.sub("", candidate).strip()
            if candidate:
                return candidate
        return ""

    @classmethod
    def _validate_output(cls, raw: str, question: str) -> tuple[str, str | None]:
        """返回 (可用查询, 失败原因)。空值/过长/原样输出都按规则处理。"""
        query = cls.clean_output(raw)
        if not query:
            return "", "empty"
        max_chars = max(1, int(Config.QUERY_REWRITE_MAX_CHARS))
        if len(query) > max_chars:
            return "", "too_long"
        # 只有标点/空白的输出不能作为检索词。
        if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", query):
            return "", "invalid"
        # 模型可能把“无法确定”写成一句话；这种输出不能拿去检索。
        if any(token in query for token in ("无法改写", "无法确定指代", "不能确定")):
            return "", "invalid"
        if query == (question or "").strip():
            return query, "unchanged"
        return query, None

    @staticmethod
    def _call_with_timeout(prompt: str, timeout: float) -> tuple[str | None, str | None]:
        """在守护线程中调用模型并等待硬超时。

        不使用 ``ThreadPoolExecutor``，因为它的工作线程不是守护线程；模型请求
        卡住时可能拖住进程退出。这里放弃等待后，底层 httpx 仍有读超时兜底。
        """
        result_queue: queue.Queue = queue.Queue(maxsize=1)

        def worker() -> None:
            try:
                result_queue.put((True, QueryRewriteService._invoke_model(prompt)))
            except BaseException as exc:  # noqa: BLE001 不能把改写错误抛给问答
                result_queue.put((False, exc))

        thread = threading.Thread(
            target=worker, name="t07b-query-rewrite", daemon=True)
        thread.start()
        try:
            ok, payload = result_queue.get(timeout=max(0.01, timeout))
        except queue.Empty:
            return None, f"timeout after {timeout:.1f}s"
        if not ok:
            return None, f"{type(payload).__name__}: {payload}"
        return str(payload or ""), None

    # ------------------------------------------------------------------
    # 公开入口
    # ------------------------------------------------------------------
    @classmethod
    def rewrite(cls, question: str,
                history: Sequence[tuple[str, str]] | None = None) -> RewriteResult:
        """
        生成独立检索查询；任何失败都返回原问题。

        :param question: 当前用户问题（原问题，调用方保留用于回答/展示）
        :param history: 同一会话最近的消息，元素为 (role, content)，role 为
                        ``user`` 或 ``assistant``
        :return: RewriteResult；``query`` 可直接用于检索
        """
        original = (question or "").strip()
        model_name = Config.QUERY_REWRITE_MODEL or Config.LLM_MODEL
        history_messages = 0

        def fallback(reason: str, error: str | None = None,
                     elapsed_ms: int = 0) -> RewriteResult:
            return RewriteResult(
                query=original, rewritten=False, reason=reason,
                history_messages=history_messages, elapsed_ms=elapsed_ms,
                error=error, model=model_name,
            )

        try:
            pairs = cls._history_pairs(history or ())
        except Exception as exc:  # noqa: BLE001 历史格式异常也不能中断问答
            return fallback("error", error=f"{type(exc).__name__}: {exc}")
        history_messages = len(pairs)

        if not Config.QUERY_REWRITE_ENABLED:
            return fallback("disabled")
        if not original:
            return fallback("empty_question")
        if not pairs:
            # 首轮没有可消解的指代，直接检索原问题，省掉一次模型调用。
            return fallback("first_turn")
        if not cls.looks_like_follow_up(original):
            # 独立问题尽量跳过改写；这是 T07b 的默认路径。
            return fallback("standalone")

        try:
            prompt = cls.build_prompt(original, pairs)
            timeout = max(0.1, float(Config.QUERY_REWRITE_TIMEOUT_SECONDS))
        except Exception as exc:  # noqa: BLE001 配置/提示词异常回退原问题
            return fallback("error", error=f"{type(exc).__name__}: {exc}")

        started = time.monotonic()
        raw, error = cls._call_with_timeout(prompt, timeout)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if error is not None:
            return fallback("timeout" if error.startswith("timeout") else "error",
                            error=error, elapsed_ms=elapsed_ms)

        try:
            query, invalid_reason = cls._validate_output(raw or "", original)
        except Exception as exc:  # noqa: BLE001 清理/校验异常回退原问题
            return fallback("error", error=f"{type(exc).__name__}: {exc}",
                            elapsed_ms=elapsed_ms)
        if invalid_reason == "unchanged":
            return RewriteResult(
                query=query, rewritten=False, reason="unchanged",
                history_messages=len(pairs), elapsed_ms=elapsed_ms,
                model=model_name,
            )
        if invalid_reason is not None:
            return fallback(invalid_reason, elapsed_ms=elapsed_ms)
        return RewriteResult(
            query=query, rewritten=query != original, reason="rewritten",
            history_messages=len(pairs), elapsed_ms=elapsed_ms,
            model=model_name,
        )

    @classmethod
    def rewrite_to_query(cls, question: str,
                         history: Sequence[tuple[str, str]] | None = None) -> str:
        """便捷入口：只需要检索文本时使用。"""
        return cls.rewrite(question, history).query
