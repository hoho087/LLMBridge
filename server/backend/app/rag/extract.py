"""Turn an uploaded file into text, keeping page numbers where the format has them."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

SUPPORTED_EXTENSIONS = {".txt", ".md", ".markdown", ".pdf"}


class ExtractError(Exception):
    pass


@dataclass
class Page:
    number: int | None   # 1-based page for PDFs, None for plain text
    text: str


def extract_pages(path: Path) -> list[Page]:
    ext = path.suffix.lower()
    if ext in {".txt", ".md", ".markdown"}:
        return [Page(None, _read_text(path))]
    if ext == ".pdf":
        return _read_pdf(path)
    raise ExtractError(f"unsupported file type {ext}")


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-16", "big5", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _read_pdf(path: Path) -> list[Page]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(str(path))
        pages = [Page(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
    except PdfReadError as exc:
        raise ExtractError(f"cannot read PDF: {exc}") from exc
    if not any(p.text.strip() for p in pages):
        raise ExtractError("the PDF has no extractable text (scanned images need OCR, which is not supported)")
    return pages
