"""Accepted document formats declared as a single table.

One row declares one accepted format: its extension, kind, per-format byte
bound and extraction method name. The accepted-format table is the only place
that decides which document formats the backend accepts; the write path
(``app.service.upload``), the pre-ingestion report (``app.service.inventory``) and
the formats API (``GET /api/formats``) all read the same rows, so a format change
cannot leave one of them stale.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DocumentFormat:
    """One accepted format: extension, kind, byte bound and extraction method."""

    extension: str
    kind: str
    max_bytes: int
    extractor: str


# The one table to edit when the accepted format set changes. One row per
# accepted format; adding or removing a row moves upload, inventory and the
# formats API together.
MAX_FORMAT_BYTES = 10_485_760

SUPPORTED_FORMATS: list[DocumentFormat] = [
    DocumentFormat(
        extension=".txt", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(extension=".md", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(
        extension=".csv", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    # Structured text: extracted as human-readable flattened text, never raw markup.
    DocumentFormat(
        extension=".json", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="json_text"
    ),
    DocumentFormat(
        extension=".yaml", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="yaml_text"
    ),
    DocumentFormat(
        extension=".yml", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="yaml_text"
    ),
    DocumentFormat(extension=".xml", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="xml_text"),
    DocumentFormat(
        extension=".html", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="html_text"
    ),
    DocumentFormat(
        extension=".htm", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="html_text"
    ),
    DocumentFormat(
        extension=".toml", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="toml_text"
    ),
    DocumentFormat(extension=".ini", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="ini_text"),
    # Tabular and plain prose text.
    DocumentFormat(
        extension=".tsv", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(
        extension=".rst", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(
        extension=".log", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    # Source code treated as plain text.
    DocumentFormat(extension=".py", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(extension=".js", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(extension=".ts", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(
        extension=".tsx", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(
        extension=".jsx", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(
        extension=".java", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(extension=".c", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(extension=".h", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(
        extension=".cpp", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(
        extension=".hpp", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(extension=".cs", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(extension=".go", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(extension=".rb", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(
        extension=".php", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(
        extension=".swift", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(extension=".kt", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(extension=".rs", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(extension=".sh", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"),
    DocumentFormat(
        extension=".sql", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(
        extension=".css", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    DocumentFormat(
        extension=".scss", kind="text", max_bytes=MAX_FORMAT_BYTES, extractor="plaintext"
    ),
    # Office OOXML (ZIP+XML). Extracted in the sandbox child process only.
    DocumentFormat(
        extension=".docx", kind="document", max_bytes=MAX_FORMAT_BYTES, extractor="docx_text"
    ),
    DocumentFormat(
        extension=".xlsx", kind="document", max_bytes=MAX_FORMAT_BYTES, extractor="xlsx_text"
    ),
    DocumentFormat(
        extension=".pptx", kind="document", max_bytes=MAX_FORMAT_BYTES, extractor="pptx_text"
    ),
    # PDF (text-layer extraction only; image/OCR is handled by image_ocr for images).
    DocumentFormat(
        extension=".pdf", kind="document", max_bytes=MAX_FORMAT_BYTES, extractor="pdf_text"
    ),
    # Images: decoded and OCR-extracted in the sandbox child process only.
    # Tesseract binary must be available; missing binary fails closed (no silent empty).
    DocumentFormat(
        extension=".png", kind="image", max_bytes=MAX_FORMAT_BYTES, extractor="image_ocr"
    ),
    DocumentFormat(
        extension=".jpg", kind="image", max_bytes=MAX_FORMAT_BYTES, extractor="image_ocr"
    ),
    DocumentFormat(
        extension=".jpeg", kind="image", max_bytes=MAX_FORMAT_BYTES, extractor="image_ocr"
    ),
    DocumentFormat(
        extension=".gif", kind="image", max_bytes=MAX_FORMAT_BYTES, extractor="image_ocr"
    ),
    DocumentFormat(
        extension=".webp", kind="image", max_bytes=MAX_FORMAT_BYTES, extractor="image_ocr"
    ),
]


def accepted_extensions() -> frozenset[str]:
    """Lower-cased extensions (with leading dot) accepted by the current table."""
    return frozenset(row.extension.lower() for row in SUPPORTED_FORMATS)


def accepted_format_names() -> list[str]:
    """Bare lower-cased extension names accepted by the current table, in table order."""
    return [row.extension[1:] for row in SUPPORTED_FORMATS]


def max_content_bytes() -> int:
    """Largest per-format byte bound declared by the current table."""
    return max((row.max_bytes for row in SUPPORTED_FORMATS), default=0)


def format_for(name: str) -> DocumentFormat | None:
    """Return the table row matching a file name, or None when it is unsupported."""
    suffix = Path(name).suffix.lower()
    return next((row for row in SUPPORTED_FORMATS if row.extension == suffix), None)


def format_catalog() -> list[dict[str, Any]]:
    """Return the accepted-format table in the shape served by the formats API."""
    return [
        {
            "extension": row.extension,
            "kind": row.kind,
            "max_bytes": row.max_bytes,
            "extractor": row.extractor,
        }
        for row in SUPPORTED_FORMATS
    ]
