"""Local PaddleOCR for uploaded images and scanned PDF pages."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

import pymupdf
from PIL import Image, ImageOps

IMAGE_EXTENSIONS = {"png", "jpg", "jpeg"}
MAX_SIDE = 4096
MAX_PIXELS = 12_000_000

# 稳定失败分类，供集成 OCR 回读接口把"没有文字/图片损坏/引擎故障"区分开。
OCR_STATUS_EMPTY = "empty"
OCR_STATUS_INVALID_IMAGE = "invalid_image"
OCR_STATUS_INFRASTRUCTURE = "infrastructure"
OCR_STATUS_OTHER = "other"

_engine = None
_engine_lock = Lock()


class OcrError(ValueError):
    """An OCR failure the indexing task can report to the user.

    ``code`` 是机器可读的稳定分类（``empty`` / ``invalid_image`` /
    ``infrastructure`` / ``other``），只用于分类，不泄露内部路径或密钥。
    """

    def __init__(self, message: str, code: str = OCR_STATUS_INFRASTRUCTURE) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


# 字符串分类兜底：旧任务只保存 error_msg 文本，回读时按稳定文案归类。
_EMPTY_MARKERS = ("未识别到可入库文字", "未识别到文字")
_INVALID_IMAGE_MARKERS = ("损坏或无法解析", "必须为 PNG 或 JPEG", "分辨率过大")
_INFRASTRUCTURE_MARKERS = ("未安装本地 OCR", "初始化失败", "识别失败")


def classify_ocr_error(message: str) -> str:
    """把 OCR 失败文案映射为稳定分类；无法识别时返回 ``other``。"""
    text = str(message or "")
    if any(marker in text for marker in _INFRASTRUCTURE_MARKERS):
        return OCR_STATUS_INFRASTRUCTURE
    if any(marker in text for marker in _EMPTY_MARKERS):
        return OCR_STATUS_EMPTY
    if any(marker in text for marker in _INVALID_IMAGE_MARKERS):
        return OCR_STATUS_INVALID_IMAGE
    return OCR_STATUS_OTHER


def recognize_image(path: str) -> str:
    global _engine
    with _engine_lock:
        try:
            if _engine is None:
                from paddleocr import PaddleOCR

                _engine = PaddleOCR(lang="ch", device="cpu", enable_mkldnn=False)
        except ImportError as exc:
            raise OcrError("未安装本地 OCR，请按 Windows 安装手册安装 PaddleOCR 后重试",
                           OCR_STATUS_INFRASTRUCTURE) from exc
        except Exception as exc:
            raise OcrError("本地 OCR 初始化失败，请检查 PaddleOCR 模型和运行环境",
                           OCR_STATUS_INFRASTRUCTURE) from exc

        lines = []
        try:
            for result in _engine.predict(path):
                data = result.json
                if callable(data):
                    data = data()
                if isinstance(data, str):
                    data = json.loads(data)
                for line in data.get("res", data).get("rec_texts", []):
                    if line.strip():
                        lines.append(line.strip())
        except Exception as exc:
            raise OcrError("本地 OCR 识别失败，请检查模型和文件后重试",
                           OCR_STATUS_INFRASTRUCTURE) from exc
    return "\n".join(lines)


def read_uploaded_image(path: str) -> str:
    try:
        with Image.open(path) as image:
            if image.format not in {"PNG", "JPEG"}:
                raise OcrError("图片内容必须为 PNG 或 JPEG",
                               OCR_STATUS_INVALID_IMAGE)
            if image.width * image.height > 48_000_000:
                raise OcrError("图片分辨率过大，请缩小图片后重新上传",
                               OCR_STATUS_INVALID_IMAGE)
            image.verify()
        with Image.open(path) as image:
            normalized = ImageOps.exif_transpose(image).convert("RGB")
            scale = min(1.0, MAX_SIDE / max(normalized.size),
                        (MAX_PIXELS / (normalized.width * normalized.height)) ** 0.5)
            normalized.thumbnail((max(1, int(normalized.width * scale)),
                                  max(1, int(normalized.height * scale))))
            with TemporaryDirectory(prefix="kb-ocr-") as directory:
                normalized_path = Path(directory) / "image.png"
                normalized.save(normalized_path)
                text = recognize_image(str(normalized_path)).strip()
    except OcrError:
        raise
    except (OSError, Image.DecompressionBombError) as exc:
        raise OcrError("图片损坏或无法解析", OCR_STATUS_INVALID_IMAGE) from exc

    if not text:
        raise OcrError("图片中未识别到可入库文字", OCR_STATUS_EMPTY)
    return text


def is_scanned_page(page: pymupdf.Page) -> bool:
    if page.get_text().strip():
        return False
    page_area = page.rect.get_area()
    return any(
        (pymupdf.Rect(image["bbox"]) & page.rect).get_area() >= page_area * 0.5
        for image in page.get_image_info()
    )


def image_regions(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Find raster regions large enough to contain text, excluding searchable overlays."""
    regions = []
    existing_text = [pymupdf.Rect(word[:4]) for word in page.get_text("words")]
    for image in page.get_image_info():
        region = pymupdf.Rect(image["bbox"])
        if min(region.width, region.height, image["width"], image["height"]) < 72:
            continue
        # Searchable scans already have a text layer inside the image. A page
        # number or short stamp alone should not suppress OCR for the whole crop.
        words_inside = sum(region.contains(word) for word in existing_text)
        if words_inside >= 8:
            continue
        clip = (region * page.rotation_matrix) & page.rect
        if not clip.is_empty and clip not in regions:
            regions.append(clip)
    return sorted(regions, key=lambda clip: (clip.y0, clip.x0))


def recognize_page(page: pymupdf.Page, clip: pymupdf.Rect | None = None) -> str:
    bounds = page.rect if clip is None else clip
    width = bounds.width
    height = bounds.height
    scale = min(2.0, (MAX_SIDE - 2) / max(width, height),
                ((MAX_PIXELS * 0.99) / (width * height)) ** 0.5)
    with TemporaryDirectory(prefix="kb-ocr-") as directory:
        image_path = str(Path(directory) / "page.png")
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale),
                                 colorspace=pymupdf.csRGB, alpha=False, clip=clip)
        pixmap.save(image_path)
        return recognize_image(image_path).strip()
