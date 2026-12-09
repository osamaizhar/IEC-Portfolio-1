"""Turn an uploaded file's bytes into the shared ingestion shapes (`ExtractionResult`).

What:
    `extract(data, file_type, file_name)` picks the extractor for the already-detected
    `FileType` from the `EXTRACTORS` registry and returns Markdown text units (PDF pages,
    slides, whole documents) or table units (spreadsheet sheets, CSV files), plus the
    images found in them.

Why:
    Everything after extraction (chunking, embedding, storage, citations) works on the
    same shapes, so each format's quirks are handled here once and nowhere else.

How:
    One private function per format, all with the signature `(data, file_name)`.
    The work is synchronous and CPU-bound on purpose: the caller runs it in a worker
    thread. Format libraries are imported inside their extractor so the API starts fast
    and a format's heavy parser is only loaded when a file of that type arrives.
    Any library exception (corrupt, truncated or fake files) becomes an
    `ExtractionError` with a plain message; our own limit errors pass through unchanged.
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime, time
from typing import Any

from app.config import (
    CSV_SNIFF_CHARS,
    MAX_PAGES,
    MAX_SHEET_ROWS,
    MIN_IMAGE_SIDE_PX,
    MIN_UNIT_TEXT_CHARS,
    PAGE_RENDER_DPI,
)
from app.ingestion.types import (
    ExtractedImage,
    ExtractionError,
    ExtractionLimitError,
    ExtractionResult,
    FileType,
    TableUnit,
    TextUnit,
)

logger = logging.getLogger(__name__)

# Delimiters the sniffer may choose from. Restricting it stops a one-column file from
# being split on a letter or space that happens to repeat on every line.
_CSV_DELIMITERS = ",;\t|"
# A PDF line counts as a running header/footer when it sits among the first or last
# lines of at least this share of pages...
_HEADER_FOOTER_PAGE_SHARE = 0.6
# ...looking at this many non-empty lines at the top and at the bottom of each page...
_HEADER_FOOTER_EDGE_LINES = 2
# ...and only in documents with at least this many pages (in a 2-page file any line
# would "repeat" on 50-100% of pages by chance).
_HEADER_FOOTER_MIN_PAGES = 3
# Raster formats Pillow can decode on every OS. EMF/WMF are vector formats Pillow can
# only render on Windows, so they are skipped (with a warning) instead of failing later.
_RASTER_FORMATS = frozenset({"PNG", "JPEG", "GIF", "BMP", "TIFF", "WEBP"})
# HTML elements whose content is never document text: code, embeds, chrome, forms.
_HTML_DROP_TAGS = (
    "script", "style", "noscript", "iframe", "object", "embed",
    "template", "svg", "nav", "footer", "form",
)  # fmt: skip
# PyMuPDF reports image types by file extension; these differ from the MIME subtype.
_PDF_EXT_TO_MIME = {"jpg": "image/jpeg", "jpx": "image/jp2", "tif": "image/tiff"}
# `--- ... ---` YAML front matter at the very start of a Markdown file.
_FRONT_MATTER = re.compile(r"\A---[ \t]*\n.*?\n---[ \t]*(?:\n|\Z)", re.DOTALL)
# "Heading 1" ... "Heading 6": Word's built-in heading style names.
_DOCX_HEADING_STYLE = re.compile(r"Heading ([1-6])")


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────
def extract(data: bytes, file_type: FileType, file_name: str) -> ExtractionResult:
    """Extract text, tables and images from one file.

    Why: a single entry point so the pipeline never branches on file type.
    How: looks the extractor up in `EXTRACTORS` and runs it. Library failures on
    a bad file are logged with their traceback (for us) and re-raised as an
    `ExtractionError` with a plain message (for the user, HTTP 400). Limit errors
    (HTTP 413), missing libraries and out-of-memory are server-side problems or our
    own decisions, so they propagate unchanged.

    Raises:
        ExtractionError: The file is corrupt, encrypted or not really `file_type`.
        ExtractionLimitError: The file has more pages, slides or rows than allowed.
    """
    extractor = EXTRACTORS[file_type]
    try:
        return extractor(data, file_name)
    except (ExtractionError, ExtractionLimitError, ImportError, MemoryError):
        raise
    except Exception as exc:  # any parser error on a bad file means "unreadable"
        logger.warning("Extraction failed for %r as %s", file_name, file_type, exc_info=True)
        label = file_type.value.upper()
        raise ExtractionError(
            f"This file could not be read as {label}. It may be damaged or not a real {label} file."
        ) from exc


def decode_text(data: bytes) -> str:
    """Decode a text file's bytes to `str`, with newlines normalised to `\\n`.

    Why: text uploads arrive in many encodings (UTF-8, Windows-1252, Windows-1256
    for Arabic, ...) and none of them declare it reliably.
    How: strict UTF-8 first (with a BOM stripped), because it is by far the most
    common and a successful strict decode is almost never wrong; otherwise
    charset_normalizer's best guess.

    Raises:
        ExtractionError: No encoding produces readable text (e.g. a binary file).
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        from charset_normalizer import from_bytes

        best = from_bytes(data).best()
        if best is None:
            raise ExtractionError(
                "The text encoding of this file could not be recognised."
            ) from None
        text = str(best)
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ─────────────────────────────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────────────────────────────
def _clean_markdown(text: str) -> str:
    """Collapse runs of blank lines and trim the ends, so chunk sizes reflect content."""
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _read_image(blob: bytes) -> ExtractedImage | None:
    """Identify an image with Pillow; None when it is not a supported raster image.

    Why: container metadata (content types, file extensions) can lie; Pillow reads
    the real format and pixel size from the image header without decoding pixels.
    """
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(blob)) as image:
            if image.format not in _RASTER_FORMATS:
                return None
            return ExtractedImage(
                data=blob, mime=Image.MIME[image.format], width=image.width, height=image.height
            )
    except (UnidentifiedImageError, OSError, ValueError):  # unknown or truncated image data
        return None


