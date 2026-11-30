"""
问答 Agent 服务：基于 LangChain 1.x 的 create_agent 构建 RAG Agent。

工作原理：
    1. 收到问题后先用原问题检索一次，相关片段作为参考资料随问题一起交给大模型
       （由代码检索而不是等模型决定，避免模型凭自身知识作答、回答没有来源）
    2. 预检索不够用时，大模型还可以调用 search_knowledge_base 工具换关键词再查
    3. 大模型根据参考资料组织答案，流式输出给前端
    4. 问题、答案、引用来源都保存到 MySQL
"""
import json
import re
from datetime import datetime

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.tools import tool
from langchain_ollama import ChatOllama
from langchain_openai import ChatOpenAI
from services import model_provider
from services.model_provider import openai_chat

from config import Config
from extensions import db
from models import ChatMessage, ChatSession
from services.chat_state import ChatGenerationRegistry
from services.index_version_service import IndexVersionService, VersionSnapshot
from services.online_guard import OnlineGuard
from services.query_rewrite_service import QueryRewriteService, RewriteResult
from services.rerank_service import RerankService
from services.retrieval_service import RetrievalService
from services.vector_store import VectorStore

# 系统提示词：约束 Agent 必须先检索、只依据原文回答；资料覆盖学习、工作和生活
SYSTEM_PROMPT = """你是用户的个人知识库助手，依据用户自己上传的资料回答问题。资料可能包括读书笔记、学习资料、工作文档和生活记录，覆盖学习、工作和生活等主题。

工作要求：
1. 只依据【参考资料】和检索工具返回的原文回答。资料必须直接支持问题；只出现个别词语、却没有回答问题的片段属于无关资料，必须忽略，不能拿来推测答案。
2. 资料之间可能互不相关。不得把一个文档里的日期、金额、人名或结论套用到另一个文档或另一个对象上；问题指向的对象没有对应原文时，按无依据处理。
3. 【参考资料】不足以回答时，调用 search_knowledge_base 工具再检索；查询优先使用原文中可能出现的 2~6 字核心名词或编号，不要重复整句问句。检索到直接依据后再回答，仍没有依据才按第 5 条说明。
4. 不得用自身知识补充、推测或编造。原文没有给出的日期、数字、人名、结论、示例等一律不得生成。
5. 检索后仍没有依据时，明确回答“知识库中暂未找到相关内容”，并说明缺少哪方面的资料；不要猜测，也不要用无关资料凑答案。
6. 资料能回答时，用简体中文条理清晰地作答，尽量保留原文中的关键事实和表述。
7. 只有答案确实使用了某段原文时，才在对应句子末尾标注引用，格式严格为 [[cite:片段ID]]（标记内不要加空格）。片段ID 必须逐字取自【参考资料】或检索结果中“片段ID：”后面的值，不得编造、猜测、改写，也不能用文件名或序号代替；不要把“片段ID”这个占位说法原样输出。同一片段多次使用只标同一个片段ID。没有使用任何原文时不要标注引用，也不要另行罗列参考文件名。后端只把当次上下文中实际提供的片段ID视为有效引用。
8. 打招呼、致谢等寒暄可以直接简短回复，不需要检索；除此之外，不要回答没有资料依据的通用知识、创作或闲聊问题。"""

# 系统提示词第 5 条要求的兜底回复，回答中出现它说明知识库里没有答案
NOT_FOUND_TEXT = "知识库中暂未找到相关内容"
# 带入上下文的历史消息条数（一问一答算 2 条）
HISTORY_LIMIT = 6

# 模型引用协议：只接受稳定片段 ID，标记由后端改写为可点击链接。
CITATION_MARKER_PREFIX = "[[cite:"
CITATION_MARKER_SUFFIX = "]]"
# 稳定片段 ID 的安全字符集；引用链接由后端拼出，不能让模型注入任意 URL。
CITATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]*$")
# 已改写的引用链接，用于“未找到”回答统一清除引用。
CITATION_LINK_RE = re.compile(r"\[\d+\]\(#cite-[A-Za-z0-9:._-]+\)")


