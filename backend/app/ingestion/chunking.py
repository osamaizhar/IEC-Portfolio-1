"""Turn extracted units into retrievable chunks (structure-aware recursive chunking).

Strategy (justified in docs/build-plan.html → "Chunking strategy"):
    Prose (PDF, DOCX, PPTX, HTML, MD, TXT)
        1. Clean each unit (Unicode NFKC, re-join hyphenated words, collapse blank lines).
        2. Join units into one text, remembering where each unit (page/slide) starts, so
           a chunk can span a page break and still map back to its pages.
        3. Split into sections at #, ##, ### headings and record the heading path
           ("Leave policy > Sick leave"). A short label line right above a heading
           ("Tactic 1") belongs to that heading's section, not to the one before it.
        4. Inside a section, keep Markdown tables whole up to TABLE_MAX_TOKENS (bigger
           tables are split by rows with the header repeated); split other text
           recursively (paragraph → line → sentence → word) into CHUNK_SIZE_TOKENS
           pieces with CHUNK_OVERLAP_TOKENS overlap.
        5. Merge pieces under MIN_CHUNK_TOKENS into a neighbour in the same section, and
           drop pieces that are only headings (the heading path already carries them).
    Spreadsheets (XLSX, CSV)
        Rows are written as "Column: value; Column: value" lines and grouped up to
        CHUNK_SIZE_TOKENS, so every chunk carries its column names into the embedding.

Every chunk gets a short context header for embedding only ("file > section"), which
helps a chunk like "it applies after 6 months" match a question about sick leave.
"""

from __future__ import annotations

import bisect
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

import tiktoken
from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.config import (
    CHUNK_OVERLAP_TOKENS,
    CHUNK_SIZE_TOKENS,
    MIN_CHUNK_TOKENS,
    SECTION_LABEL_MAX_CHARS,
    TABLE_MAX_TOKENS,
    TOKENIZER_ENCODING,
)
from app.ingestion.types import ExtractionResult, TableUnit, TextUnit

# A Markdown heading of level 1-3 on its own line. Deeper levels stay as body text.
_HEADING = re.compile(r"^(#{1,3})\s+(.*\S)\s*$")
# Bullets, numbered items and table rows are content, never section labels.
_LIST_OR_TABLE_LINE = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|\|)")
# Separators tried in order: paragraph, line, sentence end, word, character.
_SEPARATORS = ["\n\n", "\n", ". ", "? ", "! ", "; ", " ", ""]


@dataclass
class ChunkDraft:
    """A chunk ready to embed and store.

    Attributes:
        text: What is stored and shown to the user (no context header).
        embed_text: What is embedded: "file > section" header + text.
        section: Heading path or sheet name ("" when none).
        location_label: Citation location, e.g. "Page 4", "Slides 3 to 4",
            "Sheet Sales, rows 2 to 41".
        page_start / page_end: Page or slide range; None for formats without pages.
        token_count: Size of `text`, measured with the local tokenizer.
    """

    text: str
    embed_text: str
    section: str
    location_label: str
    page_start: int | None
    page_end: int | None
    token_count: int


@dataclass
class _Piece:
    """An intermediate piece of text with its absolute position in the joined document."""

    text: str
    start: int
    end: int
    section: str


@lru_cache(maxsize=1)
def _encoding() -> tiktoken.Encoding:
    """Load the tokenizer once."""
    return tiktoken.get_encoding(TOKENIZER_ENCODING)


def count_tokens(text: str) -> int:
    """Number of tokens in `text` (used only to size chunks consistently)."""
    return len(_encoding().encode(text, disallowed_special=()))


def token_windows(text: str, size: int, overlap: int) -> list[str]:
    """Split text into windows of at most `size` tokens, each overlapping the last by
    `overlap` tokens. Short text comes back as one window."""
    tokens = _encoding().encode(text, disallowed_special=())
    if len(tokens) <= size:
        return [text]
    step = size - overlap
    return [_encoding().decode(tokens[i : i + size]) for i in range(0, len(tokens) - overlap, step)]