def _collect_images(
    blobs: Iterable[bytes], where: str, warnings: list[str]
) -> list[ExtractedImage]:
    """Keep the images worth describing: supported rasters at least MIN_IMAGE_SIDE_PX per side.

    Why: icons and bullets carry no answerable content and each kept image costs a
    vision call. Unsupported formats get one warning per `where` so the user knows
    something was not read.
    """
    kept: list[ExtractedImage] = []
    unsupported = 0
    for blob in blobs:
        image = _read_image(blob)
        if image is None:
            unsupported += 1
        elif min(image.width, image.height) >= MIN_IMAGE_SIDE_PX:
            kept.append(image)
    if unsupported:
        warnings.append(
            f"{where}: {unsupported} image(s) skipped because their format is not supported "
            "(for example EMF/WMF drawings)"
        )
    return kept


def _markdown_table(rows: list[list[str]]) -> str:
    """Render rows as a Markdown pipe table, first row as the header.

    How: pipes are escaped and line breaks inside a cell become spaces (a Markdown
    table row must stay on one line); short rows are padded so columns line up.
    Returns "" for a table with no text at all.
    """
    if not any(cell.strip() for row in rows for cell in row):
        return ""
    width = max(len(row) for row in rows)
    lines = []
    for index, row in enumerate(rows):
        cells = [" ".join(cell.split()).replace("|", "\\|") for cell in row]
        cells += [""] * (width - len(cells))
        lines.append("| " + " | ".join(cells) + " |")
        if index == 0:
            lines.append("|" + " --- |" * width)
    return "\n".join(lines)


# A spreadsheet may put up to this many title rows (one value, often a merged
# cell) above the real header; more than that is unusual enough to leave alone.
_MAX_TITLE_ROWS = 3


def _split_title_rows(cells: list[list[str]]) -> tuple[str, list[list[str]]]:
    """Find title rows above an XLSX table's header and blank them out.

    A title row has a single distinct value (one cell, or a merged range repeated
    across columns) and is followed by a row with at least two distinct values (the
    real header). Without this the title becomes the header and every value reads
    "2026 targets: ...". The rows are blanked, not removed, so row numbers stay exact.
    Returns (title text, cells).
    """
    titles: list[str] = []
    for index, row in enumerate(cells):
        values = {value.strip() for value in row if value.strip()}
        if not values:
            continue
        if len(values) >= 2:  # the header (or data): stop looking
            if not titles:
                return "", cells
            blanked = [[""] * len(r) if i < index else r for i, r in enumerate(cells)]
            return " / ".join(titles), blanked
        if len(titles) == _MAX_TITLE_ROWS:
            break
        titles.append(values.pop())
    return "", cells  # no multi-value row follows: a one-column sheet, leave it alone


