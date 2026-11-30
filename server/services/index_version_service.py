"""
索引版本服务：把 MySQL 的“每文档有效版本”映射成 Chroma 候选过滤条件。

T04a 已实测的规则：
* Chroma 每个片段带 ``ver_key = "{doc_id}:v{version_no}"``，检索时用
  ``{"ver_key": {"$in": [...]}}`` 在候选阶段过滤，不能先取 top-k 再事后剔除；
* 有效版本集合为空时必须在调用 Chroma 前直接返回空，空 ``$in`` 会抛 ValueError；
* MySQL 与 Chroma 没有跨库原子事务，顺序必须是“先把候选完整写入并校验，
  再在单个 MySQL 事务中切换 active 指针”，失败残片靠有效过滤隐藏。

本模块只做 MySQL 侧的状态和快照；Chroma 写入/清理由 VectorStore 和
DocumentService 编排，避免两个服务互相导入。
"""
from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import and_, func, or_, select

from extensions import db
from models import Document, DocumentVersion

logger = logging.getLogger(__name__)

# 回滚前必须能确认旧版本片段仍在；已清理时只能重建。
ROLLBACK_REQUIRES_REINDEX = "旧版本片段已清理或不存在，不能只改指针回滚，请先重建该版本"


class VersionConflictError(RuntimeError):
    """active 指针或 generation 已被其他执行器改变。"""


class IndexIncompleteError(RuntimeError):
    """MySQL 计数或 Chroma 实际片段数与版本预期不一致。"""


@dataclass(frozen=True)
class VersionSnapshot:
    """
    一轮召回共享的有效版本快照。

    ``version_keys`` 直接用于向量和关键词两条路径的候选过滤；
    ``generations`` 用于检索结束前的复检，识别本轮读取期间是否发生了切换。
    """

    version_keys: tuple[str, ...]
    generations: dict[int, int] = field(default_factory=dict)
    active_versions: dict[int, int] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not self.version_keys


