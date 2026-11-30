"""
旧索引迁移服务：为 T04b 之前的文档建立 v1 版本并回填 Chroma metadata。

迁移原则（与 T04a 实测一致）：
* 现有 Chroma 行保留原 opaque ID 作为 ``chunk_id``，只更新 metadata，不重算向量；
* 回填 ``ver_key = "{doc_id}:v1"``、``version=1``、``seq``、``chunk_id``；
* 先回填并校验 Chroma，再在单个 MySQL 事务中创建/确认 v1 并设置 active 指针；
* 可重入：已回填的行保持原 seq，重复执行不会新增版本或重复片段；
* 迁移失败时 active 指针保持为空，新读路径会短路返回空，旧代码仍可按原 metadata 工作；
* 回滚只能切回仍保留片段的版本；片段已清理时必须重建。

本模块不自动执行真实迁移；生产迁移由维护窗口中的脚本调用，并先备份。
"""
from __future__ import annotations

from dataclasses import dataclass

from extensions import db
from models import Document, DocumentVersion
from services.index_version_service import IndexVersionService
from services.vector_store import VectorStore


@dataclass
class MigrationResult:
    """单文档迁移结果，便于脚本和隔离验证输出。"""

    doc_id: int
    status: str
    version_no: int | None = None
    chunks: int = 0
    backfilled: int = 0
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "doc_id": self.doc_id,
            "status": self.status,
            "version_no": self.version_no,
            "chunks": self.chunks,
            "backfilled": self.backfilled,
            "detail": self.detail,
        }