def _looks_headerless(first_row: list[str]) -> bool:
    """True when row 1 contains a number, which a header row almost never does."""
    for cell in first_row:
        try:
            float(cell.replace(",", ""))
        except ValueError:
            continue
        return True
    return False


def _build_table(
    raw_rows: list[list[str]], has_header: bool, where: str, warnings: list[str]
) -> tuple[list[str], list[list[str]], int] | None:
    """Turn raw spreadsheet rows into (header, data rows, first data row number).

    Why: XLSX and CSV share the same cleanup rules, so they share this code.
    How: cells are trimmed; empty rows before the header and after the last data row
    are dropped, but empty rows INSIDE the table are kept (chunking skips them later)
    so every row keeps its exact source row number for citations. The header is the
    first non-empty row (blank names become "Column N") or, without a header,
    generated; rows longer than the header extend it with "Column N" (with a warning)
    and every row is padded to the same width. `raw_rows[0]` is source row 1.
    Returns None when there are no data rows.
    """
    trimmed = [_trim_trailing_empty([cell.strip() for cell in row]) for row in raw_rows]
    filled = [index for index, cells in enumerate(trimmed) if cells]
    if not filled:
        return None
    first_data, last_data = filled[0], filled[-1]
    header: list[str] = []
    if has_header:
        header = [name or f"Column {i}" for i, name in enumerate(trimmed[first_data], start=1)]
        first_data += 1
    rows = trimmed[first_data : last_data + 1]
    if not any(rows):
        return None
    width = max(len(row) for row in rows)
    if width > len(header):
        if has_header:
            warnings.append(
                f"{where}: some rows have more cells than the header; "
                "extra columns were named 'Column N'"
            )
        header += [f"Column {i}" for i in range(len(header) + 1, width + 1)]
    rows = [row + [""] * (len(header) - len(row)) for row in rows]
    return header, rows, first_data + 1  # +1: list index → 1-based source row number


def _table_cells(table: Any) -> list[list[str]]:
    """Cell texts of a python-docx or python-pptx table (both expose rows → cells → text)."""
    return [[cell.text for cell in row.cells] for row in table.rows]


def _trim_trailing_empty(cells: list[str]) -> list[str]:
    """Drop empty cells at the end of a row (Excel often reports formatted blank columns)."""
    end = len(cells)
    while end and not cells[end - 1]:
        end -= 1
    return cells[:end]


def _check_row_limit(total_rows: int) -> None:
    """Raise ExtractionLimitError when a spreadsheet has more data rows than MAX_SHEET_ROWS."""
    if total_rows > MAX_SHEET_ROWS:
        raise ExtractionLimitError(
            f"This file has more than {MAX_SHEET_ROWS:,} data rows; "
            "please split it into smaller files."
        )


# ─────────────────────────────────────────────────────────────────────────────
# PDF
# ─────────────────────────────────────────────────────────────────────────────
def _extract_pdf(data: bytes, file_name: str) -> ExtractionResult:
    """One Markdown TextUnit per PDF page, with figures or a full-page render attached.

    How: pymupdf4llm converts each page to Markdown (headings as #, tables as | rows);
    running headers/footers are removed; a page with almost no text but visible
    content (a scan, a vector chart) is rendered to PNG for the vision model;
    otherwise its embedded images are attached, each image only the first time it
    appears (logos repeat on every page). OCR is off: scanned pages go to the
    vision model instead, which also reads tables and handwriting.
    """
    import pymupdf
    import pymupdf4llm

    result = ExtractionResult()
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if doc.needs_pass:
            raise ExtractionError("This PDF is password-protected.")
        if doc.page_count > MAX_PAGES:
            raise ExtractionLimitError(
                f"This PDF has {doc.page_count} pages; the limit is {MAX_PAGES}."
            )
        result.page_count = doc.page_count
        chunks = pymupdf4llm.to_markdown(doc, page_chunks=True, use_ocr=False, show_progress=False)
        page_texts = _remove_running_lines([chunk["text"] for chunk in chunks])
        seen_xrefs: set[int] = set()
        for number, (page, text) in enumerate(zip(doc, page_texts, strict=True), start=1):
            images = _pdf_page_images(doc, page, text, seen_xrefs)
            if not text and not images:
                result.skipped_units.append(f"Page {number}: empty")
                continue
            result.text_units.append(
                TextUnit(text=text, location_label=f"Page {number}", page=number, images=images)
            )
    return result


