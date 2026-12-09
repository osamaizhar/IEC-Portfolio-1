"""Unit tests for the chunking rules (sizes, overlap, sections, tables, locations, rows)."""

from __future__ import annotations

import pytest

pytest.importorskip("tiktoken")
pytest.importorskip("langchain_text_splitters")

from app.config import CHUNK_SIZE_TOKENS, MIN_CHUNK_TOKENS, TABLE_MAX_TOKENS  # noqa: E402
from app.ingestion import chunking  # noqa: E402
from app.ingestion.chunking import (  # noqa: E402
    chunk_prose,
    chunk_table,
    clean_text,
    count_tokens,
)
from app.ingestion.types import TableUnit, TextUnit  # noqa: E402

SENTENCE = "Employees receive paid leave after completing their probation period. "


def test_clean_text_rejoins_hyphenated_words_and_collapses_blank_lines() -> None:
    assert clean_text("infor-\nmation\n\n\n\nnext") == "information\n\nnext"


def test_chunks_never_exceed_the_size_limit() -> None:
    unit = TextUnit(text="# Policy\n\n" + SENTENCE * 300)
    drafts = chunk_prose([unit], "policy.md")

    assert len(drafts) > 1
    assert all(d.token_count <= CHUNK_SIZE_TOKENS + MIN_CHUNK_TOKENS for d in drafts)


def test_heading_path_becomes_section_and_embed_header() -> None:
    unit = TextUnit(text="# Leave policy\n\n## Sick leave\n\n" + SENTENCE * 10)
    drafts = chunk_prose([unit], "hr.md")

    assert drafts[0].section == "Leave policy > Sick leave"
    assert drafts[0].embed_text.startswith("hr.md > Leave policy > Sick leave\n\n")
    assert not drafts[0].text.startswith("hr.md")  # the header is for embedding only


def test_small_table_stays_whole() -> None:
    table = "| Plan | Days |\n|---|---|\n| Basic | 10 |\n| Plus | 15 |"
    unit = TextUnit(text="# Benefits\n\n" + SENTENCE * 3 + "\n\n" + table)
    drafts = chunk_prose([unit], "b.md")

    assert any(table in d.text for d in drafts)


def test_large_table_is_split_by_rows_with_the_header_repeated() -> None:
    rows = "\n".join(f"| Employee {i} | Department {i} | {i * 100} |" for i in range(400))
    table = "| Name | Team | Salary |\n|---|---|---|\n" + rows
    assert count_tokens(table) > TABLE_MAX_TOKENS
    drafts = chunk_prose([TextUnit(text=table)], "t.md")

    assert len(drafts) > 1
    assert all(d.text.startswith("| Name | Team | Salary |\n|---|---|---|") for d in drafts)


def test_chunk_spanning_pages_gets_a_page_range() -> None:
    units = [
        TextUnit(text="Short start of a paragraph that", location_label="Page 1", page=1),
        TextUnit(text="continues on the next page " + SENTENCE, location_label="Page 2", page=2),
    ]
    drafts = chunk_prose(units, "doc.pdf")

    assert drafts[0].page_start == 1
    assert drafts[0].page_end == 2
    assert drafts[0].location_label == "Pages 1 to 2"


def test_plain_text_without_headings_gets_part_labels() -> None:
    drafts = chunk_prose([TextUnit(text=SENTENCE * 200)], "notes.txt")

    assert drafts[0].location_label == f"Part 1 of {len(drafts)}"


def test_heading_only_pieces_are_dropped() -> None:
    drafts = chunk_prose([TextUnit(text="# Title\n\n## Subtitle\n\n" + SENTENCE * 5)], "x.md")

    assert all(d.text.strip() not in {"# Title", "## Subtitle"} for d in drafts)


def test_table_rows_carry_column_names_and_row_numbers() -> None:
    table = TableUnit(
        header=["Region", "Revenue"],
        rows=[["North", "1.2M"], ["South", ""]],
        first_row_number=2,
        sheet="Sales",
    )
    drafts = chunk_table(table, "sales.xlsx")

    assert drafts[0].text == "Region: North; Revenue: 1.2M\nRegion: South"
    assert drafts[0].location_label == "Sheet Sales, rows 2 to 3"
    assert drafts[0].embed_text.startswith("sales.xlsx > Sales")


def _section_texts(text: str) -> list[tuple[str, str]]:
    """(heading path, section text) pairs, for checking where lines land."""
    return [(path, text[start:end]) for start, end, path in chunking._sections(text)]


def test_label_above_a_heading_moves_into_that_heading_section() -> None:
    """A slide badge ("Tactic 1") above a title belongs to the title's section."""
    text = (
        "# Guide\n\nIntro paragraph about all tactics.\n\n**Tactic 1**\n\n"
        "## Drive sales pipeline\n\nUse lead forms.\n\n**Tactic 2**\n\n"
        "## Expand into new markets\n\nTarget new regions."
    )
    sections = _section_texts(text)
    by_path = dict(sections)
    assert "Tactic 1" not in by_path["Guide"]
    assert by_path["Guide > Drive sales pipeline"].startswith("**Tactic 1**")
    assert "Tactic 2" not in by_path["Guide > Drive sales pipeline"]
    assert by_path["Guide > Expand into new markets"].startswith("**Tactic 2**")
    assert "".join(t for _, t in sections) == text  # nothing lost or duplicated


@pytest.mark.parametrize(
    "last_line",
    [
        "This is the last sentence of a normal paragraph.",  # a sentence, not a label
        "- a bullet item",  # list content
        "| a | table |",  # table row
        "A heading-like line that is far too long to be a short section label",
    ],
)
def test_ordinary_last_lines_stay_in_their_section(last_line: str) -> None:
    text = f"# One\n\nBody.\n\n{last_line}\n\n# Two\n\nMore."
    assert last_line in dict(_section_texts(text))["One"]


def test_label_glued_to_a_paragraph_is_not_moved() -> None:
    """Without a blank line above, a short line is the end of a paragraph."""
    text = "# One\n\nFirst line of a paragraph\nand more\n\n# Two\n\nBody."
    assert "and more" in dict(_section_texts(text))["One"]


def test_label_chunk_answers_what_the_label_is() -> None:
    """End to end: the chunk for the section carries its label."""
    body = " ".join(["Use lead gen forms and retargeting to grow the pipeline."] * 8)
    unit = TextUnit(
        text=f"# Guide\n\n{body}\n\n**Tactic 1**\n\n## Drive sales pipeline\n\n{body}",
        location_label="Page 1",
        page=1,
    )
    drafts = chunking.chunk_prose([unit], "tactics.pdf")
    [labelled] = [d for d in drafts if d.section == "Guide > Drive sales pipeline"]
    assert "Tactic 1" in labelled.text
    assert all("Tactic 1" not in d.text for d in drafts if d.section == "Guide")
