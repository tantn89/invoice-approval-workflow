"""Text-layer extraction from PDF bytes with pypdf (no OCR; scanned pages yield no text)."""

from __future__ import annotations

import io
import logging

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .retry_policy import PermanentError

MAX_PAGES = 50
MIN_TEXT_CHARS = 20

# pypdf warns on minor structural issues; they are not actionable here.
logging.getLogger("pypdf").setLevel(logging.ERROR)


def looks_like_pdf(data: bytes) -> bool:
    return data[:1024].lstrip().startswith(b"%PDF-")


def extract_pdf_text(data: bytes) -> str:
    """Return the text of every page joined by form feeds. Raises PermanentError when the
    bytes are not a readable PDF or carry no usable text layer."""
    if not looks_like_pdf(data):
        raise PermanentError("attachment is not a PDF")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise PermanentError("PDF is encrypted")
        if len(reader.pages) > MAX_PAGES:
            raise PermanentError(f"PDF has more than {MAX_PAGES} pages")
        pages = [page.extract_text() or "" for page in reader.pages]
    except PdfReadError as exc:
        raise PermanentError(f"unreadable PDF: {exc}") from exc
    text = "\f".join(p.strip() for p in pages).strip()
    if len(text) < MIN_TEXT_CHARS:
        raise PermanentError("PDF has no text layer (scanned image?); needs OCR or manual entry")
    return text