class IndexVersionService:
    """索引版本生命周期、有效版本快照和事务切换。"""

    # ------------------------------------------------------------------
    # 稳定 ID
    # ------------------------------------------------------------------
    @staticmethod
    def ver_key(doc_id: int, version_no: int) -> str:
        """T04a 实测的标量复合版本键。"""
        return f"{doc_id}:v{version_no}"

    @staticmethod
    def stable_chunk_id(doc_id: int, version_no: int, seq: int) -> str:
        """由文档、版本、片段序号构造稳定 ID；重试写入同一片段会覆盖同一行。"""
        return f"{doc_id}:v{version_no}:c{seq}"

    # ------------------------------------------------------------------
    # 版本生命周期
    # ------------------------------------------------------------------
    @classmethod
    def begin_version(cls, doc: Document, expected_chunk_count: int) -> DocumentVersion:
        """
        为本次写入创建 writing 版本。版本号在文档内递增，失败重试会得到新版本号，
        旧 active 版本不受影响。
        """
        if expected_chunk_count <= 0:
            raise ValueError("索引版本没有可写入的片段")
        max_no = (db.session.query(func.max(DocumentVersion.version_no))
                  .filter(DocumentVersion.doc_id == doc.id)
                  .scalar()) or 0
        version = DocumentVersion(
            doc_id=doc.id,
            version_no=int(max_no) + 1,
            status=DocumentVersion.STATUS_WRITING,
            chunk_count=0,
            expected_chunk_count=expected_chunk_count,
        )
        db.session.add(version)
        db.session.commit()
        return version

    @classmethod
    def mark_ready(cls, version: DocumentVersion) -> None:
        """完整校验通过后把 writing 版本标记为 ready；此时仍不移动 active 指针。"""
        if version.chunk_count != version.expected_chunk_count:
            raise IndexIncompleteError(
                f"版本 {version.ver_key} 片段数不一致："
                f"{version.chunk_count}/{version.expected_chunk_count}"
            )
        version.status = DocumentVersion.STATUS_READY
        version.error_msg = ""
        db.session.commit()

    @classmethod
    def abort_version(cls, doc_id: int, version_id: int, message: str) -> None:
        """
        失败清理：按 doc_id + ver_key 删除新版本残片，再把版本标记为 failed。
        绝不清除当前 active 版本；删除 Chroma 失败时保留 failed 行，供停机维护重试。
        """
        from services.vector_store import VectorStore  # 延迟导入，避免服务循环依赖

        version = db.session.get(DocumentVersion, version_id)
        if version is None:
            return
        doc = db.session.get(Document, doc_id)
        if doc is not None and doc.active_version_id == version.id:
            logger.error("拒绝清理当前 active 版本：doc_id=%s version=%s",
                         doc_id, version.version_no)
            return
        try:
            VectorStore.delete_by_version(doc_id, version.version_no)
        except Exception as exc:  # noqa: BLE001 清理失败不能覆盖原始异常，残片由有效过滤隐藏
            logger.warning("清理失败版本 %s 的 Chroma 残片失败：%s",
                           version.ver_key, exc)
        version = db.session.get(DocumentVersion, version_id)
        if version is not None:
            version.status = DocumentVersion.STATUS_FAILED
            version.error_msg = str(message)[:500]
            db.session.commit()

    # ------------------------------------------------------------------
    # 有效版本快照
    # ------------------------------------------------------------------
    @classmethod
    def capture_snapshot(cls, kb_id: int | None = None,
                         doc_ids: Sequence[int] | None = None) -> VersionSnapshot:
        """
        读取当前有效版本映射。一次召回只调用一次，向量和关键词路径共用这个快照。

        只有同时满足以下条件才有效：
        * Document.active_version_id 指向该版本；
        * 版本状态是 ready；
        * chunk_count == expected_chunk_count 且大于 0。

        ``doc_ids=None`` 表示不按文档限制；显式传入空列表表示“限定文档”但集合为空，
        直接返回空快照，调用方必须在访问 Chroma 前短路，不能把空 ``$in`` 传给 Chroma。
        """
        if doc_ids is not None:
            doc_ids = list(dict.fromkeys(int(doc_id) for doc_id in doc_ids))
            if not doc_ids:
                return VersionSnapshot(version_keys=())

        statement = (
            select(Document.id, Document.index_generation,
                   DocumentVersion.version_no)
            .join(
                DocumentVersion,
                and_(
                    DocumentVersion.id == Document.active_version_id,
                    DocumentVersion.doc_id == Document.id,
                ),
            )
            .where(
                DocumentVersion.status == DocumentVersion.STATUS_READY,
                DocumentVersion.expected_chunk_count > 0,
                DocumentVersion.chunk_count == DocumentVersion.expected_chunk_count,
            )
        )
        if kb_id is not None:
            statement = statement.where(Document.kb_id == kb_id)
        if doc_ids is not None:
            statement = statement.where(Document.id.in_(doc_ids))
        # 与 snapshot_is_stale 一样使用独立连接，避免 MySQL REPEATABLE READ
        # 让同一请求一直复用旧快照；快照读取本身是只读的。
        with db.engine.connect() as connection:
            rows = connection.execute(statement.order_by(Document.id)).all()

        keys = tuple(cls.ver_key(doc_id, version_no)
                     for doc_id, _generation, version_no in rows)
        generations = {doc_id: generation for doc_id, generation, _version in rows}
        active_versions = {doc_id: version_no for doc_id, _generation, version_no in rows}
        return VersionSnapshot(version_keys=keys, generations=generations,
                               active_versions=active_versions)

    @classmethod
    def current_keys(cls, kb_id: int | None = None,
                     doc_ids: Sequence[int] | None = None) -> tuple[str, ...]:
        """给未显式传快照的调用方（脚本/探针）使用，仍然遵守同一有效版本规则。"""
        return cls.capture_snapshot(kb_id, doc_ids=doc_ids).version_keys

    @classmethod
    def snapshot_is_stale(cls, snapshot: VersionSnapshot) -> bool:
        """
        只比较快照中已有的文档。文档被删除或 generation 改变都算变化。
        在途旧键查询本身是安全的（旧片段保留），复检用于避免把旧版本当成新结果返回。

        使用独立连接而不是当前 session：MySQL 默认 REPEATABLE READ 下，同一事务
        会一直看到 capture 时的快照，无法发现其他连接刚提交的切换。
        """
        if not snapshot.generations:
            return False
        statement = (
            select(Document.id, Document.index_generation)
            .where(Document.id.in_(list(snapshot.generations)))
        )
        with db.engine.connect() as connection:
            rows = connection.execute(statement).all()
        current = {doc_id: generation for doc_id, generation in rows}
        return current != snapshot.generations

    # ------------------------------------------------------------------
    # 切换
    # ------------------------------------------------------------------
    @classmethod
    def validate_version_chunks(cls, version: DocumentVersion) -> dict:
        """
        切换/回滚前的完整 Chroma 校验：片段数、ver_key、稳定 chunk_id、
        seq 唯一且覆盖 0..expected-1。任何异常都拒绝移动 active 指针。
        """
        from services.vector_store import VectorStore  # 延迟导入

        stats = VectorStore.inspect_version(version.ver_key)
        if stats.get("count") != version.expected_chunk_count:
            raise IndexIncompleteError(
                f"版本 {version.ver_key} 的 Chroma 片段数为 {stats.get('count')}，"
                f"预期 {version.expected_chunk_count}；拒绝切换"
            )
        chunk_ids: set[str] = set()
        seqs: set[int] = set()
        for metadata in stats.get("metadatas") or []:
            metadata = metadata or {}
            chunk_id = metadata.get("chunk_id")
            seq = metadata.get("seq")
            if metadata.get("ver_key") != version.ver_key:
                raise IndexIncompleteError(
                    f"版本 {version.ver_key} 包含错误 ver_key：{metadata.get('ver_key')}"
                )
            if not chunk_id or chunk_id in chunk_ids:
                raise IndexIncompleteError(
                    f"版本 {version.ver_key} 的 chunk_id 缺失或重复：{chunk_id!r}"
                )
            if (not isinstance(seq, int) or isinstance(seq, bool)
                    or seq < 0 or seq >= version.expected_chunk_count or seq in seqs):
                raise IndexIncompleteError(
                    f"版本 {version.ver_key} 的片段序号非法或重复：{seq!r}"
                )
            chunk_ids.add(chunk_id)
            seqs.add(seq)
        if seqs != set(range(version.expected_chunk_count)):
            raise IndexIncompleteError(
                f"版本 {version.ver_key} 的片段序号不完整：{sorted(seqs)}"
            )
        return stats

    @classmethod
    def activate_version(cls, doc: Document, version: DocumentVersion,
                         expected_generation: int,
                         publish_guard=None) -> bool:
        """
        完整校验后，在单个 MySQL 事务中切换 active 指针并递增 generation。

        Chroma 校验在事务之前完成；事务只做短小的 MySQL 更新。返回 False 表示
        目标已经是 active（幂等重试），True 表示完成一次切换。

        :param publish_guard: T05 可选的发布守卫。它会在同一个 SQLAlchemy 事务中
            执行条件 UPDATE 校验任务 worker/generation/租约；失败抛异常后，本次
            active 切换和文档状态都不会提交。旧执行代次因此不能发布索引。
        """
        if version.status not in (DocumentVersion.STATUS_READY,
                                  DocumentVersion.STATUS_RETIRED):
            raise IndexIncompleteError(
                f"版本 {version.ver_key} 状态为 {version.status}，不可切换"
            )
        if version.expected_chunk_count <= 0 or version.chunk_count != version.expected_chunk_count:
            raise IndexIncompleteError(
                f"版本 {version.ver_key} 的 MySQL 计数不完整："
                f"{version.chunk_count}/{version.expected_chunk_count}"
            )
        cls.validate_version_chunks(version)

        # 发布守卫只更新任务行，不 commit；紧接着的 active 指针更新与它在同一事务提交。
        # 旧代次在这里失败时，Chroma 里即使有完整片段也不会变成有效版本。
        if publish_guard is not None:
            publish_guard()

        old_active_id = doc.active_version_id
        if old_active_id == version.id:
            # 调用方可能已经更新了文档状态/计数，幂等返回前把它们提交。
            db.session.commit()
            return False

        conditions = [
            Document.id == doc.id,
            Document.index_generation == expected_generation,
        ]
        if old_active_id is None:
            conditions.append(Document.active_version_id.is_(None))
        else:
            conditions.append(Document.active_version_id == old_active_id)

        rowcount = (
            db.session.query(Document)
            .filter(*conditions)
            .update(
                {
                    Document.active_version_id: version.id,
                    Document.index_generation: Document.index_generation + 1,
                },
                synchronize_session=False,
            )
        )
        if rowcount != 1:
            db.session.rollback()
            raise VersionConflictError(
                f"文档 {doc.id} 的 active 指针或 generation 已变化，拒绝切换"
            )

        if old_active_id is not None:
            old = db.session.get(DocumentVersion, old_active_id)
            if old is not None and old.status == DocumentVersion.STATUS_READY:
                old.status = DocumentVersion.STATUS_RETIRED
        version.status = DocumentVersion.STATUS_READY
        db.session.commit()

        # 显式同步内存对象；上面用了 synchronize_session=False。
        doc.active_version_id = version.id
        doc.index_generation = expected_generation + 1
        return True

    @classmethod
    def rollback_to_version(cls, doc_id: int, version_no: int) -> DocumentVersion:
        """
        回滚 active 指针到仍在的旧版本。切换前会校验 Chroma 片段数；
        旧版本已被清理时拒绝回滚，必须先重建。
        """
        doc = db.session.get(Document, doc_id)
        if doc is None:
            raise ValueError(f"文档 {doc_id} 不存在")
        version = (DocumentVersion.query
                   .filter_by(doc_id=doc_id, version_no=version_no)
                   .first())
        if version is None:
            raise IndexIncompleteError(ROLLBACK_REQUIRES_REINDEX)
        if doc.active_version_id == version.id:
            return version
        cls.activate_version(doc, version, doc.index_generation)
        return version

    # ------------------------------------------------------------------
    # 启动恢复
    # ------------------------------------------------------------------
    @classmethod
    def recover_incomplete_versions(cls) -> int:
        """
        单进程启动时调用：清理崩溃遗留的 writing 版本、“ready 但从未 active”的候选，
        以及失败后 Chroma 清理没有成功的 failed 版本残片。
        只有停机/启动时没有任务在跑，才不会误删正在写入的版本。
        """
        from services.vector_store import VectorStore  # 延迟导入

        rows = (
            db.session.query(DocumentVersion)
            .join(Document, Document.id == DocumentVersion.doc_id)
            .filter(
                DocumentVersion.status.in_((DocumentVersion.STATUS_WRITING,
                                             DocumentVersion.STATUS_READY,
                                             DocumentVersion.STATUS_FAILED)),
                or_(Document.active_version_id.is_(None),
                    Document.active_version_id != DocumentVersion.id),
            )
            .all()
        )
        cleaned = 0
        for version in rows:
            try:
                VectorStore.delete_by_version(version.doc_id, version.version_no)
            except Exception as exc:  # noqa: BLE001 启动恢复不能因清理失败阻塞服务
                logger.warning("启动清理候选版本 %s 失败，保留 failed 记录待维护清理：%s",
                               version.ver_key, exc)
            version.status = DocumentVersion.STATUS_FAILED
            if not version.error_msg:
                version.error_msg = "服务启动时清理未完成的候选版本"
            cleaned += 1
        if cleaned:
            db.session.commit()
            logger.warning("启动清理了 %s 个未完成候选版本", cleaned)
        return cleaned
