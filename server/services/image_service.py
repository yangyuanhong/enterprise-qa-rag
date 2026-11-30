"""
图片服务：用视觉大模型把文档中的图片转成文字描述，让图片内容也能被检索到。

处理方式：解析器把图片导出到磁盘，并在 Markdown 中留下 ![](图片路径) 占位；
本服务逐个识别图片，把占位改写成 ![图片描述](相对路径)，切分时再生成 type=image 的 chunk。

安全边界：只处理调用方指定的当前文档导出目录内的普通图片文件。
Markdown 来自被解析的文档，不能把它当成可信路径；外部路径、网络位置（URL/UNC）
和通过符号链接逃逸到目录外的文件一律跳过，不读取、不删除，也不影响后续入库。
"""
import base64
import hashlib
import logging
import os
import re
from collections.abc import Callable
from urllib.parse import unquote

from langchain_core.messages import HumanMessage
from langchain_ollama import ChatOllama
from PIL import Image

from config import BASE_DIR, Config

logger = logging.getLogger(__name__)

IMAGE_MD_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
# 传给模型的图片前后文字长度，用于让模型知道图片在讲什么（通常图注就在图片下方）
CONTEXT_CHARS = 150

# 解析器当前只会导出这些格式；显式白名单避免把任意本地文件当图片读取。
ALLOWED_IMAGE_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff",
)
IMAGE_TYPE_MESSAGE = (
    "图片类型不支持：仅支持 " + "、".join(ext.lstrip(".") for ext in ALLOWED_IMAGE_EXTENSIONS)
)
IMAGE_EMPTY_MESSAGE = "图片内容为空"
IMAGE_CORRUPT_MESSAGE = "图片损坏或无法解析"
IMAGE_MISSING_MESSAGE = "图片文件不存在"
IMAGE_NETWORK_MESSAGE = "不允许网络位置或 URL"
IMAGE_OUTSIDE_MESSAGE = "图片路径越界：不在当前文档导出目录内"
IMAGE_SOURCE_MESSAGE = "不允许处理上传源文件"

PROMPT = """你是企业文档的图片解析助手。请用简体中文描述这张图片，描述会被存入知识库供员工检索。

要求：
1. 完整转录图中出现的所有文字、数字和单位，不要遗漏或改写。
2. 架构图、流程图：说明有哪些组件或步骤，以及它们之间的连接、先后关系。
3. 柱状图、折线图等图表：说明标题，并逐项列出每个类别对应的数值。
4. 表格截图：按“列名: 值”的格式逐行列出。
5. 直接输出描述内容，不要写“这张图片展示了”之类的开场白，不超过 300 字。

图片所在位置的上下文（仅供参考，可能包含图注）：
{context}"""


class ImageValidationError(ValueError):
    """图片路径或内容不符合处理边界。"""