def clean_text(text: str) -> str:
    """Normalise extracted text without changing its meaning."""
    text = unicodedata.normalize("NFKC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)  # "infor-\nmation" → "information"
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


@lru_cache(maxsize=8)
def _splitter(size: int, overlap: int) -> RecursiveCharacterTextSplitter:
    """Token-measured recursive splitter (built once per size, reused after)."""
    return RecursiveCharacterTextSplitter.from_tiktoken_encoder(
        encoding_name=TOKENIZER_ENCODING,
        chunk_size=size,
        chunk_overlap=overlap,
        separators=_SEPARATORS,
        keep_separator="end",  # sentence punctuation stays with its sentence
        add_start_index=True,  # lets us map each piece back to its page
    )


# ── Prose ────────────────────────────────────────────────────────────────────────
def _is_label(line: str) -> bool:
    """A short standalone line such as "**Tactic 1**" or "Step 3" (not a sentence,
    list item or table row)."""
    plain = line.strip().strip("*_` ").strip()
    return (
        0 < len(plain) <= SECTION_LABEL_MAX_CHARS
        and _LIST_OR_TABLE_LINE.match(line) is None
        and not plain.endswith((".", ",", ";", ":", "!", "?"))
    )


def _label_start(lines: list[tuple[int, str]]) -> int | None:
    """Offset of a label line that ends the section so far, or None.

    Why: slide-style PDFs place a badge ("Tactic 1") above each title. Split at the
    heading alone, the badge becomes the last line of the previous section and no
    chunk says what "Tactic 1" is, so the model rightly refuses. The label must be
    the last non-blank line and stand alone (a blank line, or nothing, above it), so
    the last line of an ordinary paragraph is never moved.
    """
    filled = [i for i, (_, line) in enumerate(lines) if line.strip()]
    if not filled:
        return None
    last = filled[-1]
    start, line = lines[last]
    standalone = last == 0 or not lines[last - 1][1].strip()
    return start if standalone and _is_label(line) else None


def _sections(text: str) -> list[tuple[int, int, str]]:
    """Split the joined text at headings. Returns (start, end, heading path) spans."""
    spans: list[tuple[int, int, str]] = []
    stack: list[tuple[int, str]] = []  # (level, title) of the current heading path
    current_start, current_path, offset = 0, "", 0
    lines: list[tuple[int, str]] = []  # (offset, line) of the current section so far
    for line in text.split("\n"):
        match = _HEADING.match(line)
        if match:
            boundary = _label_start(lines)
            boundary = offset if boundary is None else boundary
            if boundary > current_start:
                spans.append((current_start, boundary, current_path))
            level = len(match.group(1))
            stack = [(lvl, title) for lvl, title in stack if lvl < level] + [
                (level, match.group(2))
            ]
            current_start, current_path = boundary, " > ".join(title for _, title in stack)
            lines = []
        lines.append((offset, line))
        offset += len(line) + 1  # +1 for the newline
    if len(text) > current_start:
        spans.append((current_start, len(text), current_path))
    return spans


def _blocks(section: str) -> list[tuple[int, str, bool]]:
    """Split a section into (offset, text, is_table) blocks; tables are runs of | lines."""
    blocks: list[tuple[int, str, bool]] = []
    offset = 0
    current: list[str] = []
    current_start, current_is_table = 0, False
    for line in section.split("\n"):
        is_table = line.lstrip().startswith("|")
        if current and is_table != current_is_table:
            blocks.append((current_start, "\n".join(current), current_is_table))
            current = []
        if not current:
            current_start, current_is_table = offset, is_table
        current.append(line)
        offset += len(line) + 1
    if current:
        blocks.append((current_start, "\n".join(current), current_is_table))
    return blocks


def _split_table(table: str, start: int, section: str, size: int) -> list[_Piece]:
    """Keep a table whole if it fits; otherwise split by rows, repeating the header."""
    if count_tokens(table) <= TABLE_MAX_TOKENS:
        return [_Piece(table, start, start + len(table), section)]
    lines = table.split("\n")
    header, rows = lines[:2], lines[2:]  # header row + the |---| separator row
    header_text = "\n".join(header)
    pieces: list[_Piece] = []
    group: list[str] = []
    row_offset = start + len(header_text) + 1
    group_start = row_offset
    for row in rows:
        candidate = "\n".join([header_text, *group, row])
        if group and count_tokens(candidate) > size:
            body = "\n".join([header_text, *group])
            pieces.append(_Piece(body, group_start, row_offset, section))
            group, group_start = [], row_offset
        group.append(row)
        row_offset += len(row) + 1
    if group:
        pieces.append(_Piece("\n".join([header_text, *group]), group_start, row_offset, section))
    return pieces


def _is_only_headings(text: str) -> bool:
    """True when a piece holds nothing but heading lines."""
    lines = [line for line in text.split("\n") if line.strip()]
    return bool(lines) and all(_HEADING.match(line) for line in lines)


def _merge_small(pieces: list[_Piece]) -> list[_Piece]:
    """Merge tiny pieces into a same-section neighbour; drop heading-only pieces."""
    merged: list[_Piece] = []
    carry: _Piece | None = None  # a tiny piece waiting to join the next one
    for piece in pieces:
        if carry is not None and carry.section == piece.section:
            piece = _Piece(f"{carry.text}\n\n{piece.text}", carry.start, piece.end, piece.section)
            carry = None
        elif carry is not None:
            merged.append(carry)  # nothing to join in its section: keep it as is
            carry = None

        if count_tokens(piece.text) >= MIN_CHUNK_TOKENS:
            merged.append(piece)
        elif merged and merged[-1].section == piece.section:
            prev = merged[-1]
            merged[-1] = _Piece(f"{prev.text}\n\n{piece.text}", prev.start, piece.end, prev.section)
        else:
            carry = piece
    if carry is not None:
        merged.append(carry)
    return [p for p in merged if not _is_only_headings(p.text)]


def _range_label(units: list[TextUnit], first: int, last: int) -> str:
    """Citation label for a span of units: "Page 4", "Pages 4 to 5", "Slides 2 to 3"."""
    a, b = units[first], units[last]
    if first == last or a.page is None or b.page is None:
        return a.location_label
    noun = "Slides" if a.location_label.startswith("Slide") else "Pages"
    return f"{noun} {a.page} to {b.page}"


def chunk_prose(
    units: list[TextUnit],
    file_name: str,
    size: int = CHUNK_SIZE_TOKENS,
    overlap: int = CHUNK_OVERLAP_TOKENS,
) -> list[ChunkDraft]:
    """Chunk prose units (see module docstring, steps 1-5).

    `size` and `overlap` default to the production values; the evaluation passes
    other values to compare chunk sizes (configs C).
    """
    cleaned = [clean_text(unit.text) for unit in units]
    starts: list[int] = []
    parts: list[str] = []
    offset = 0
    for text in cleaned:
        starts.append(offset)
        parts.append(text)
        offset += len(text) + 2  # units are joined with a blank line
    joined = "\n\n".join(parts)
    if not joined.strip():
        return []

    pieces: list[_Piece] = []
    for sec_start, sec_end, path in _sections(joined):
        for block_offset, block, is_table in _blocks(joined[sec_start:sec_end]):
            if not block.strip():
                continue
            absolute = sec_start + block_offset
            if is_table:
                pieces.extend(_split_table(block, absolute, path, size))
                continue
            for doc in _splitter(size, overlap).create_documents([block]):
                start = absolute + int(doc.metadata.get("start_index", 0))
                pieces.append(_Piece(doc.page_content, start, start + len(doc.page_content), path))

    drafts: list[ChunkDraft] = []
    has_pages = any(unit.page is not None for unit in units)
    for piece in _merge_small(pieces):
        first = max(bisect.bisect_right(starts, piece.start) - 1, 0)
        last = max(bisect.bisect_right(starts, max(piece.end - 1, piece.start)) - 1, first)
        label = _range_label(units, first, last) if has_pages else piece.section
        drafts.append(
            ChunkDraft(
                text=piece.text,
                embed_text=_with_header(file_name, piece.section, piece.text),
                section=piece.section,
                location_label=label,
                page_start=units[first].page,
                page_end=units[last].page,
                token_count=count_tokens(piece.text),
            )
        )
    # Formats without pages or headings (plain TXT) still need a citable location.
    for index, draft in enumerate(drafts, start=1):
        if not draft.location_label:
            draft.location_label = f"Part {index} of {len(drafts)}"
    return drafts


# ── Spreadsheets ─────────────────────────────────────────────────────────────────
def _row_line(header: list[str], row: list[str]) -> str:
    """One row as "Column: value; Column: value" (empty cells left out)."""
    return "; ".join(f"{name}: {value}" for name, value in zip(header, row, strict=False) if value)


def _rows_label(table: TableUnit, first: int, last: int) -> str:
    """Citation label for a block of rows, e.g. "Sheet Sales, rows 2 to 41"."""
    rows = f"row {first}" if first == last else f"rows {first} to {last}"
    return f"Sheet {table.sheet}, {rows}" if table.sheet else rows.capitalize()


def chunk_table(
    table: TableUnit, file_name: str, size: int = CHUNK_SIZE_TOKENS
) -> list[ChunkDraft]:
    """Group a table's rows into chunks of at most `size` tokens."""
    drafts: list[ChunkDraft] = []
    # "Sheet > title" gives every row group its table context in the embedding.
    section = " > ".join(part for part in (table.sheet, table.title) if part)
    group: list[str] = []
    group_first = table.first_row_number

    def flush(last_row: int) -> None:
        text = "\n".join(group)
        drafts.append(
            ChunkDraft(
                text=text,
                embed_text=_with_header(file_name, section, text),
                section=section,
                location_label=_rows_label(table, group_first, last_row),
                page_start=None,
                page_end=None,
                token_count=count_tokens(text),
            )
        )

    for offset, row in enumerate(table.rows):
        line = _row_line(table.header, row)
        if not line:
            continue  # an all-empty row adds nothing
        row_number = table.first_row_number + offset
        if group and count_tokens("\n".join([*group, line])) > size:
            flush(row_number - 1)
            group, group_first = [], row_number
        group.append(line)
    if group:
        flush(table.first_row_number + len(table.rows) - 1)
    return drafts


def _with_header(file_name: str, section: str, text: str) -> str:
    """Prefix the embedding text with "file > section" context."""
    header = f"{file_name} > {section}" if section else file_name
    return f"{header}\n\n{text}"


def chunk_document(
    result: ExtractionResult,
    file_name: str,
    size: int = CHUNK_SIZE_TOKENS,
    overlap: int = CHUNK_OVERLAP_TOKENS,
) -> list[ChunkDraft]:
    """All text chunks for one extracted document, in reading order."""
    drafts = chunk_prose(result.text_units, file_name, size, overlap) if result.text_units else []
    for table in result.table_units:
        drafts.extend(chunk_table(table, file_name, size))
    return drafts
