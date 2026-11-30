"""
文档服务：负责文件保存、内容解析、文本切分和向量化入库。

处理流程：上传文件 → 保存到 uploads 目录 → 写入 t_document（待处理）
         → 解析出纯文本 → 切分成片段 → 创建 writing 索引版本
         → 写入 Chroma 并校验完整性 → 单事务切换 active_version_id
         → 更新状态为已向量化

重试/失败规则：
* 每次尝试分配新的 version_no，旧 active 版本始终保留；
* 新版本只有全部片段写入且校验通过后才允许切换；
* 失败时按 doc_id + ver_key 清理新版本残片，active 指针不动；
* 已切换的旧版本标记 retired，保留到停机维护时清理。
"""
import hashlib
import logging
import os
import shutil
import threading
import uuid
from contextlib import contextmanager

import anydoc
import pymupdf
import pymupdf4llm
from docx import Document as DocxDocument
from docx.table import Table
from langchain_core.documents import Document as LCDocument
from sqlalchemy import text
from utils.text_splitter import split_markdown, txt_to_markdown

from config import BASE_DIR, Config
from extensions import db
from models import Document, DocumentVersion
from services import ocr_service
from services.image_service import ImageService
from services.index_version_service import IndexIncompleteError, IndexVersionService
from services.task_errors import TaskError, TaskOwnershipLost
from services.vector_store import VectorStore

logger = logging.getLogger(__name__)

# 同一知识库字节级去重的原子区：MySQL 用 GET_LOCK，离线/测试方言用进程锁。
_DEDUP_LOCK = threading.Lock()
_DEDUP_LOCK_TIMEOUT_SECONDS = 5


def _dedup_lock_name() -> str:
    return f"{Config.DB_NAME}:document_dedup"[:64]


@contextmanager
def _dedup_lock():
    """保证“检查同知识库重复 + 保存文件 + 创建文档”的原子性。

    并发上传相同内容时，只有一个请求能创建文档并进入 OCR/索引，其余请求复用
    已创建（排队/处理中）的文档，不会重复 OCR。锁只覆盖这段短事务，不覆盖解析。
    """
    if db.engine.dialect.name == "mysql":
        name = _dedup_lock_name()
        connection = db.engine.connect()
        try:
            acquired = connection.execute(
                text("SELECT GET_LOCK(:name, :timeout)"),
                {"name": name, "timeout": _DEDUP_LOCK_TIMEOUT_SECONDS},
            ).scalar()
            if acquired != 1:
                raise TaskError("文档去重锁获取超时，请稍后重试")
            try:
                yield
            finally:
                connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
        finally:
            connection.close()
    else:
        with _DEDUP_LOCK:
            yield


