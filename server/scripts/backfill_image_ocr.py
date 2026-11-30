"""Fill missing OCR text on indexed images using their stored originals."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import finalApp
from config import BASE_DIR, Config
from extensions import db
from models import Document
from services import ocr_service


def main():
    with finalApp.app_context():
        images = Document.query.filter(
            Document.status == Document.STATUS_DONE,
            Document.file_type.in_(ocr_service.IMAGE_EXTENSIONS),
            Document.ocr_text.is_(None),
        ).with_entities(Document.id, Document.file_path).all()
        db.session.rollback()
        root = Path(Config.UPLOAD_DIR).resolve()
        updated = skipped = 0
        for doc_id, file_path in images:
            path = (Path(BASE_DIR) / file_path).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                skipped += 1
                continue
            try:
                text = ocr_service.read_uploaded_image(str(path))
            except ocr_service.OcrError as exc:
                print(f"Document #{doc_id}: {exc}")
                skipped += 1
                continue
            count = Document.query.filter_by(
                id=doc_id, file_path=file_path, status=Document.STATUS_DONE, ocr_text=None,
            ).update({Document.ocr_text: text[:Config.OCR_TEXT_MAX_CHARS]})
            db.session.commit()
            updated += count
        print(f"OCR backfill: {updated} updated, {skipped} skipped")


if __name__ == "__main__":
    main()
