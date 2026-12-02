"""
向量库服务：封装 Chroma 向量数据库和 Ollama 嵌入模型。

每个文本片段写入时都带上 metadata：
    kb_id     所属知识库ID，用于按知识库过滤检索
    doc_id    所属文档ID，用于删除或重建某个文档的向量
    file_name 文件名，用于在回答中展示引用来源
    version   文档内索引版本号
    ver_key   "{doc_id}:v{version}"，T04a 实测的候选阶段版本过滤键
    chunk_id  稳定片段 ID，"{doc_id}:v{version}:c{seq}"
    seq       片段在本版本内的顺序号

检索的向量路径和关键词路径都在 Chroma 查询阶段用 ver_key 过滤；有效版本集合
为空时直接返回 []，不能把空列表传给 Chroma 的 $in/ids（会抛 ValueError）。
"""
import logging
import re
import time
from collections.abc import Callable, Sequence

from langchain_chroma import Chroma
from langchain_core.documents import Document as LCDocument
from langchain_ollama import OllamaEmbeddings

from config import Config
from services.index_version_service import IndexVersionService

logger = logging.getLogger(__name__)

# 每批向量化的片段数和单批最多尝试次数
EMBED_BATCH_SIZE = 64
EMBED_RETRIES = 3


class VectorStore:
    """Chroma 向量库的单例封装，首次使用时才初始化，避免启动时就连接 Ollama。"""

    _instance: Chroma | None = None

    @classmethod
    def get(cls) -> Chroma:
        """
        获取 Chroma 实例（懒加载单例）。

        :return: langchain_chroma.Chroma 对象
        """
        if cls._instance is None:
            embeddings = OllamaEmbeddings(
                model=Config.EMBEDDING_MODEL,
                base_url=Config.OLLAMA_BASE_URL,
            )
            cls._instance = Chroma(
                collection_name=Config.CHROMA_COLLECTION,
                embedding_function=embeddings,
                persist_directory=Config.CHROMA_DIR,
                # 使用余弦距离，相似度分数更直观（越接近 1 越相似）
                collection_metadata={"hnsw:space": "cosine"},
            )
        return cls._instance

    @classmethod
    def add_chunks(cls, chunks: list[LCDocument],
                   on_progress: Callable[[int, int], None] | None = None,
                   ids: Sequence[str] | None = None) -> int:
        """
        把切分好的文本片段分批向量化后写入 Chroma，单批失败会重试。

        传入稳定 ID 时使用 upsert 语义：同一文档、版本、片段的重复写入会覆盖
        同一行，而不是新增重复片段。分批重试也依赖这一点。

        :param chunks: LangChain Document 列表，metadata 中需包含 kb_id、doc_id、file_name
        :param on_progress: 进度回调，每写完一批调用 on_progress(已写入数量, 总数)
        :param ids: 与 chunks 等长的稳定片段 ID；None 时由 Chroma 生成
        :return: 写入的片段数量
        """
        if not chunks:
            return 0
        if ids is not None:
            ids = list(ids)
            if len(ids) != len(chunks):
                raise ValueError("stable chunk ids must match chunks length")
            if len(set(ids)) != len(ids):
                raise ValueError("stable chunk ids must be unique")
        # 分批写入：一次把上千个片段交给 Ollama 嵌入，单个请求要处理几十秒，
        # 期间模型可能被调度器换出，请求会以 400（/tokenize 连接被拒绝）失败
        for start in range(0, len(chunks), EMBED_BATCH_SIZE):
            batch = chunks[start:start + EMBED_BATCH_SIZE]
            batch_ids = ids[start:start + EMBED_BATCH_SIZE] if ids is not None else None
            for attempt in range(1, EMBED_RETRIES + 1):
                try:
                    if batch_ids is None:
                        cls.get().add_documents(batch)
                    else:
                        cls.get().add_documents(batch, ids=batch_ids)
                    break
                except Exception as e:  # noqa: BLE001 Ollama 临时不可用时重试，最后一次仍失败才抛出
                    if attempt == EMBED_RETRIES:
                        raise
                    logger.warning("写入向量库失败，第 %s 次重试（%s/%s）：%s",
                                   attempt, start, len(chunks), e)
                    time.sleep(2 * attempt)
            if on_progress:
                on_progress(min(start + EMBED_BATCH_SIZE, len(chunks)), len(chunks))
        return len(chunks)

    @staticmethod
    def build_candidate_filter(kb_id: int | None,
                               version_keys: Sequence[str],
                               doc_ids: Sequence[int] | None = None) -> dict | None:
        """
        构造候选阶段过滤条件。空有效集合返回 None，调用方必须直接返回 []。

        向量 query 和关键词 get 共用同一个条件构造，保证两条路径的版本规则一致。
        ``doc_ids=None`` 表示不按文档限制；显式空列表返回 None，和空版本集合一样
        由调用方在访问 Chroma 前短路。
        """
        keys = list(version_keys)
        if not keys:
            return None
        if doc_ids is not None:
            doc_ids = list(doc_ids)
            if not doc_ids:
                return None
        clauses: list[dict] = []
        if kb_id is not None:
            clauses.append({"kb_id": kb_id})
        clauses.append({"ver_key": {"$in": keys}})
        if doc_ids is not None:
            clauses.append({"doc_id": {"$in": doc_ids}})
        return clauses[0] if len(clauses) == 1 else {"$and": clauses}

    @classmethod
    def delete_by_doc(cls, doc_id: int) -> None:
        """
        删除某个文档的全部向量片段（所有版本）。

        :param doc_id: 文档ID
        """
        cls.get().delete(where={"doc_id": doc_id})

    @classmethod
    def delete_by_version(cls, doc_id: int, version_no: int) -> None:
        """
        按 doc_id + ver_key 定向删除一个版本的片段，绝不影响该文档的 active 版本。
        """
        ver_key = IndexVersionService.ver_key(doc_id, version_no)
        cls.get().delete(where={"$and": [{"doc_id": doc_id}, {"ver_key": ver_key}]})

    @classmethod
    def inspect_version(cls, ver_key: str) -> dict:
        """
        读取一个版本的全部行，供切换前校验片段数、稳定 ID 和 metadata。
        """
        result = cls.get().get(where={"ver_key": ver_key},
                               include=["metadatas"])
        metadatas = result.get("metadatas") or []
        return {
            "ids": list(result.get("ids") or []),
            "metadatas": list(metadatas),
            "count": len(result.get("ids") or []),
        }

    @classmethod
    def count_version(cls, ver_key: str) -> int:
        """只数一个版本的片段数，用于切换事务前的 Chroma 校验。"""
        result = cls.get().get(where={"ver_key": ver_key}, include=[])
        return len(result.get("ids") or [])

    @classmethod
    def list_doc_chunks(cls, doc_id: int) -> dict:
        """
        读取一个文档当前所有 Chroma 行（不区分版本），供旧索引迁移回填 metadata。
        """
        result = cls.get().get(where={"doc_id": doc_id},
                               include=["metadatas", "documents"])
        return {
            "ids": list(result.get("ids") or []),
            "metadatas": list(result.get("metadatas") or []),
            "documents": list(result.get("documents") or []),
        }

    @classmethod
    def get_chunk_metadata(cls, ids: Sequence[str]) -> dict[str, dict]:
        """Read metadata only, without loading document text."""
        ids = list(dict.fromkeys(str(value) for value in ids if value))
        if not ids:
            return {}
        result = cls.get().get(ids=ids, include=["metadatas"])
        return dict(zip(result.get("ids") or [], result.get("metadatas") or []))

    @classmethod
    def get_chunks(cls, chunk_ids: Sequence[str]) -> dict[str, dict]:
        """按稳定 chunk_id 批量读取片段；不存在的 ID 不会出现在结果中。

        只用于有界、已授权的文档摘录读取（如 WeChat 桥接的摘要兜底），调用方仍须
        校验 metadata 的 doc_id / ver_key，不能只凭 ID 放行。
        """
        ids = [str(chunk_id) for chunk_id in chunk_ids if chunk_id]
        if not ids:
            return {}
        result = cls.get().get(ids=ids, include=["metadatas", "documents"])
        rows = list(result.get("ids") or [])
        documents = list(result.get("documents") or [])
        metadatas = list(result.get("metadatas") or [])
        return {
            chunk_id: {
                "id": chunk_id,
                "content": documents[index] if index < len(documents) and documents[index] else "",
                "metadata": metadatas[index] if index < len(metadatas) and metadatas[index] else {},
            }
            for index, chunk_id in enumerate(rows)
        }

    @classmethod
    def get_chunk(cls, chunk_id: str) -> dict | None:
        """按稳定 chunk_id 读取一条片段；不存在时返回 None。

        T09 的 chunk_get 会再校验归属知识库和当前 active 版本，不能只凭 ID 放行。
        """
        return cls.get_chunks([chunk_id]).get(str(chunk_id))

    @classmethod
    def update_metadata(cls, ids: Sequence[str], metadatas: Sequence[dict]) -> None:
        """
        只更新 metadata，不重算 embedding。T04a 已验证该方式不会改变原文和向量。

        旧索引迁移用它回填 ver_key/chunk_id/version/seq；新写入仍走 add_documents。
        """
        ids = list(ids)
        metadatas = list(metadatas)
        if len(ids) != len(metadatas):
            raise ValueError("ids and metadatas must have the same length")
        # langchain_chroma 的公开 update_documents 需要重新提供 Document，会触发
        # embedding；这里只需要 metadata，直接复用底层 collection.update。
        # 分批提交，避免真实语料一次回填过大。
        store = cls.get()
        for start in range(0, len(ids), EMBED_BATCH_SIZE):
            store._collection.update(
                ids=ids[start:start + EMBED_BATCH_SIZE],
                metadatas=metadatas[start:start + EMBED_BATCH_SIZE],
            )

    @classmethod
    def search(cls, query: str, k: int, kb_id: int | None = None,
               version_keys: Sequence[str] | None = None,
               doc_ids: Sequence[int] | None = None) -> list[tuple[LCDocument, float]]:
        """
        相似度检索，候选阶段按有效版本过滤。

        :param query: 查询文本
        :param k: 返回条数
        :param kb_id: 指定知识库ID时只在该库内检索，None 表示检索全部
        :param version_keys: 本轮共享的有效版本键；None 时自行读取当前快照
        :param doc_ids: 指定文档ID集合时只在这些文档内检索；空列表直接返回 []
        :return: [(片段, 相似度分数)] 列表，分数范围 0~1，越大越相似
        """
        if version_keys is None:
            version_keys = IndexVersionService.current_keys(kb_id, doc_ids=doc_ids)
        search_filter = cls.build_candidate_filter(kb_id, version_keys, doc_ids=doc_ids)
        if search_filter is None:
            return []
        return cls.get().similarity_search_with_relevance_scores(
            query, k=k, filter=search_filter)

    @classmethod
    def keyword_search(cls, term: str, limit: int, kb_id: int | None = None,
                       version_keys: Sequence[str] | None = None,
                       doc_ids: Sequence[int] | None = None) -> list[LCDocument]:
        """
        查找原文中包含某个关键词的片段（不区分大小写），用于补充向量检索。

        向量检索对 jQuery、10005、CR-14 这类专有名词和编号不敏感，包含它们的片段可能排得很靠后；
        这里直接匹配原文，保证这类片段能进入候选。关键词路径同样在 get 的候选阶段
        使用 ver_key 过滤，空有效集合直接返回 []。

        :param term: 关键词
        :param limit: 最多返回条数，调用方可传入“阈值 + 1”来判断关键词是否足够专一
        :param kb_id: 指定知识库ID时只在该库内检索
        :param version_keys: 本轮共享的有效版本键；None 时自行读取当前快照
        :param doc_ids: 指定文档ID集合时只在这些文档内检索；空列表直接返回 []
        :return: 命中的片段
        """
        if version_keys is None:
            version_keys = IndexVersionService.current_keys(kb_id, doc_ids=doc_ids)
        candidate_filter = cls.build_candidate_filter(kb_id, version_keys, doc_ids=doc_ids)
        if candidate_filter is None:
            return []
        result = cls.get().get(
            where=candidate_filter,
            where_document={"$regex": "(?i)" + re.escape(term)},
            include=["documents", "metadatas"],
            limit=limit,
        )
        return [LCDocument(page_content=text, metadata=meta)
                for text, meta in zip(result["documents"], result["metadatas"])]