class DocumentService:
    """文档相关业务逻辑。"""

    EMPTY_FILE_MESSAGE = "文件内容为空：未读取到可入库内容"
    CORRUPT_FILE_MESSAGE = "文件损坏或无法解析"
    MISSING_FILE_MESSAGE = "文件不存在或已被移除"

    @staticmethod
    def allowed_file(filename: str) -> bool:
        """
        判断文件扩展名是否允许上传。

        :param filename: 文件名
        :return: True 允许
        """
        return "." in filename and filename.rsplit(".", 1)[1].lower() in Config.ALLOWED_EXTENSIONS

    @staticmethod
    def unsupported_type_message() -> str:
        """统一的文件类型反馈，实际白名单来自 Config。"""
        supported = "、".join(sorted(Config.ALLOWED_EXTENSIONS))
        return f"文件类型不支持：仅支持 {supported}"

    @staticmethod
    def file_size_limit_message() -> str:
        """统一的文件大小反馈。"""
        limit_mb = Config.MAX_CONTENT_LENGTH / (1024 * 1024)
        return f"文件大小超过限制：最大 {limit_mb:g}MB"

    @classmethod
    def _validate_file_for_index(cls, abs_path: str, file_type: str) -> None:
        """入库前统一检查类型、存在性、大小和空文件，避免各解析器给出不一致反馈。"""
        normalized_type = (file_type or "").lower()
        if normalized_type not in Config.ALLOWED_EXTENSIONS:
            raise ValueError(cls.unsupported_type_message())
        if not os.path.isfile(abs_path):
            raise ValueError(cls.MISSING_FILE_MESSAGE)
        try:
            size = os.path.getsize(abs_path)
        except OSError as exc:
            raise ValueError(cls.MISSING_FILE_MESSAGE) from exc
        if size == 0:
            raise ValueError(cls.EMPTY_FILE_MESSAGE)
        if size > Config.MAX_CONTENT_LENGTH:
            raise ValueError(cls.file_size_limit_message())

    @staticmethod
    def sha256_stream(stream) -> str:
        """读取整个流计算 SHA-256，并把流位置恢复到开头，便于后续保存。"""
        try:
            stream.seek(0)
        except Exception as exc:  # noqa: BLE001 无法回绕的流不能安全重复读取
            raise ValueError("无法读取上传文件") from exc
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        try:
            stream.seek(0)
        except Exception:  # noqa: BLE001 恢复位置失败不影响已算好的哈希
            pass
        return digest.hexdigest()

    @staticmethod
    def find_reusable(kb_id: int, content_sha256: str) -> Document | None:
        """在同一知识库内返回可复用的文档；找不到返回 None。

        优先复用已成功索引（DONE）的“规范”文档；其次是排队/处理中（pending/
        processing）的文档，避免并发上传重复 OCR。失败和已删除的文档不参与复用，
        保证重试能创建新文档重新入库。旧数据哈希为空，不会命中，也不会被改动。
        """
        if not content_sha256:
            return None
        done = (Document.query
                .filter(Document.kb_id == kb_id,
                        Document.content_sha256 == content_sha256,
                        Document.status == Document.STATUS_DONE)
                .order_by(Document.id)
                .first())
        if done is not None:
            return done
        return (Document.query
                .filter(Document.kb_id == kb_id,
                        Document.content_sha256 == content_sha256,
                        Document.status.in_(Document.UNFINISHED))
                .order_by(Document.id)
                .first())

    @classmethod
    def _create_document(cls, file_storage, kb_id: int, user_id: int,
                         content_sha256: str) -> Document:
        """保存文件并创建文档记录（不含去重判断）。"""
        original_name = os.path.basename(file_storage.filename)
        ext = original_name.rsplit(".", 1)[1].lower()
        os.makedirs(Config.UPLOAD_DIR, exist_ok=True)

        disk_name = f"{uuid.uuid4().hex}.{ext}"
        abs_path = os.path.join(Config.UPLOAD_DIR, disk_name)
        file_storage.save(abs_path)

        doc = Document(
            kb_id=kb_id,
            file_name=original_name,
            # 存相对 server 目录的路径，统一用 / 分隔，项目换目录也能找到文件
            file_path=os.path.relpath(abs_path, BASE_DIR).replace("\\", "/"),
            file_type=ext,
            file_size=os.path.getsize(abs_path),
            content_sha256=content_sha256,
            status=Document.STATUS_PENDING,
            uploaded_by=user_id,
        )
        db.session.add(doc)
        db.session.commit()
        return doc

    @staticmethod
    def save_upload(file_storage, kb_id: int, user_id: int) -> Document:
        """
        保存上传的文件并创建文档记录（不做去重，供脚本/离线探针直接入库使用）。

        上传/导入接口请改用 :meth:`dedup_or_save`，以获得同一知识库内字节级去重。

        :param file_storage: Flask 的 FileStorage 对象
        :param kb_id: 知识库ID
        :param user_id: 上传人ID
        :return: 新建的 Document 对象
        """
        content_sha256 = DocumentService.sha256_stream(file_storage.stream)
        return DocumentService._create_document(file_storage, kb_id, user_id,
                                                content_sha256)

    @classmethod
    def dedup_or_save(cls, file_storage, kb_id: int, user_id: int,
                      content_sha256: str | None = None) -> tuple[Document, bool]:
        """同一知识库字节级去重后保存上传文件。

        与 :meth:`find_reusable` 配合，在原子区内完成“检查 + 创建”，并发上传相同
        内容时只有一个文档被创建。命中已有文档时不保存文件、不新建文档、不入队，
        因此不会触发重复 OCR/索引。

        :return: ``(document, created)``；``created=False`` 表示复用已有文档。
        """
        sha = content_sha256 or cls.sha256_stream(file_storage.stream)
        with _dedup_lock():
            # 结束请求事务里可能存在的旧快照；锁保证检查到创建之间没有其他上传插入。
            db.session.commit()
            existing = cls.find_reusable(kb_id, sha)
            if existing is not None:
                return existing, False
            doc = cls._create_document(file_storage, kb_id, user_id, sha)
            return doc, True

    @staticmethod
    def extract_text(abs_path: str, file_type: str, image_dir: str | None = None) -> str:
        """
        从文件中提取 Markdown 文本。

        :param abs_path: 文件绝对路径
        :param file_type: 扩展名 txt/md/pdf/docx/csv 等
        :param image_dir: 图片导出目录，传入时 PDF 中的图片会保存到该目录，并在 Markdown 中留下 ![](路径) 占位
        :return: 文本内容
        """
        file_type = (file_type or "").lower()
        if file_type not in Config.ALLOWED_EXTENSIONS:
            raise ValueError(DocumentService.unsupported_type_message())
        if not os.path.isfile(abs_path):
            raise ValueError(DocumentService.MISSING_FILE_MESSAGE)

        if file_type == "csv":
            # 优先按 UTF-8 读取，失败再尝试 GBK（Windows 记事本常见编码）
            try:
                with open(abs_path, "rb") as f:
                    return anydoc.to_markdown_bytes(f.read(), "csv")
            except Exception as e:  # noqa: BLE001 统一转成文件损坏反馈
                raise ValueError(
                    f"{DocumentService.CORRUPT_FILE_MESSAGE}（CSV 读取失败：{e}）") from e

        if file_type in ("md", "txt"):
            # 优先按 UTF-8 读取，失败再尝试 GBK（Windows 记事本常见编码）
            try:
                with open(abs_path, encoding="utf-8") as f:
                    text = f.read()
            except UnicodeDecodeError:
                with open(abs_path, encoding="gbk", errors="ignore") as f:
                    text = f.read()
            # txt 没有 # 标题，不转换的话整篇只有一个章节，切出的大块混着多个主题，检索时很难命中
            return txt_to_markdown(text) if file_type == "txt" else text
        if file_type in ocr_service.IMAGE_EXTENSIONS:
            return ocr_service.read_uploaded_image(abs_path)
        if file_type == "pdf":
            # anydoc 会把相邻的表格和正文合并成一张表，PDF 改用 pymupdf4llm 识别标题和表格
            # 注意：PyMuPDF 为 AGPL 协议，闭源商用需购买商业授权
            try:
                # header/footer=False 去掉每页重复的页眉页脚，避免混进正文
                return DocumentService._extract_pdf(abs_path, image_dir)
            except ocr_service.OcrError:
                raise
            except Exception as e:  # noqa: BLE001 加密、损坏等情况统一转为业务异常
                raise ValueError(
                    f"{DocumentService.CORRUPT_FILE_MESSAGE}（PDF 解析失败：{e}）") from e
        if file_type in ("doc", "docx", "docm", "xls", "xlsx", "xlsm", "xlsb",
                         "ppt", "pps", "pot", "pptx", "pptm", "ppsx", "ppsm", "odt",
                         "ods", "odp", "rtf", "epub"):
            # reader = PdfReader(abs_path)
            # print(reader.pages[0].extract_text())
            # print("=" * 30)
            # return "\n".join(page.extract_text() or "" for page in reader.pages)
            try:
                return anydoc.to_markdown(abs_path)
            except (anydoc.EncryptedError, anydoc.UnsupportedError) as error:
                # 加密或格式不受支持时仍返回清晰反馈，前端可提示用户换文件。
                raise ValueError(
                    f"{DocumentService.CORRUPT_FILE_MESSAGE}（文件已加密或格式不受支持：{error}）"
                ) from error
            except Exception as e:  # noqa: BLE001 解析库异常统一转为损坏文件反馈
                raise ValueError(
                    f"{DocumentService.CORRUPT_FILE_MESSAGE}（{file_type} 解析失败：{e}）") from e
        # if file_type == "docx":
        #     return DocumentService._extract_docx(abs_path)
        raise ValueError(DocumentService.unsupported_type_message())

    @staticmethod
    def _extract_pdf(abs_path: str, image_dir: str | None) -> str:
        options = dict(header=False, footer=False, write_images=bool(image_dir),
                       image_path=image_dir or "", use_ocr=False)
        with pymupdf.open(abs_path) as pdf:
            if pdf.needs_pass:
                raise ValueError("PDF 已加密")
            scanned = {page.number for page in pdf if ocr_service.is_scanned_page(page)}
            image_regions = {
                page.number: regions
                for page in pdf
                if page.number not in scanned and (regions := ocr_service.image_regions(page))
            }
            if not scanned and not image_regions:
                return pymupdf4llm.to_markdown(pdf, **options)

            native_pages = [index for index in range(len(pdf)) if index not in scanned]
            native = pymupdf4llm.to_markdown(
                pdf, pages=native_pages, page_chunks=True, **options
            ) if native_pages else []
            # Layout and legacy PyMuPDF4LLM use different keys for the same 1-based page.
            native_text = {}
            for chunk in native:
                metadata = chunk["metadata"]
                page_number = metadata.get("page_number") or metadata["page"]
                native_text[page_number - 1] = chunk["text"]
            text_by_page = {
                index: native_text.get(index, "").strip() or pdf[index].get_text().strip()
                for index in native_pages
            }

            for index, regions in image_regions.items():
                recognized = []
                for region in regions:
                    try:
                        text = ocr_service.recognize_page(pdf[index], clip=region)
                    except ocr_service.OcrError as exc:
                        logger.warning("PDF 第 %s 页图片区域 OCR 跳过：%s", index + 1, exc)
                        break
                    if text and text not in text_by_page[index] and text not in recognized:
                        recognized.append(text)
                if recognized:
                    text_by_page[index] += "\n\n**图片识别文字**\n\n" + "\n\n".join(recognized)

            for index in sorted(scanned):
                try:
                    text = ocr_service.recognize_page(pdf[index])
                except ocr_service.OcrError as exc:
                    raise ocr_service.OcrError(f"PDF 第 {index + 1} 页：{exc}") from exc
                if not text:
                    raise ocr_service.OcrError(f"PDF 第 {index + 1} 页未识别到文字，请检查扫描清晰度")
                text_by_page[index] = text
            return "\n\n".join(
                f"# 第 {index + 1} 页\n\n{text_by_page[index]}"
                for index in range(len(pdf)) if text_by_page[index].strip()
            )

    @staticmethod
    def _extract_docx(abs_path: str) -> str:
        """
        提取 docx 文本，按原文顺序读取段落和表格。

        表格每行转为一行文本，单元格之间用 " | " 分隔，
        这样"字段名 | 类型 | 说明"这类规范表格也能被检索到。

        :param abs_path: 文件绝对路径
        :return: 文本内容
        """
        docx = DocxDocument(abs_path)
        lines = []
        # iter_inner_content 按文档中的先后顺序返回 Paragraph 和 Table
        for block in docx.iter_inner_content():
            if isinstance(block, Table):
                for row in block.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    lines.append(" | ".join(cells))
                lines.append("")
            elif block.text.strip():
                lines.append(block.text)
        return "\n".join(lines)

    # @staticmethod
    # def split_text(text: str, doc: Document) -> list[LCDocument]:
    #     """
    #     把长文本切分成多个片段，并为每个片段附加 metadata。
    #
    #     :param text: 文档全文
    #     :param doc: 文档记录
    #     :return: LangChain Document 列表
    #     """
    #     headers = [("#", "h1"), ("##", "h2"), ("###", "h3")]
    #     md_splitter = MarkdownHeaderTextSplitter(
    #         headers_to_split_on=headers,
    #         strip_headers=False,  # 保留标题文本在正文里，有助于检索命中
    #     )
    #     text_splitter = RecursiveCharacterTextSplitter(
    #         chunk_size=Config.CHUNK_SIZE,
    #         chunk_overlap=Config.CHUNK_OVERLAP,
    #         # 中文文档按段落、换行、句号等依次尝试切分
    #         separators=["\n\n", "\n", "。", "！", "？", "；", "，", " ", ""],
    #     )
    #     metadata = {"kb_id": doc.kb_id, "doc_id": doc.id, "file_name": doc.file_name}
    #     header_docs = md_splitter.split_text(text)
    #     for header_doc in header_docs:
    #         header_doc.metadata.update(metadata)
    #     return text_splitter.split_documents(header_docs)

    @staticmethod
    def _set_progress(doc: Document, progress: str, execution=None) -> None:
        """更新处理阶段并立即提交，前端轮询列表时能看到最新进度。

        T05 传入 ``execution`` 时，进度与任务心跳在同一个带所有权校验的事务中
        更新；旧执行代次会在 ``update_progress`` 里抛 ``TaskOwnershipLost``，
        不会覆盖新执行器的进度。
        """
        if execution is not None:
            execution.set_progress(progress)
            return
        doc.status = Document.STATUS_PROCESSING
        doc.progress = progress
        db.session.commit()

    @staticmethod
    def _prepare_version_chunks(doc: Document, version_no: int,
                                chunks: list[LCDocument]) -> list[str]:
        """
        给片段附加版本 metadata 和稳定 ID。

        chunk_id 由 doc_id、version_no、seq 确定性构造，重复写入同一版本时
        Chroma 会覆盖同一行，不会产生重复片段。
        """
        ids: list[str] = []
        for seq, chunk in enumerate(chunks):
            chunk_id = IndexVersionService.stable_chunk_id(doc.id, version_no, seq)
            metadata = dict(chunk.metadata or {})
            metadata.update({
                "kb_id": doc.kb_id,
                "doc_id": doc.id,
                "file_name": doc.file_name,
                "version": version_no,
                "ver_key": IndexVersionService.ver_key(doc.id, version_no),
                "chunk_id": chunk_id,
                "seq": seq,
            })
            chunk.metadata = metadata
            ids.append(chunk_id)
        return ids

    @staticmethod
    def _validate_written_version(version: DocumentVersion, stats: dict,
                                  expected_ids: list[str]) -> None:
        """
        切换前校验 Chroma 的片段数、稳定 ID 和版本 metadata 全部一致。
        任何一项不满足都拒绝切换，避免 active 指针指向不完整索引。
        """
        expected = set(expected_ids)
        actual = set(stats.get("ids") or [])
        if stats.get("count") != version.expected_chunk_count:
            raise IndexIncompleteError(
                f"版本 {version.ver_key} 片段数不一致："
                f"Chroma={stats.get('count')} / 预期={version.expected_chunk_count}"
            )
        if actual != expected:
            missing = sorted(expected - actual)[:3]
            extra = sorted(actual - expected)[:3]
            raise IndexIncompleteError(
                f"版本 {version.ver_key} 稳定片段 ID 不一致；"
                f"缺失={missing} 多余={extra}"
            )
        seqs: set[int] = set()
        for metadata in stats.get("metadatas") or []:
            metadata = metadata or {}
            if metadata.get("ver_key") != version.ver_key:
                raise IndexIncompleteError(
                    f"版本 {version.ver_key} 包含错误 ver_key：{metadata.get('ver_key')}"
                )
            chunk_id = metadata.get("chunk_id")
            seq = metadata.get("seq")
            if chunk_id not in expected:
                raise IndexIncompleteError(
                    f"版本 {version.ver_key} 的 chunk_id 不在稳定 ID 集合中：{chunk_id}"
                )
            if (not isinstance(seq, int) or isinstance(seq, bool)
                    or seq < 0 or seq in seqs):
                raise IndexIncompleteError(
                    f"版本 {version.ver_key} 的片段序号非法或重复：{seq!r}"
                )
            seqs.add(seq)
        if seqs != set(range(version.expected_chunk_count)):
            raise IndexIncompleteError(
                f"版本 {version.ver_key} 的片段序号不完整：{sorted(seqs)}"
            )

    @staticmethod
    def index_document(doc: Document, execution=None) -> Document:
        """
        对文档执行向量化：解析 → 识别图片 → 切分 → 完整写入新版本 → 校验 → 事务切换。
        每进入一个阶段都会更新 progress，普通业务失败时把状态置为 2 并记录原因。
        耗时较长，接口中应通过 services.index_task.submit 加入持久化队列。

        旧版本不会在重建开始时删除；只有新版本完整写入并切换成功后，旧版本才
        标记 retired 并保留。任何失败都不会改变 active 指针。

        T05 传入 ``execution`` 时：
        * 解析前、写 Chroma 前和发布前都会校验 worker_id + generation + 租约；
        * 发布校验与 active 切换在同一个 MySQL 事务中提交；
        * 失去所有权时抛 ``TaskOwnershipLost``，由执行器停止，不写文档失败状态。

        :param doc: 文档记录
        :param execution: 可选的 TaskExecution；None 保持脚本/离线测试的旧行为
        :return: 更新后的文档记录
        """
        doc_id = doc.id
        version_id: int | None = None
        version_no: int | None = None

        def abort_own_version(message: str) -> None:
            """只清理本次尝试创建的版本，绝不碰当前 active 版本。"""
            if version_id is None or version_no is None:
                return
            try:
                IndexVersionService.abort_version(doc_id, version_id, message)
            except Exception:  # noqa: BLE001 保留原始错误，残片由有效版本过滤隐藏
                logger.exception("失败版本清理异常：doc_id=%s version_id=%s",
                                 doc_id, version_id)
                db.session.rollback()

        try:
            # 解析可能很耗时，开始前先确认自己仍是任务所有者。
            if execution is not None:
                execution.check()
            abs_path = os.path.normpath(os.path.join(BASE_DIR, doc.file_path))
            # 类型、存在性、大小和空文件先统一检查，再进入耗时解析。
            DocumentService._validate_file_for_index(abs_path, doc.file_type)
            DocumentService._set_progress(doc, "解析文档", execution)
            image_dir = None
            if ImageService.enabled():
                # 重建索引时先清掉旧图片，图片会按新的解析结果重新导出
                image_dir = os.path.join(Config.IMAGE_DIR, str(doc.id))
                shutil.rmtree(image_dir, ignore_errors=True)
            text = DocumentService.extract_text(abs_path, doc.file_type, image_dir)
            if image_dir:
                text = ImageService.replace_images(
                    text, image_dir,
                    on_progress=lambda i, n: DocumentService._set_progress(
                        doc, f"识别图片 {i}/{n}", execution),
                    source_path=abs_path)
            if not text.strip():
                raise ValueError(DocumentService.EMPTY_FILE_MESSAGE)

            # 图片文档把 OCR 原文按有界长度落库，供 Weixin 桥接回读接口精确返回；
            # 重复投递复用同一文档时直接读这里，不触发第二次 OCR。
            if doc.file_type in ocr_service.IMAGE_EXTENSIONS:
                doc.ocr_text = text[:Config.OCR_TEXT_MAX_CHARS]

            DocumentService._set_progress(doc, "切分文本", execution)
            # 标题用去掉扩展名的文件名，拼在每个 chunk 开头作为上下文
            title = str(doc.file_name).rsplit(".", 1)[0]
            base_metadata = {"kb_id": doc.kb_id, "doc_id": doc.id, "file_name": doc.file_name}
            chunks = split_markdown(text, title, base_metadata)
            if not chunks:
                raise ValueError("未切分出可入库片段")

            # 先记下预期的 generation。若写入期间有其他执行器完成切换，提交时会冲突失败，
            # 不能覆盖别人的 active 指针。
            if execution is not None:
                execution.check()
            expected_generation = int(doc.index_generation or 0)
            version = IndexVersionService.begin_version(doc, len(chunks))
            version_id = version.id
            version_no = version.version_no
            ids = DocumentService._prepare_version_chunks(doc, version.version_no, chunks)

            DocumentService._set_progress(doc, f"写入向量库 · {len(chunks)} 个片段", execution)
            # 真正写 Chroma 前再校验一次；租约过期/被接管时不能继续写。
            if execution is not None:
                execution.check()
            written = VectorStore.add_chunks(
                chunks,
                on_progress=lambda i, n: DocumentService._set_progress(
                    doc, f"写入向量库 {i}/{n}", execution),
                ids=ids,
            )
            if written != len(chunks):
                raise IndexIncompleteError(
                    f"版本 {version.ver_key} 写入片段数 {written}/{len(chunks)}"
                )

            # 完整校验通过后才允许切换；版本先记 ready，但 active 指针仍未移动。
            stats = VectorStore.inspect_version(version.ver_key)
            DocumentService._validate_written_version(version, stats, ids)
            version.chunk_count = stats["count"]
            IndexVersionService.mark_ready(version)

            # 这些字段和 active 指针在同一个 MySQL 事务中提交；publish_guard 也在这个
            # 事务里再次确认任务所有权，旧代次即使写完 Chroma 也无法发布。
            doc.file_size = os.path.getsize(abs_path)
            doc.chunk_count = len(chunks)
            doc.status = Document.STATUS_DONE
            doc.error_msg = ""
            doc.progress = ""
            IndexVersionService.activate_version(
                doc, version, expected_generation,
                publish_guard=execution.verify_publication if execution is not None else None,
            )
            return doc
        except TaskOwnershipLost:
            # 已被新执行代次接管：只清理自己的候选版本，不写文档/任务状态。
            db.session.rollback()
            abort_own_version("执行代次已被接管，放弃发布")
            raise
        except Exception as e:  # noqa: BLE001 入门项目统一捕获，记录到数据库便于排查
            db.session.rollback()
            if execution is not None:
                # 业务失败也可能是租约刚过期；失主时不得覆盖新执行器的文档状态。
                try:
                    execution.check()
                except TaskOwnershipLost:
                    abort_own_version("执行代次已被接管，放弃失败状态写入")
                    raise
                abort_own_version(str(e))
                current = db.session.get(Document, doc_id)
                if current is not None:
                    # 不在这里单独写 status/progress。执行器的 mark_failed_or_retry
                    # 会在带 worker_id + generation + 租约校验的短事务中统一更新文档，
                    # 避免旧执行器在检查通过后、提交前失去所有权时仍覆盖状态。
                    current.error_msg = str(e)[:500]
                    return current
                return doc
            abort_own_version(str(e))
            current = db.session.get(Document, doc_id)
            if current is not None:
                current.status = Document.STATUS_FAILED
                current.progress = ""
                current.error_msg = str(e)[:500]
                db.session.commit()
                return current
            return doc

    @staticmethod
    def cleanup_retired_versions(doc_id: int | None = None) -> int:
        """
        停机维护清理：按 doc_id + ver_key 删除已 retired 且不是 active 的旧版本片段，
        再删除版本行。active 版本永远不会被清理。

        约束：只能在停止写入、确认没有在途查询后执行；在途查询可能仍持有旧 ver_key，
        提前清理会让它读到空结果。回滚依赖旧片段，清理后只能重建。
        """
        query = DocumentVersion.query.filter(
            DocumentVersion.status == DocumentVersion.STATUS_RETIRED)
        if doc_id is not None:
            query = query.filter(DocumentVersion.doc_id == doc_id)
        cleaned = 0
        for version in query.order_by(DocumentVersion.doc_id, DocumentVersion.version_no).all():
            doc = db.session.get(Document, version.doc_id)
            if doc is not None and doc.active_version_id == version.id:
                logger.error("跳过清理 active 版本：doc_id=%s version=%s",
                             version.doc_id, version.version_no)
                continue
            VectorStore.delete_by_version(version.doc_id, version.version_no)
            db.session.delete(version)
            cleaned += 1
        db.session.commit()
        return cleaned

    @staticmethod
    def delete_document(doc: Document) -> None:
        """
        删除文档：所有版本的向量、版本记录、磁盘文件、数据库记录。

        :param doc: 文档记录
        """
        versions = list(doc.versions)
        # 先按 doc_id 删除全版本片段；失败时保留数据库记录，重试仍可找到该文档。
        VectorStore.delete_by_doc(doc.id)
        # 只删除上传目录下的文件，data/samples 中的示例文档保留
        abs_path = os.path.normpath(os.path.join(BASE_DIR, doc.file_path))
        if abs_path.startswith(os.path.normpath(Config.UPLOAD_DIR) + os.sep):
            if os.path.exists(abs_path):
                os.remove(abs_path)
        shutil.rmtree(os.path.join(Config.IMAGE_DIR, str(doc.id)), ignore_errors=True)
        for version in versions:
            db.session.delete(version)
        db.session.delete(doc)
        db.session.commit()
