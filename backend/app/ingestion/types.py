"""Shared data shapes for the ingestion pipeline.

Why these exist:
    Every file format is turned into the SAME shapes by its extractor, so everything
    after extraction (chunking, embedding, storage, citations) never looks at the file
    type. Adding a format later means writing one extractor that returns these.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class FileType(StrEnum):
    """The eight supported formats. The value is what we store in the database."""

    PDF = "pdf"
    DOCX = "docx"
    PPTX = "pptx"
    XLSX = "xlsx"
    CSV = "csv"
    HTML = "html"
    TXT = "txt"
    MD = "md"


@dataclass(frozen=True)
class ExtractedImage:
    """An image found inside a document (a figure, a slide picture, or a scanned page).

    Attributes:
        data: Raw image bytes exactly as found (PNG, JPEG, ...). Resizing and WebP
            conversion happen later in `ingestion/images.py`.
        mime: The image's media type, e.g. "image/png".
        width / height: Pixel size, used to skip tiny icons before any API call.
        is_page_render: True when the whole page was rendered because it had no text
            (a scanned page). The vision model then transcribes instead of describes.
    """

    data: bytes
    mime: str
    width: int
    height: int
    is_page_render: bool = False


@dataclass
class TextUnit:
    """One natural piece of a prose document: a PDF page, a slide, or a whole file.

    Attributes:
        text: Markdown text. Headings use `#`, tables use `|` rows, so the chunker can
            respect structure.
        location_label: What a citation shows, e.g. "Page 4" or "Slide 7: Pricing".
            Empty for formats without pages (DOCX, MD, TXT, HTML): their chunks get
            the heading path as location instead.
        page: 1-based page or slide number; None for formats without pages.
        images: Images found on this unit (already in reading order).
    """

    text: str
    location_label: str = ""
    page: int | None = None
    images: list[ExtractedImage] = field(default_factory=list)


@dataclass
class TableUnit:
    """A block of spreadsheet rows (XLSX sheet or CSV file), chunked by row groups.

    Attributes:
        header: Column names (the header row). Generated as "Column 1", ... when the
            file has no header row.
        rows: Data rows as strings, already padded or trimmed to the header's length.
        first_row_number: Source row number of `rows[0]` as a person would count it in
            Excel (header is usually row 1, so data starts at 2).
        sheet: Sheet name for XLSX; None for CSV.
        title: A title row found above the header (e.g. a merged "2026 targets" cell);
            kept as context for the embedding rather than mistaken for the header.
    """

    header: list[str]
    rows: list[list[str]]
    first_row_number: int
    sheet: str | None = None
    title: str = ""


@dataclass
class ExtractionResult:
    """Everything an extractor returns for one file.

    Attributes:
        text_units: Prose pieces in reading order.
        table_units: Spreadsheet row blocks (XLSX, CSV); empty for other formats.
        page_count: Pages or slides (PDF, PPTX), sheets (XLSX), else 1.
        skipped_units: Human-readable notes on what was skipped and why, returned to
            the user in the upload response (e.g. "Slide 3: empty").
        warnings: Non-fatal issues (e.g. "Row 17 has more cells than the header").
    """

    text_units: list[TextUnit] = field(default_factory=list)
    table_units: list[TableUnit] = field(default_factory=list)
    page_count: int = 1
    skipped_units: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def image_count(self) -> int:
        """Total images found across all text units."""
        return sum(len(unit.images) for unit in self.text_units)


class ExtractionLimitError(Exception):
    """The file is readable but bigger than our limits (pages, slides or rows).

    The pipeline turns this into HTTP 413 `document_too_large`.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ExtractionError(Exception):
    """The file could not be read (corrupt, encrypted, or not what it claims to be).

    The pipeline turns this into HTTP 400 `unreadable_file` with `message` shown to
    the user, so the message must be plain and must not leak internals.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
