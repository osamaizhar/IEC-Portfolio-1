"""Chunking strategies compared by the evaluation (injected via IngestionServices.chunker).

    A     fixed_char_chunker: the naive baseline. Text is cut every 1000 characters
          with no overlap, ignoring headings, paragraphs and tables; nothing is
          added to the embedded text. Spreadsheet rows are joined with commas.
    B     the production structure-aware chunker (app.ingestion.chunking, 400 tokens).
    C250  the production chunker at 250 tokens, 15% overlap.
    C600  the production chunker at 600 tokens, 15% overlap.

Locations stay comparable across strategies: A still records pages, slides, row ranges
and the heading paths each chunk spans, so the same matching rule scores every config.
"""

from __future__ import annotations

import re
from functools import partial

from app.ingestion.chunking import ChunkDraft, chunk_document, count_tokens
from app.ingestion.pipeline import Chunker
from app.ingestion.types import ExtractionResult, TableUnit, TextUnit
from evals.metrics import SECTION_JOINER

# Config A's window. 1000 characters is the classic tutorial default (~250 tokens).
FIXED_CHUNK_CHARS = 1000
# Database column `chunks.section` is 512 characters; a long span's paths are cut to fit.
_SECTION_MAX_CHARS = 500
# Configs C use the plan's 15% overlap.
_OVERLAP_SHARE = 0.15

_HEADING = re.compile(r"^(#{1,3})\s+(.*\S)\s*$", re.MULTILINE)


def _heading_paths(text: str) -> list[tuple[int, str]]:
    """(offset, heading path) for every heading, e.g. (120, "Policy > Passwords")."""
    stack: list[tuple[int, str]] = []
    paths: list[tuple[int, str]] = []
    for match in _HEADING.finditer(text):
        level = len(match.group(1))
        stack = [(lvl, title) for lvl, title in stack if lvl < level]
        stack.append((level, match.group(2).strip()))
        paths.append((match.start(), " > ".join(title for _, title in stack)))
    return paths


def _paths_in(paths: list[tuple[int, str]], start: int, end: int) -> list[str]:
    """Heading paths active anywhere in text[start:end], in order, without repeats."""
    found = [p for offset, p in paths if offset <= start][-1:]  # the one already open
    found += [p for offset, p in paths if start < offset < end]
    return list(dict.fromkeys(found))


def _range_label(units: list[TextUnit]) -> str:
    labels = [u.location_label for u in units if u.location_label]
    if not labels:
        return ""
    return labels[0] if labels[0] == labels[-1] else f"{labels[0]} to {labels[-1]}"


def _prose(units: list[TextUnit]) -> list[ChunkDraft]:
    joined, spans = "", []
    for unit in units:
        if joined:
            joined += "\n\n"
        spans.append((len(joined), len(joined) + len(unit.text), unit))
        joined += unit.text
    paths = _heading_paths(joined)
    drafts = []
    for start in range(0, len(joined), FIXED_CHUNK_CHARS):
        end = min(start + FIXED_CHUNK_CHARS, len(joined))
        text = joined[start:end].strip()
        if not text:
            continue
        covered = [u for s, e, u in spans if s < end and e > start]
        pages = [u.page for u in covered if u.page is not None]
        sections = _paths_in(paths, start, end)
        section = SECTION_JOINER.join(sections)[:_SECTION_MAX_CHARS]
        drafts.append(
            ChunkDraft(
                text=text,
                embed_text=text,  # baseline: no "file > section" context header
                section=section,
                location_label=_range_label(covered) or (sections[0] if sections else ""),
                page_start=min(pages) if pages else None,
                page_end=max(pages) if pages else None,
                token_count=count_tokens(text),
            )
        )
    return drafts


def _rows_label(table: TableUnit, first: int, last: int) -> str:
    rows = f"row {first}" if first == last else f"rows {first} to {last}"
    return f"Sheet {table.sheet}, {rows}" if table.sheet else rows[0].upper() + rows[1:]


def _table(table: TableUnit) -> list[ChunkDraft]:
    lines = [(", ".join(table.header), table.first_row_number - 1)]
    lines += [
        (", ".join(row), table.first_row_number + i)
        for i, row in enumerate(table.rows)
        if any(cell.strip() for cell in row)
    ]
    drafts: list[ChunkDraft] = []
    group: list[tuple[str, int]] = []

    def flush() -> None:
        text = "\n".join(line for line, _ in group)
        drafts.append(
            ChunkDraft(
                text=text,
                embed_text=text,
                section=table.sheet or "",
                location_label=_rows_label(table, max(group[0][1], 1), group[-1][1]),
                page_start=None,
                page_end=None,
                token_count=count_tokens(text),
            )
        )

    size = 0
    for line, number in lines:
        if group and size + len(line) + 1 > FIXED_CHUNK_CHARS:
            flush()
            group, size = [], 0
        group.append((line, number))
        size += len(line) + 1
    if group:
        flush()
    return drafts


def fixed_char_chunker(result: ExtractionResult, file_name: str) -> list[ChunkDraft]:
    """Config A: fixed 1000-character windows (see module docstring)."""
    drafts = _prose(result.text_units) if result.text_units else []
    for table in result.table_units:
        drafts.extend(_table(table))
    return drafts


def sized_chunker(size: int) -> Chunker:
    """The production chunker at another size, with 15% overlap (configs C)."""
    return partial(chunk_document, size=size, overlap=round(size * _OVERLAP_SHARE))