def _pdf_page_images(doc: Any, page: Any, text: str, seen_xrefs: set[int]) -> list[ExtractedImage]:
    """Images for one PDF page: a full-page render for scanned pages, else its new figures.

    Why: a page with fewer than MIN_UNIT_TEXT_CHARS characters but drawn content is
    almost always a scan or a chart; the vision model must see the whole page. A
    blank page is not rendered, so it costs no vision call.
    """
    embedded = page.get_images(full=True)
    if len(text) < MIN_UNIT_TEXT_CHARS:
        if not embedded and not page.get_drawings():
            return []
        pixmap = page.get_pixmap(dpi=PAGE_RENDER_DPI)
        return [
            ExtractedImage(
                data=pixmap.tobytes("png"),
                mime="image/png",
                width=pixmap.width,
                height=pixmap.height,
                is_page_render=True,
            )
        ]
    images = []
    for xref, _smask, width, height, *_ in embedded:
        if xref in seen_xrefs:
            continue
        seen_xrefs.add(xref)
        if min(width, height) < MIN_IMAGE_SIDE_PX:
            continue
        extracted = doc.extract_image(xref)
        if not extracted:  # image data PyMuPDF cannot export
            continue
        ext = extracted["ext"]
        images.append(
            ExtractedImage(
                data=extracted["image"],
                mime=_PDF_EXT_TO_MIME.get(ext, f"image/{ext}"),
                width=extracted["width"],
                height=extracted["height"],
            )
        )
    return images


def _remove_running_lines(pages: list[str]) -> list[str]:
    """Drop running headers/footers repeated across pages; return each page's cleaned text.

    How: a line is "running" when it is among the first or last
    _HEADER_FOOTER_EDGE_LINES non-empty lines of at least _HEADER_FOOTER_PAGE_SHARE of
    pages, compared exactly (after trimming spaces). Exact matching keeps page-number
    footers ("Page 3 of 9"), which is harmless, but never deletes body lines that
    differ only by a number. Table rows are never candidates: pages ending in
    same-shaped tables would otherwise lose their `| --- |` separator lines.
    """
    if len(pages) < _HEADER_FOOTER_MIN_PAGES:
        return [_clean_markdown(page) for page in pages]
    counts: Counter[str] = Counter()
    for page in pages:
        lines = [line.strip() for line in page.splitlines() if line.strip()]
        edges = lines[:_HEADER_FOOTER_EDGE_LINES] + lines[-_HEADER_FOOTER_EDGE_LINES:]
        counts.update({line for line in edges if not line.startswith("|")})  # a set: once per page
    min_pages = _HEADER_FOOTER_PAGE_SHARE * len(pages)
    running = {line for line, count in counts.items() if count >= min_pages}
    return [
        _clean_markdown("\n".join(ln for ln in page.splitlines() if ln.strip() not in running))
        for page in pages
    ]