class ImageService:
    """图片识别，视觉模型懒加载，未配置 VISION_MODEL 时不启用。"""

    _llm: ChatOllama | None = None

    @classmethod
    def enabled(cls) -> bool:
        return bool(Config.VISION_MODEL)

    @classmethod
    def _get_llm(cls) -> ChatOllama:
        if cls._llm is None:
            cls._llm = ChatOllama(model=Config.VISION_MODEL, base_url=Config.OLLAMA_BASE_URL, temperature=0)
        return cls._llm

    @staticmethod
    def _size_limit_message() -> str:
        limit_mb = Config.MAX_CONTENT_LENGTH / (1024 * 1024)
        return f"图片大小超过限制：最大 {limit_mb:g}MB"

    @staticmethod
    def _clean_markdown_target(raw: str) -> str:
        """去掉 Markdown 目标两侧的 <>，以及可选的 "title" 部分。"""
        text = (raw or "").strip()
        if text.startswith("<"):
            end = text.find(">")
            if end > 1:
                return text[1:end].strip()
        titled = re.match(r'^(?P<path>.*?)\s+(?P<title>"[^"]*"|\'[^\']*\')\s*$', text)
        if titled:
            return titled.group("path").strip()
        return text

    @staticmethod
    def _looks_like_network_path(value: str) -> bool:
        """识别 URL、UNC 路径和 Windows 设备路径；盘符路径不算网络位置。"""
        if value.startswith(("\\\\", "//")):
            return True
        if re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", value):
            # C:\dir\img.png 和 C:/dir/img.png 是本机绝对路径，其余 scheme 一律拒绝
            return not bool(re.match(r"^[A-Za-z]:[\\/]", value))
        return False

    @staticmethod
    def _is_within(root: str, path: str) -> bool:
        """判断 path 是否位于 root 目录内部（不把 root 本身当作图片）。"""
        try:
            normalized_root = os.path.normcase(root)
            normalized_path = os.path.normcase(path)
            return (normalized_path != normalized_root
                    and os.path.commonpath([normalized_root, normalized_path]) == normalized_root)
        except ValueError:
            # Windows 上不同盘符没有公共路径
            return False

    @classmethod
    def _image_root(cls, image_dir: str) -> str:
        try:
            raw_root = os.fspath(image_dir)
        except TypeError as exc:
            raise ImageValidationError("图片导出目录无效") from exc
        if not raw_root or "\x00" in raw_root:
            raise ImageValidationError("图片导出目录无效")
        root = os.path.realpath(os.path.abspath(raw_root))
        if not os.path.isdir(root):
            raise ImageValidationError("图片导出目录不存在")
        return root

    @classmethod
    def _resolve_image_path(cls, image_path: str, image_dir: str) -> str:
        """
        把 Markdown 中的图片引用解析为真实路径，并确认它位于当前文档导出目录内。

        先做纯字符串的 URL/UNC 判断，再解析真实路径，避免为了判断路径而访问网络位置。
        """
        raw = cls._clean_markdown_target(image_path)
        if not raw:
            raise ImageValidationError("图片路径为空")
        try:
            decoded = unquote(raw)
        except Exception:  # noqa: BLE001 异常编码按原字符串处理，后面仍会做边界检查
            decoded = raw
        if not decoded or "\x00" in decoded or any(ch in decoded for ch in "\r\n"):
            raise ImageValidationError("图片路径包含非法字符")
        if cls._looks_like_network_path(decoded):
            raise ImageValidationError(IMAGE_NETWORK_MESSAGE)

        root = cls._image_root(image_dir)
        candidates = []
        if os.path.isabs(decoded):
            candidates.append(decoded)
        else:
            # 兼容解析器返回的三种形式：相对 server 目录、相对当前工作目录、相对导出目录。
            candidates.extend((
                os.path.join(BASE_DIR, decoded),
                os.path.join(os.getcwd(), decoded),
                os.path.join(root, decoded),
            ))

        seen: set[str] = set()
        for candidate in candidates:
            try:
                real_path = os.path.realpath(os.path.abspath(candidate))
            except (OSError, ValueError) as exc:
                raise ImageValidationError("图片路径无效") from exc
            key = os.path.normcase(real_path)
            if key in seen:
                continue
            seen.add(key)
            if cls._is_within(root, real_path):
                return real_path
        raise ImageValidationError(IMAGE_OUTSIDE_MESSAGE)

    @staticmethod
    def _same_path(left: str, right: str) -> bool:
        return os.path.normcase(left) == os.path.normcase(right)

    @classmethod
    def validate_image(cls, image_path: str, image_dir: str,
                       source_path: str | None = None) -> tuple[str, int, int]:
        """
        校验图片是否可处理。

        :param image_path: Markdown 中的图片引用
        :param image_dir: 当前文档的图片导出目录
        :param source_path: 原始上传文件路径，任何情况下都不允许被当作图片删除
        :return: (真实路径, 宽度, 高度)
        :raises ImageValidationError: 路径越界、网络位置、类型/大小/空文件/损坏
        """
        real_path = cls._resolve_image_path(image_path, image_dir)
        if source_path:
            try:
                source_real = os.path.realpath(os.path.abspath(os.fspath(source_path)))
            except (OSError, TypeError, ValueError):
                source_real = None
            if source_real and cls._same_path(real_path, source_real):
                raise ImageValidationError(IMAGE_SOURCE_MESSAGE)

        ext = os.path.splitext(real_path)[1].lower()
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise ImageValidationError(IMAGE_TYPE_MESSAGE)
        if not os.path.isfile(real_path):
            raise ImageValidationError(IMAGE_MISSING_MESSAGE)
        try:
            size = os.path.getsize(real_path)
        except OSError as exc:
            raise ImageValidationError(IMAGE_MISSING_MESSAGE) from exc
        if size == 0:
            raise ImageValidationError(IMAGE_EMPTY_MESSAGE)
        if size > Config.MAX_CONTENT_LENGTH:
            raise ImageValidationError(cls._size_limit_message())

        try:
            # verify() 检查文件头/结构，load() 再实际解码一次，尽量把截断或损坏图片拦在模型之前。
            with Image.open(real_path) as img:
                width, height = img.size
                img.verify()
            with Image.open(real_path) as img:
                img.load()
                width, height = img.size
        except Exception as exc:  # noqa: BLE001 单张图片损坏统一转为业务反馈
            raise ImageValidationError(IMAGE_CORRUPT_MESSAGE) from exc
        return real_path, width, height

    @classmethod
    def describe(cls, image_path: str, context: str = "", *,
                 image_dir: str | None = None, source_path: str | None = None) -> str:
        """
        调用视觉模型生成图片描述。

        不传 image_dir 时使用 Config.IMAGE_DIR 作为允许根目录；应用内调用会传入
        当前文档导出目录，从而把读取范围限制在该文档目录内。

        :param image_path: 图片路径
        :param context: 图片前后的文字，帮助模型理解图片用途
        :param image_dir: 当前文档导出目录；不传时使用 Config.IMAGE_DIR
        :param source_path: 原始上传文件路径，校验时不会被当作图片
        :return: 图片描述
        """
        allowed_dir = image_dir if image_dir is not None else Config.IMAGE_DIR
        image_path, _, _ = cls.validate_image(image_path, allowed_dir, source_path)
        with open(image_path, "rb") as f:
            data = base64.b64encode(f.read()).decode()
        ext = os.path.splitext(image_path)[1].lstrip(".").lower() or "png"
        message = HumanMessage(content=[
            {"type": "text", "text": PROMPT.format(context=context or "无")},
            {"type": "image_url", "image_url": {"url": f"data:image/{ext};base64,{data}"}},
        ])
        return str(cls._get_llm().invoke([message]).content).strip()

    @classmethod
    def _remove_small_image(cls, abs_path: str, image_dir: str,
                            source_path: str | None = None) -> bool:
        """删除目录内的装饰性小图；再次校验边界，并保证不删除原始上传文件。"""
        real_path = os.path.realpath(os.path.abspath(abs_path))
        root = os.path.realpath(os.path.abspath(image_dir))
        if source_path:
            try:
                source_real = os.path.realpath(os.path.abspath(os.fspath(source_path)))
            except (OSError, TypeError, ValueError):
                source_real = None
            if source_real and cls._same_path(real_path, source_real):
                return False
        if not cls._is_within(root, real_path):
            return False
        try:
            os.remove(real_path)
            return True
        except OSError as exc:
            logger.warning("删除装饰性图片失败：%s，%s", real_path, exc)
            return False

    @classmethod
    def replace_images(cls, md_text: str, image_dir: str,
                       on_progress: Callable[[int, int], None] | None = None,
                       source_path: str | None = None) -> str:
        """
        识别当前文档导出目录中的图片，把 ![](路径) 改写成 ![图片描述](相对 server 目录的路径)。

        目录外、网络位置、符号链接逃逸、类型/大小/空/损坏文件只记录警告并移除占位，
        不读取、不删除该文件，也不阻塞文档后续入库。
        装饰性小图删除后移除占位；视觉模型识别失败时保留占位但描述为空，切分时会跳过。

        :param md_text: 解析器输出的 Markdown
        :param image_dir: 当前文档的图片导出目录
        :param on_progress: 进度回调，每处理一张图片前调用 on_progress(当前序号, 图片总数)
        :param source_path: 原始上传文件路径，保证不会被删除
        :return: 改写后的 Markdown
        """
        total = len(IMAGE_MD_RE.findall(md_text))
        done = 0
        # 相同内容的图片只识别一次：同一图片多次引用或重复导出时复用描述，
        # 避免视觉模型对每张图约 2 秒的重复调用拖慢入库。
        seen: dict[str, str] = {}

        def replace(m: re.Match) -> str:
            nonlocal done
            done += 1
            if on_progress:
                on_progress(done, total)
            abs_path = m.group(1)
            try:
                abs_path, width, height = cls.validate_image(abs_path, image_dir, source_path)
                if min(width, height) < Config.IMAGE_MIN_SIZE:
                    cls._remove_small_image(abs_path, image_dir, source_path)
                    return ""

                with open(abs_path, "rb") as f:
                    digest = hashlib.sha256(f.read()).hexdigest()
                if digest in seen:
                    desc = seen[digest]
                else:
                    before = IMAGE_MD_RE.sub("", md_text[max(0, m.start() - CONTEXT_CHARS):m.start()])
                    after = IMAGE_MD_RE.sub("", md_text[m.end():m.end() + CONTEXT_CHARS])
                    try:
                        desc = cls.describe(
                            abs_path, f"{before.strip()}\n[图片位置]\n{after.strip()}",
                            image_dir=image_dir, source_path=source_path)
                    except Exception as e:  # noqa: BLE001 单张图片失败不影响整篇文档入库
                        logger.warning("图片识别失败：%s，%s", abs_path, e)
                        desc = ""
                    seen[digest] = desc
            except ImageValidationError as e:
                logger.warning("跳过图片：%s（%s）", m.group(1), e)
                return ""
            except Exception as e:  # noqa: BLE001 单张图片的任何异常都不阻断整篇文档入库
                logger.warning("图片处理失败：%s，%s", m.group(1), e)
                return ""
            # 描述放进 alt 文本，去掉换行和方括号，保证仍是合法的单行 Markdown 图片语法
            desc = re.sub(r"\s+", " ", desc).replace("[", "【").replace("]", "】")
            try:
                rel_path = os.path.relpath(abs_path, BASE_DIR)
            except ValueError:
                # 跨盘符时 relpath 无解；正常上传目录在 BASE_DIR 内，不会走到这里。
                rel_path = abs_path
            return f"![{desc}]({rel_path.replace(os.sep, '/')})"

        return IMAGE_MD_RE.sub(replace, md_text)