def _source_chunk_ids(source: dict) -> set[str]:
    """返回一条来源可以合法引用的片段 ID：代表 ID + 被合并来源的别名 ID。"""
    ids: set[str] = set()
    chunk_id = source.get("chunk_id")
    if isinstance(chunk_id, str) and chunk_id:
        ids.add(chunk_id)
    aliases = source.get("duplicate_chunk_ids")
    if isinstance(aliases, (list, tuple, set)):
        for alias in aliases:
            if isinstance(alias, str) and alias:
                ids.add(alias)
    duplicates = source.get("duplicate_sources")
    if isinstance(duplicates, (list, tuple)):
        for duplicate in duplicates:
            if not isinstance(duplicate, dict):
                continue
            duplicate_id = duplicate.get("chunk_id")
            if isinstance(duplicate_id, str) and duplicate_id:
                ids.add(duplicate_id)
    return ids


class CitationStreamFilter:
    """
    流式改写模型输出中的引用标记，并只承认当次模型上下文里的片段。

    模型可能把 ``[[cite:1:v1:c0]]`` 拆到多个 token 里输出；本类保留可能不完整的
    标记前缀，等下一个 token 到达后再判断。有效标记改写为 Markdown 链接
    ``[序号](#cite-片段ID)``，伪造、越界、未进入上下文的 ID 直接丢弃。
    """

    def __init__(self, sources: list):
        self.sources = sources
        self.buffer = ""
        self.cited_ids: list[str] = []
        self.invalid_ids: list[str] = []
        self._index_by_id: dict[str, int] = {}

    def _source_for(self, chunk_id: str):
        """只在当次确实进入模型上下文的来源里查找片段。

        精确正文去重后，代表来源可能带有被合并片段的 chunk_id；模型如果引用了
        任一别名，也解析到同一条代表来源，但链接和 cited 状态仍使用代表 ID。
        """
        if not CITATION_ID_RE.match(chunk_id or ""):
            return None
        for source in self.sources:
            if (source.get("in_context") is True
                    and chunk_id in _source_chunk_ids(source)):
                return source
        return None

    @staticmethod
    def _held_suffix_length(text: str) -> int:
        """返回末尾可能是引用标记前缀的长度，避免把半个标记先发给前端。"""
        lowered = text.lower()
        max_len = min(len(lowered), len(CITATION_MARKER_PREFIX))
        for size in range(max_len, 0, -1):
            if lowered.endswith(CITATION_MARKER_PREFIX[:size]):
                return size
        return 0

    def feed(self, text: str) -> str:
        """接收一段模型输出，返回可以安全发给前端的文本。"""
        self.buffer += text or ""
        output: list[str] = []
        while True:
            lowered = self.buffer.lower()
            start = lowered.find(CITATION_MARKER_PREFIX)
            if start < 0:
                held = self._held_suffix_length(self.buffer)
                if held:
                    output.append(self.buffer[:-held])
                    self.buffer = self.buffer[-held:]
                else:
                    output.append(self.buffer)
                    self.buffer = ""
                break

            output.append(self.buffer[:start])
            end = self.buffer.find(
                CITATION_MARKER_SUFFIX, start + len(CITATION_MARKER_PREFIX))
            if end < 0:
                # 标记还没结束，保留到下一个 token。
                self.buffer = self.buffer[start:]
                break

            chunk_id = self.buffer[
                start + len(CITATION_MARKER_PREFIX):end].strip()
            self.buffer = self.buffer[end + len(CITATION_MARKER_SUFFIX):]
            source = self._source_for(chunk_id)
            if source is None:
                self.invalid_ids.append(chunk_id)
                continue

            # 被合并来源的别名统一改写为代表片段的稳定 chunk_id，避免同一条
            # 原文在答案里出现多个链接，也让前端只需按代表 ID 查找。
            canonical_id = source.get("chunk_id")
            if not isinstance(canonical_id, str) or not CITATION_ID_RE.match(canonical_id):
                canonical_id = chunk_id
            index = self._index_by_id.get(canonical_id)
            if index is None:
                self.cited_ids.append(canonical_id)
                index = len(self.cited_ids)
                self._index_by_id[canonical_id] = index
            output.append(f"[{index}](#cite-{canonical_id})")
        return "".join(output)

    def flush(self) -> str:
        """结束生成时处理残留文本；未闭合的引用标记不展示、也不承认。"""
        pending, self.buffer = self.buffer, ""
        if pending.lower().startswith(CITATION_MARKER_PREFIX):
            self.invalid_ids.append(
                pending[len(CITATION_MARKER_PREFIX):].strip())
            return ""
        return pending

    def mark_sources(self) -> None:
        """把“答案明确引用”写回来源，并给引用编号；其余来源只保留检索参考。"""
        cited = set(self.cited_ids)
        for source in self.sources:
            if source.get("in_context") is not True:
                continue
            matched_id = next(
                (chunk_id for chunk_id in _source_chunk_ids(source)
                 if chunk_id in cited), None)
            if matched_id is not None:
                source["cited"] = True
                source["citation_index"] = self._index_by_id[matched_id]
            else:
                source["cited"] = False
                source.pop("citation_index", None)