# ─────────────────────────────────────────────────────────────────────────────
# DOCX
# ─────────────────────────────────────────────────────────────────────────────
def _extract_docx(data: bytes, file_name: str) -> ExtractionResult:
    """One TextUnit with the whole Word document as Markdown, plus its pictures.

    How: walks the body in document order (paragraphs and tables interleaved).
    "Title" and "Heading N" styles become #-headings, list paragraphs "- " items,
    tables Markdown tables. Pictures are the image parts the main document part
    links to (header/footer logos belong to other parts and are left out).
    """
    import docx
    from docx.opc.constants import RELATIONSHIP_TYPE
    from docx.table import Table

    document = docx.Document(io.BytesIO(data))
    blocks: list[str] = []
    for block in document.iter_inner_content():
        if isinstance(block, Table):
            blocks.append(_markdown_table(_table_cells(block)))
        else:
            blocks.append(_docx_paragraph(block))
    result = ExtractionResult()
    blobs = [
        rel.target_part.blob
        for rel in document.part.rels.values()
        if rel.reltype == RELATIONSHIP_TYPE.IMAGE and not rel.is_external
    ]
    images = _collect_images(blobs, "Document", result.warnings)
    text = _clean_markdown("\n\n".join(block for block in blocks if block))
    result.text_units.append(TextUnit(text=text, images=images))
    return result


def _docx_paragraph(paragraph: Any) -> str:
    """Render one Word paragraph as a Markdown heading, list item or plain line."""
    text = paragraph.text.strip()
    if not text:
        return ""
    style = getattr(paragraph.style, "name", None) or ""  # a paragraph may have no named style
    if style == "Title":
        return f"# {text}"
    if heading := _DOCX_HEADING_STYLE.fullmatch(style):
        return f"{'#' * int(heading.group(1))} {text}"
    properties = paragraph._p.pPr  # numPr = Word numbering (bullets/numbers) on this paragraph
    if style.startswith("List") or (properties is not None and properties.numPr is not None):
        return f"- {text}"
    return text


# ─────────────────────────────────────────────────────────────────────────────
# PPTX
# ─────────────────────────────────────────────────────────────────────────────
def _extract_pptx(data: bytes, file_name: str) -> ExtractionResult:
    """One TextUnit per slide: title, text boxes, tables and speaker notes, plus pictures.

    Why speaker notes: presenters often put the real explanation there.
    How: shapes are read in the slide's z-order, recursing into groups. The title
    becomes a "#" heading and part of the citation label ("Slide 4: Pricing").
    """
    from pptx import Presentation

    presentation = Presentation(io.BytesIO(data))
    slides = list(presentation.slides)
    if len(slides) > MAX_PAGES:
        raise ExtractionLimitError(
            f"This presentation has {len(slides)} slides; the limit is {MAX_PAGES}."
        )
    result = ExtractionResult(page_count=len(slides))
    for number, slide in enumerate(slides, start=1):
        title_shape = slide.shapes.title
        title = " ".join(title_shape.text_frame.text.split()) if title_shape is not None else ""
        parts = [f"# {title}"] if title else []
        blobs: list[bytes] = []
        for shape in _pptx_shapes(slide.shapes):
            if title_shape is not None and shape.shape_id == title_shape.shape_id:
                continue
            if (blob := _pptx_picture_blob(shape)) is not None:
                blobs.append(blob)
            elif shape.has_table:
                parts.append(_markdown_table(_table_cells(shape.table)))
            elif shape.has_text_frame and shape.text_frame.text.strip():
                parts.append(shape.text_frame.text.strip())
        notes_frame = slide.notes_slide.notes_text_frame if slide.has_notes_slide else None
        if notes_frame is not None and notes_frame.text.strip():
            parts.append(f"Speaker notes: {notes_frame.text.strip()}")
        label = f"Slide {number}: {title}" if title else f"Slide {number}"
        images = _collect_images(blobs, label, result.warnings)
        text = _clean_markdown("\n\n".join(part for part in parts if part))
        if not text and not images:
            result.skipped_units.append(f"Slide {number}: empty")
            continue
        result.text_units.append(
            TextUnit(text=text, location_label=label, page=number, images=images)
        )
    return result


def _pptx_shapes(shapes: Iterable[Any]) -> Iterator[Any]:
    """Yield every shape on a slide, descending into group shapes."""
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _pptx_shapes(shape.shapes)
        else:
            yield shape


def _pptx_picture_blob(shape: Any) -> bytes | None:
    """The embedded image bytes of a picture shape (incl. picture placeholders), else None."""
    from pptx.shapes.picture import Picture

    if not isinstance(shape, Picture):
        return None
    try:
        return shape.image.blob
    except ValueError:  # a linked (not embedded) picture has no bytes in the file
        return None