class IndexMigrationService:
    """T04b 旧数据迁移与回滚。"""

    @staticmethod
    def _active_version(doc: Document) -> DocumentVersion | None:
        if doc.active_version_id is None:
            return None
        return db.session.get(DocumentVersion, doc.active_version_id)

    @classmethod
    def migrate_document(cls, doc_id: int, dry_run: bool = False) -> MigrationResult:
        """
        迁移单个文档。dry_run 只计算需要回填的行，不写 Chroma/MySQL。
        """
        doc = db.session.get(Document, doc_id)
        if doc is None:
            raise ValueError(f"文档 {doc_id} 不存在")

        active = cls._active_version(doc)
        if active is not None:
            if not active.is_complete:
                raise RuntimeError(
                    f"文档 {doc_id} 的 active 版本 {active.ver_key} 不完整，"
                    "拒绝在迁移中覆盖"
                )
            actual = VectorStore.count_version(active.ver_key)
            if actual != active.expected_chunk_count:
                raise RuntimeError(
                    f"文档 {doc_id} 的 active 版本 {active.ver_key} 片段数为 "
                    f"{actual}/{active.expected_chunk_count}，请先检查索引"
                )
            return MigrationResult(
                doc_id=doc_id, status="already_migrated",
                version_no=active.version_no, chunks=actual,
                detail="active 版本完整，跳过",
            )

        rows = VectorStore.list_doc_chunks(doc_id)
        ids = rows["ids"]
        metadatas = rows["metadatas"]
        if not ids:
            if doc.chunk_count:
                raise RuntimeError(
                    f"文档 {doc_id} 记录 chunk_count={doc.chunk_count}，"
                    "但 Chroma 中没有片段；请先重建索引"
                )
            return MigrationResult(
                doc_id=doc_id, status="no_index", chunks=0,
                detail="文档没有索引片段，首次重建时会创建 v1",
            )
        if doc.chunk_count not in (0, len(ids)):
            raise RuntimeError(
                f"文档 {doc_id} chunk_count={doc.chunk_count} 与 Chroma "
                f"片段数={len(ids)} 不一致；拒绝迁移"
            )

        version_no = 1
        ver_key = IndexVersionService.ver_key(doc_id, version_no)
        updates: list[tuple[str, dict]] = []
        used_chunk_ids: set[str] = set()
        used_seqs: set[int] = set()

        # 按 Chroma ID 排序，保证没有 chunk_id 的旧行分配 seq 时可重入。
        ordered = sorted(zip(ids, metadatas), key=lambda item: str(item[0]))
        for chroma_id, raw_metadata in ordered:
            metadata = dict(raw_metadata or {})
            existing_key = metadata.get("ver_key")
            if existing_key is not None and existing_key != ver_key:
                raise RuntimeError(
                    f"文档 {doc_id} 的片段 {chroma_id} 已有其他版本键 {existing_key}；"
                    "拒绝混合迁移"
                )
            chunk_id = str(metadata.get("chunk_id") or chroma_id)
            if chunk_id in used_chunk_ids:
                raise RuntimeError(f"文档 {doc_id} 出现重复 chunk_id：{chunk_id}")
            used_chunk_ids.add(chunk_id)

            seq = metadata.get("seq")
            if (not isinstance(seq, int) or isinstance(seq, bool)
                    or seq < 0 or seq >= len(ordered) or seq in used_seqs):
                seq = next(i for i in range(len(ordered)) if i not in used_seqs)
            used_seqs.add(seq)

            new_metadata = {
                **metadata,
                "kb_id": int(metadata.get("kb_id", doc.kb_id)),
                "doc_id": int(doc_id),
                "file_name": metadata.get("file_name", doc.file_name),
                "version": version_no,
                "ver_key": ver_key,
                "chunk_id": chunk_id,
                "seq": seq,
            }
            if new_metadata != metadata:
                updates.append((str(chroma_id), new_metadata))

        if used_seqs != set(range(len(ordered))):
            raise RuntimeError(
                f"文档 {doc_id} 的旧片段序号无法覆盖 0..{len(ordered) - 1}："
                f"{sorted(used_seqs)}"
            )

        if dry_run:
            return MigrationResult(
                doc_id=doc_id, status="dry_run", version_no=version_no,
                chunks=len(ids), backfilled=len(updates),
                detail="未写 Chroma/MySQL",
            )

        if updates:
            VectorStore.update_metadata([item[0] for item in updates],
                                        [item[1] for item in updates])

        # 回填后必须能按 ver_key 读回全部片段，且稳定 ID 集合一致。
        stats = VectorStore.inspect_version(ver_key)
        actual_ids = {str(value) for value in stats.get("ids") or []}
        if stats.get("count") != len(ids) or actual_ids != {str(v) for v in ids}:
            raise RuntimeError(
                f"文档 {doc_id} 回填后 ver_key={ver_key} 的片段数为 "
                f"{stats.get('count')}/{len(ids)}，迁移未完成"
            )

        version = (DocumentVersion.query
                   .filter_by(doc_id=doc_id, version_no=version_no)
                   .first())
        if version is None:
            version = DocumentVersion(
                doc_id=doc_id,
                version_no=version_no,
                status=DocumentVersion.STATUS_READY,
                chunk_count=len(ids),
                expected_chunk_count=len(ids),
            )
            db.session.add(version)
            db.session.flush()
        else:
            if version.status == DocumentVersion.STATUS_RETIRED:
                raise RuntimeError(
                    f"文档 {doc_id} 的 v{version_no} 已 retired，拒绝把迁移结果复活为 active"
                )
            version.status = DocumentVersion.STATUS_READY
            version.chunk_count = len(ids)
            version.expected_chunk_count = len(ids)
            version.error_msg = ""

        doc.active_version_id = version.id
        doc.index_generation = int(doc.index_generation or 0) + 1
        doc.chunk_count = len(ids)
        db.session.commit()
        return MigrationResult(
            doc_id=doc_id, status="migrated", version_no=version_no,
            chunks=len(ids), backfilled=len(updates),
            detail="已回填 metadata 并切换 active_version_id",
        )

    @classmethod
    def rollback_document(cls, doc_id: int, version_no: int) -> DocumentVersion:
        """
        把 active 指针切回仍保留片段的旧版本。切换前 IndexVersionService 会
        校验 MySQL 计数和 Chroma 实际片段数；旧版本已清理时抛错要求重建。
        """
        return IndexVersionService.rollback_to_version(doc_id, version_no)