class AgentService:
    """知识库问答 Agent。"""

    # 下面这些导入在 T04b 离线测试里仍作为 patch 路径使用：
    # services.agent_service.VectorStore / RerankService / IndexVersionService。
    # 实际检索逻辑已抽到 RetrievalService，聊天与 Web 检索 API 共用同一入口。

    @staticmethod
    def _build_llm(settings: dict) -> ChatOllama | ChatOpenAI:
        """
        创建 Ollama 大模型对象。

        qwen3 是带思考能力的模型。reasoning=True 会把思考过程单独放到
        additional_kwargs["reasoning_content"] 中，content 只保留最终答案；
        实测 reasoning=False 时 <think> 内容反而会混进 content 里输出给用户。
        """
        if settings["provider"] == "openai":
            return openai_chat(settings, timeout=90)
        return ChatOllama(
            model=Config.LLM_MODEL,
            base_url=Config.OLLAMA_BASE_URL,
            temperature=0.3,
            reasoning=True,
        )

    @staticmethod
    def _build_search_tool(kb_id: int | None, sources: list,
                           doc_ids: list[int] | None = None):
        """
        创建知识库检索工具。

        用闭包把检索范围（知识库/文档）和 sources（收集引用来源的列表）传进工具函数，
        这样每次请求都有独立的工具实例，互不干扰。

        :param kb_id: 限定的知识库ID，None 表示全部知识库
        :param sources: 用于收集检索结果的列表，问答结束后保存到数据库
        :param doc_ids: 可选的限定文档ID列表
        :return: LangChain 工具对象
        """

        @tool
        def search_knowledge_base(query: str) -> str:
            """在个人知识库中检索与问题相关的原文。query 为检索关键词或完整问题。"""
            return AgentService._retrieve(
                query, kb_id, sources, doc_ids=doc_ids) or "未检索到相关内容。"

        return search_knowledge_base

    @staticmethod
    def _source_for_hit(sources: list, hit):
        """查找 hit 对应的已有来源；同一 chunk_id、别名或旧记录等价来源都算同一条。"""
        for source in sources:
            if not isinstance(source, dict):
                continue
            source_ids = _source_chunk_ids(source)
            if hit.chunk_id in source_ids:
                return source
            if any(alias in source_ids for alias in hit.duplicate_chunk_ids):
                return source
            if (not source.get("chunk_id")
                    and source.get("content") == hit.content
                    and source.get("file_name") == hit.file_name):
                return source
        return None

    @staticmethod
    def _source_exists(sources: list, hit) -> bool:
        """来源按稳定 chunk_id（含被合并别名）去重；兼容旧记录没有 chunk_id 的情况。"""
        return AgentService._source_for_hit(sources, hit) is not None

    @staticmethod
    def _merge_source_duplicates(source: dict, hit) -> None:
        """把 hit 的别名和归属追加到已有来源，不改变代表片段的主字段。"""
        canonical_id = source.get("chunk_id")
        existing_aliases = source.get("duplicate_chunk_ids")
        alias_ids = (list(existing_aliases)
                     if isinstance(existing_aliases, (list, tuple, set)) else [])
        existing_sources = source.get("duplicate_sources")
        alias_sources = ([dict(item) for item in existing_sources
                          if isinstance(item, dict)]
                         if isinstance(existing_sources, (list, tuple)) else [])
        for alias_id in (hit.chunk_id, *hit.duplicate_chunk_ids):
            if alias_id != canonical_id and alias_id not in alias_ids:
                alias_ids.append(alias_id)
        for duplicate in (hit.provenance(), *hit.duplicate_sources):
            if not isinstance(duplicate, dict):
                continue
            duplicate_id = duplicate.get("chunk_id")
            if not duplicate_id or duplicate_id == canonical_id:
                continue
            if any(item.get("chunk_id") == duplicate_id for item in alias_sources):
                continue
            alias_sources.append(dict(duplicate))
        if alias_ids:
            source["duplicate_chunk_ids"] = alias_ids
        if alias_sources:
            source["duplicate_sources"] = alias_sources

    @staticmethod
    def _retrieve(query: str, kb_id: int | None, sources: list,
                  doc_ids: list[int] | None = None) -> str:
        """
        调用统一检索服务，把命中的原文拼成参考资料并记录到 sources。
        预检索和检索工具共用这个函数；Web 检索 API 使用同一个 RetrievalService。

        sources 保留旧的 file_name/content/score 结构，同时附带 chunk_id、doc_id、
        section、version、score_type 和可选 page。精确正文重复时，代表来源还会带
        duplicate_chunk_ids/duplicate_sources，让被合并来源的引用仍然可以校验。
        旧聊天记录只有前三个字段时仍能正常展示，SSE 的 sources 事件类型也不变。

        :param query: 检索文本
        :param kb_id: 限定的知识库ID，None 表示全部知识库
        :param sources: 收集引用来源的列表，同一 chunk_id/别名只记录一次
        :param doc_ids: 可选的限定文档ID列表
        :return: 拼接好的参考资料文本，没有命中时返回空字符串
        """
        hits = RetrievalService.search(
            query, kb_id=kb_id, doc_ids=doc_ids, limit=Config.TOP_K)
        parts = []
        for i, hit in enumerate(hits, start=1):
            # 片段ID 是模型唯一可以用于引用的标识；文件名/序号都不能代替。
            parts.append(
                f"[{i}] 来源：{hit.file_name}\n"
                f"片段ID：{hit.chunk_id}\n{hit.content}")
            source = AgentService._source_for_hit(sources, hit)
            if source is not None:
                AgentService._merge_source_duplicates(source, hit)
                continue
            source = {"file_name": hit.file_name, "content": hit.content}
            if hit.score is not None:
                source["score"] = round(float(hit.score), 3)
            source.update({
                "chunk_id": hit.chunk_id,
                "doc_id": hit.doc_id,
                "section": hit.section,
                "version": hit.version,
                "score_type": hit.score_type,
                # 只有真正拼进模型上下文的片段才允许成为引用候选。
                "in_context": True,
                "cited": False,
            })
            if hit.page is not None:
                source["page"] = hit.page
            AgentService._merge_source_duplicates(source, hit)
            sources.append(source)
        return "\n\n".join(parts)

    @staticmethod
    def _load_history(session_id: int) -> list:
        """
        读取会话最近的历史消息，转换为 LangChain 消息对象，实现多轮对话。

        :param session_id: 会话ID
        :return: HumanMessage / AIMessage 列表（按时间正序）
        """
        rows = (ChatMessage.query.filter_by(session_id=session_id)
                .order_by(ChatMessage.id.desc()).limit(HISTORY_LIMIT).all())
        history = []
        for row in reversed(rows):
            # T07c：生成中/失败/取消的 assistant 回答不是有效答案，不进入上下文，
            # 避免把半截或报错文本喂回模型；user 消息始终保留。
            if (row.role == "assistant"
                    and row.status != ChatMessage.STATUS_COMPLETED):
                continue
            cls = HumanMessage if row.role == "user" else AIMessage
            # 历史答案里的展示用引用链接不喂回模型，避免它照抄链接格式而不是
            # 使用本轮的 [[cite:片段ID]] 协议；数据库中的原文保持不变。
            content = (row.content if row.role == "user"
                       else CITATION_LINK_RE.sub("", row.content or ""))
            history.append(cls(content=content))
        return history

    @staticmethod
    def _history_pairs(history: list) -> list[tuple[str, str]]:
        """把已按会话加载的消息转成改写服务需要的 (role, content) 列表。"""
        pairs: list[tuple[str, str]] = []
        for message in history:
            role = "user" if isinstance(message, HumanMessage) else "assistant"
            content = message.content if isinstance(message.content, str) else str(message.content or "")
            if content.strip():
                pairs.append((role, content))
        return pairs

    @classmethod
    def _rewrite_query(cls, question: str, history: list) -> RewriteResult:
        """
        只根据本会话历史和当前问题生成检索查询。

        任何改写异常都退化为原问题，不能让检索改写的故障中断问答；原问题仍由
        ``stream_answer`` 用于生成、展示和持久化。
        """
        pairs = cls._history_pairs(history)
        try:
            return QueryRewriteService.rewrite(question, pairs)
        except Exception as exc:  # noqa: BLE001 防御性回退，不把错误推给用户
            return RewriteResult(
                query=question, rewritten=False, reason="error",
                history_messages=len(pairs), error=f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _sse(event: dict) -> str:
        """
        把字典格式化为一条 SSE（Server-Sent Events）消息。

        :param event: 事件数据
        :return: "data: {...}\\n\\n" 格式字符串
        """
        return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    @staticmethod
    def _finalize_assistant(assistant: ChatMessage, answer_parts: list,
                            sources: list, citation_filter: CitationStreamFilter,
                            status: str, error_message: str) -> str:
        """
        计算最终答案（含“未找到”清理），并把内容/来源/状态写回数据库。

        只负责落库，不负责发 SSE；调用方按状态决定再发 ``sources``/``done`` 事件。
        提交失败（如会话刚被删除）时回滚并吞掉，避免拖垮请求线程。
        """
        answer = "".join(answer_parts)
        if status == ChatMessage.STATUS_FAILED and not answer:
            answer = f"抱歉，问答服务出错：{error_message}"

        # 模型判断资料无关、回答“未找到”时，检索到的片段并没有被采用，不再作为来源展示，
        # 否则前端会出现“答案说没找到，下面却挂着来源”的矛盾。同时清除已生成的引用链接。
        citation_filter.mark_sources()
        if NOT_FOUND_TEXT in answer:
            sources.clear()
            answer = CITATION_LINK_RE.sub("", answer)
        final_answer = answer or "（无回答）"

        assistant.content = final_answer
        assistant.sources = sources
        assistant.status = status
        assistant.error_msg = (error_message[:500]
                               if status in (ChatMessage.STATUS_FAILED,
                                             ChatMessage.STATUS_CANCELLED)
                               else "")
        try:
            db.session.commit()
        except Exception:  # noqa: BLE001 会话可能已被删除，回滚避免污染后续请求
            db.session.rollback()
        return final_answer

    @staticmethod
    def stream_answer(session_id: int, question: str, kb_id: int | None = None,
                      doc_ids: list[int] | None = None,
                      user_audio: dict | None = None):
        """
        流式问答生成器，被接口层包装为 SSE 响应。

        依次产出的事件：
            {"type": "token",   "content": "..."}   答案片段（多次）
            {"type": "sources", "sources": [...], "answer": "...",
             "retrieval_query": "...", "query_rewrite": {...}}   引用来源与最终答案（仅完成时）
            {"type": "done",    "message_id": 1, "status": "completed|failed|cancelled"}   结束
            {"type": "error",   "msg": "..."}       出错（failed 前发出）

        ``sources`` 中每条来源带 ``in_context`` 和 ``cited``：只有模型用稳定片段 ID
        明确标注、且该 ID 属于本轮上下文的来源才是答案引用；其余只作为检索参考。
        模型伪造或越界的标记不会进入 sources，也不会出现在最终答案里。

        ``retrieval_query`` 和 ``query_rewrite`` 是 T07b 的可选观测字段：前者是本轮
        实际用于检索的独立查询，后者记录是否改写、回退原因和耗时。用户问题本身
        始终使用传入的 ``question``，用于提示词、数据库和历史展示。

        T07c：本方法把 assistant 消息的状态持久化（generating/completed/failed/
        cancelled）。``done`` 事件携带 ``status``，取消、断流和失败都不会以
        ``completed`` 结束；进程崩溃留下的 generating 消息在读取历史时归一化为
        failed。同会话并发由 ``ChatGenerationRegistry`` 限制。

        :param session_id: 会话ID
        :param question: 用户问题
        :param kb_id: 限定知识库ID，可选
        :param doc_ids: 限定文档ID列表，可选
        :param user_audio: 语音轮次的可选元数据 {"path","mime","duration_ms"}，
            仅由语音接口传入，用于把归一化语音挂到 user 消息上
        """
        # 线上外发守卫：在读取历史、检索原文、构建模型之前执行。禁止线上处理的
        # 知识库即使切到 openai 提供方，也不会把原文片段或对话历史发给第三方。
        # kb_id=0 is treated as unscoped by retrieval.
        kb_id = kb_id or None
        try:
            settings = model_provider.load_settings()
        except Exception:
            yield AgentService._sse({"type": "error", "msg": "无法读取模型配置"})
            return
        guard_reason = OnlineGuard.check(kb_id, settings)
        if guard_reason is not None:
            yield AgentService._sse({"type": "error", "msg": guard_reason})
            return

        # 生成器在接口函数返回后才执行，此时接口里查出的对象已脱离数据库会话，
        # 修改它不会被保存，所以这里按 ID 重新查询
        session = db.session.get(ChatSession, session_id)
        if session is None:
            yield AgentService._sse({"type": "error", "msg": "会话不存在"})
            return

        # T07c：同会话并发限制。内存注册表是单进程服务下的权威锁。
        generation = ChatGenerationRegistry.acquire(session_id)
        if generation is None:
            yield AgentService._sse(
                {"type": "error", "msg": "该会话正在生成回答，请稍候"})
            return

        # 先读历史再保存本次提问，避免本次问题在上下文里重复出现
        # Existing messages do not record their originating knowledge scope.
        history = [] if OnlineGuard.provider_is_online(settings) else AgentService._load_history(session_id)
        user_message = ChatMessage(session_id=session_id, role="user", content=question)
        # T21：语音轮次时把归一化语音挂到 user 消息上；question 即转写文本，历史/上下文不变。
        if user_audio:
            user_message.audio_path = user_audio.get("path")
            user_message.audio_mime = user_audio.get("mime") or ""
            user_message.audio_duration_ms = int(user_audio.get("duration_ms") or 0)
        db.session.add(user_message)
        # 新会话用问题前 20 个字作为标题
        if session.title == "新对话":
            session.title = question[:20]
        assistant = ChatMessage(session_id=session_id, role="assistant", content="",
                                status=ChatMessage.STATUS_GENERATING)
        db.session.add(assistant)
        try:
            db.session.commit()
        except Exception:  # noqa: BLE001 会话刚被删除时提交失败，结束并释放并发槽
            db.session.rollback()
            ChatGenerationRegistry.release(session_id)
            yield AgentService._sse({"type": "error", "msg": "会话不存在或已被删除"})
            return
        generation.message_id = assistant.id

        # 提交瞬间用户可能已点停止；先落取消状态，避免生成完成后又被覆盖成完成。
        if generation.cancelled:
            assistant.status = ChatMessage.STATUS_CANCELLED
            assistant.error_msg = "用户已取消"
            try:
                db.session.commit()
            except Exception:  # noqa: BLE001
                db.session.rollback()
            ChatGenerationRegistry.release(session_id)
            yield AgentService._sse({"type": "done", "message_id": assistant.id,
                                     "status": ChatMessage.STATUS_CANCELLED})
            return

        # T07b：只根据本会话历史生成检索用独立查询。原问题 question 继续用于
        # 下方提示词、数据库持久化和前端展示；改写失败时 retrieval_query 就是原问题。
        rewrite = AgentService._rewrite_query(question, history)
        retrieval_query = rewrite.query

        sources: list = []
        citation_filter = CitationStreamFilter(sources)
        answer_parts: list[str] = []
        error_message = ""
        status = ChatMessage.STATUS_COMPLETED
        model = None
        try:
            model = AgentService._build_llm(settings)
            agent = create_agent(
                model=model,
                tools=[AgentService._build_search_tool(kb_id, sources, doc_ids)],
                system_prompt=SYSTEM_PROMPT,
            )
            # 先检索一次，有命中时把参考资料拼进本轮消息。检索使用改写后的独立
            # 查询；提示词里仍然只放原问题。数据库保存的也是原问题，历史从数据库
            # 读取，所以参考资料不会带进后续轮次。
            context = AgentService._retrieve(
                retrieval_query, kb_id, sources, doc_ids=doc_ids)
            # 没检索到资料时也要明确告诉模型，只给原问题的话，模型偶尔会凭自身知识编造答案和出处
            # （实测“年假有几天”编出了“10 天”和不存在的《员工手册2023版》）
            content = (f"【参考资料】（可能与问题无关，无关时请忽略）\n{context}\n\n【问题】{question}" if context else
                       f"【参考资料】知识库中没有检索到相关内容。如果这个问题需要依据个人资料，"
                       f"请调用检索工具换关键词再试一次，仍找不到就回答“{NOT_FOUND_TEXT}”，不要凭自身知识作答。\n\n"
                       f"【问题】{question}")
            inputs = {"messages": history + [HumanMessage(content=content)]}

            # stream_mode="messages" 会逐 token 返回大模型输出
            for chunk, metadata in agent.stream(inputs, stream_mode="messages"):
                # T07c：token 边界检查取消标记；停止/删除置位后不再继续生成。
                if generation.cancelled:
                    status = ChatMessage.STATUS_CANCELLED
                    error_message = "用户已取消"
                    break
                # 只转发大模型节点生成的文本，跳过工具节点输出和工具调用参数
                if (isinstance(chunk, AIMessageChunk)
                        and metadata.get("langgraph_node") == "model"
                        and chunk.content):
                    text = chunk.content if isinstance(chunk.content, str) else str(chunk.content)
                    safe_text = citation_filter.feed(text)
                    if safe_text:
                        answer_parts.append(safe_text)
                        yield AgentService._sse({"type": "token", "content": safe_text})
        except GeneratorExit:
            # 客户端断开连接：生成被中断，落库为 cancelled。生成器正在被关闭，
            # 这里不能再 yield，否则抛 RuntimeError；落库后重新抛出结束。
            tail = citation_filter.flush()
            if tail:
                answer_parts.append(tail)
            session.updated_at = datetime.now()
            AgentService._finalize_assistant(
                assistant, answer_parts, sources, citation_filter,
                ChatMessage.STATUS_CANCELLED, "连接已断开，生成已中断")
            ChatGenerationRegistry.release(session_id)
            raise
        except Exception as e:  # noqa: BLE001 把错误推给前端展示
            error_message = ("线上模型请求失败，请检查模型服务配置和网络"
                             if model is None or isinstance(model, ChatOpenAI) else str(e))
            status = ChatMessage.STATUS_FAILED
        finally:
            if isinstance(model, ChatOpenAI) and model.http_client is not None:
                model.http_client.close()

        # 模型可能在流结束时留下半个引用标记；有效内容补发，未闭合标记不展示。
        tail = citation_filter.flush()
        if tail:
            answer_parts.append(tail)
            if status == ChatMessage.STATUS_COMPLETED:
                yield AgentService._sse({"type": "token", "content": tail})

        # 收尾前再核对一次取消标记：停止可能在生成结束的瞬间到达，不能覆盖成完成。
        if generation.cancelled and status == ChatMessage.STATUS_COMPLETED:
            status = ChatMessage.STATUS_CANCELLED
            error_message = "用户已取消"

        # 刷新会话活跃时间，会话列表按它倒序排列
        session.updated_at = datetime.now()
        final_answer = AgentService._finalize_assistant(
            assistant, answer_parts, sources, citation_filter, status, error_message)

        try:
            if status == ChatMessage.STATUS_FAILED:
                yield AgentService._sse({"type": "error", "msg": error_message})
            # 只有完成才发 sources；失败/取消不发 sources，前端靠刷新恢复真实状态。
            if status == ChatMessage.STATUS_COMPLETED:
                yield AgentService._sse({
                    "type": "sources",
                    "sources": sources,
                    "answer": final_answer,
                    "retrieval_query": retrieval_query,
                    "query_rewrite": rewrite.to_dict(),
                })
            yield AgentService._sse({
                "type": "done",
                "message_id": assistant.id,
                "status": status,
            })
        finally:
            ChatGenerationRegistry.release(session_id)