# ─────────────────────────────────────────────────────────────────────────────
# XLSX
# ─────────────────────────────────────────────────────────────────────────────
def _extract_xlsx(data: bytes, file_name: str) -> ExtractionResult:
    """One TableUnit per visible, non-empty worksheet.

    How: the workbook is loaded with `data_only=True`, so cells hold the values
    Excel saved, not formulas. Not read-only, because merged ranges are needed:
    a merged range's top-left value is copied into every cell it covers so each
    row stays self-contained. A second, streaming (read-only) pass over the
    formulas finds formulas without a saved value (files written by scripts and
    never opened in Excel) so the user is told why cells are blank.
    """
    import openpyxl

    workbook = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    formulas = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    try:
        result = ExtractionResult(page_count=0)
        total_rows = 0
        for sheet in workbook.worksheets:
            where = f"Sheet {sheet.title}"
            if sheet.sheet_state != "visible":
                result.skipped_units.append(f"{where}: hidden")
                continue
            grid = [list(row) for row in sheet.iter_rows(min_row=1, min_col=1, values_only=True)]
            if _has_unsaved_formula(formulas[sheet.title], sheet):
                result.warnings.append(
                    f"{where}: some formulas have no saved value; re-save the file in Excel"
                )
            for merged in sheet.merged_cells.ranges:
                value = grid[merged.min_row - 1][merged.min_col - 1]
                for row in range(merged.min_row - 1, merged.max_row):
                    for column in range(merged.min_col - 1, merged.max_col):
                        grid[row][column] = value
            cells = [[_cell_text(value) for value in row] for row in grid]
            title, cells = _split_title_rows(cells)
            table = _build_table(cells, True, where, result.warnings)
            if table is None:
                result.skipped_units.append(f"{where}: empty")
                continue
            header, rows, first_row_number = table
            total_rows += len(rows)
            _check_row_limit(total_rows)
            result.table_units.append(
                TableUnit(header, rows, first_row_number, sheet=sheet.title, title=title)
            )
            result.page_count += 1
        return result
    finally:
        formulas.close()  # read-only workbooks keep the archive open until closed
        workbook.close()


def _has_unsaved_formula(formula_sheet: Any, value_sheet: Any) -> bool:
    """True when a formula cell has no saved value (it would show as blank)."""
    return any(
        cell.data_type == "f" and value_sheet.cell(row=cell.row, column=cell.column).value is None
        for row in formula_sheet.iter_rows()
        for cell in row
    )


def _cell_text(value: object) -> str:
    """A spreadsheet value as the text a person would read in the cell.

    How: None → ""; dates in ISO format (a date-time at midnight is shown as a
    date, because Excel stores plain dates as date-times); integral floats without
    ".0" (Excel stores every number as a float).
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else value.isoformat(sep=" ")
    if isinstance(value, date | time):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# ─────────────────────────────────────────────────────────────────────────────
# CSV
# ─────────────────────────────────────────────────────────────────────────────
def _extract_csv(data: bytes, file_name: str) -> ExtractionResult:
    """One TableUnit for the whole CSV file.

    How: decode, let csv.Sniffer guess the delimiter and whether row 1 is a header
    from a sample of whole lines, then parse. Without a header, columns are named
    "Column 1..N" and every row is data. Same cleanup and row limit as XLSX.
    """
    text = decode_text(data)
    if not text.strip():
        raise ExtractionError("This CSV file is empty.")
    sample = text[:CSV_SNIFF_CHARS]
    if len(text) > CSV_SNIFF_CHARS:
        # Whole lines only: a row cut in half confuses the sniffer.
        sample = sample[: sample.rfind("\n") + 1] or sample
    sniffer = csv.Sniffer()
    try:
        dialect: type[csv.Dialect] = sniffer.sniff(sample, delimiters=_CSV_DELIMITERS)
    except csv.Error:  # e.g. a single-column file has no delimiter to find
        dialect = csv.excel
    raw_rows = list(csv.reader(io.StringIO(text), dialect))
    first_row = next((row for row in raw_rows if any(c.strip() for c in row)), [])
    try:
        # Sniffer.has_header compares column types, so it says "no header" for tables
        # whose columns are all text (seen on a support-ticket export). A header row is
        # the common case, so "no header" is only believed when row 1 holds a number.
        has_header = sniffer.has_header(sample) or not _looks_headerless(first_row)
    except csv.Error:  # too little structure to judge; a header row is the common case
        has_header = True
    result = ExtractionResult()
    table = _build_table(raw_rows, has_header, "CSV", result.warnings)
    if table is None:
        raise ExtractionError("This CSV file has no data rows.")
    header, rows, first_row_number = table
    _check_row_limit(len(rows))
    result.table_units.append(TableUnit(header, rows, first_row_number))
    return result


# ─────────────────────────────────────────────────────────────────────────────
# HTML, Markdown, plain text
# ─────────────────────────────────────────────────────────────────────────────
def _extract_html(data: bytes, file_name: str) -> ExtractionResult:
    """One TextUnit with the visible page content as Markdown, plus inline images.

    Why the removals: text a reader never sees (scripts, hidden elements, comments)
    is a classic place to plant prompt injections, and navigation, footers and
    forms are noise. This is a security requirement, not just cleanup.
    How: parse with the built-in "html.parser", drop those elements, collect only
    `data:` URI images (remote URLs are never fetched), keep the alt text of the
    rest, and convert what remains of <body> with markdownify (#-headings).
    """
    from bs4 import BeautifulSoup, Comment
    from markdownify import ATX, markdownify

    soup = BeautifulSoup(decode_text(data), "html.parser")
    for comment in soup.find_all(string=lambda node: isinstance(node, Comment)):
        comment.extract()
    for element in soup.find_all(list(_HTML_DROP_TAGS)) + soup.find_all(_is_hidden_element):
        if not element.decomposed:  # already gone with a removed parent
            element.decompose()
    root = soup.body or soup
    blobs = []
    for img in root.find_all("img"):
        src = img.get("src")
        if isinstance(src, str) and (blob := _data_uri_bytes(src)) is not None:
            blobs.append(blob)
        img.replace_with(f" {img['alt']} " if img.get("alt") else "")  # never keep base64 or URLs
    result = ExtractionResult()
    images = _collect_images(blobs, "Document", result.warnings)
    text = _clean_markdown(markdownify(str(root), heading_style=ATX))
    result.text_units.append(TextUnit(text=text, images=images))
    return result


def _is_hidden_element(tag: Any) -> bool:
    """True for an HTML element hidden from readers by attribute or inline style."""
    if tag.has_attr("hidden") or str(tag.get("aria-hidden", "")).strip().lower() == "true":
        return True
    style = re.sub(r"\s+", "", str(tag.get("style", ""))).lower()
    return "display:none" in style or "visibility:hidden" in style


def _data_uri_bytes(src: str) -> bytes | None:
    """Decode a base64 `data:` URI to bytes; None for remote URLs or malformed data."""
    meta, separator, payload = src.strip().partition(",")
    meta = meta.lower()
    if not separator or not meta.startswith("data:") or not meta.endswith(";base64"):
        return None
    try:
        return base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError):
        return None


def _extract_md(data: bytes, file_name: str) -> ExtractionResult:
    """One TextUnit with the Markdown as written, minus YAML front matter (metadata, not prose)."""
    text = _FRONT_MATTER.sub("", decode_text(data), count=1)
    return ExtractionResult(text_units=[TextUnit(text=_clean_markdown(text))])


def _extract_txt(data: bytes, file_name: str) -> ExtractionResult:
    """One TextUnit with the decoded plain text."""
    return ExtractionResult(text_units=[TextUnit(text=_clean_markdown(decode_text(data)))])


# Every extractor takes (data, file_name) so the registry is uniform; most ignore the
# name, which `extract` uses for logging.
EXTRACTORS: dict[FileType, Callable[[bytes, str], ExtractionResult]] = {
    FileType.PDF: _extract_pdf,
    FileType.DOCX: _extract_docx,
    FileType.PPTX: _extract_pptx,
    FileType.XLSX: _extract_xlsx,
    FileType.CSV: _extract_csv,
    FileType.HTML: _extract_html,
    FileType.MD: _extract_md,
    FileType.TXT: _extract_txt,
}
