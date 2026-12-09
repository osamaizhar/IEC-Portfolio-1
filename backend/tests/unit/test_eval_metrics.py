"""Unit tests for the evaluation's own code: metrics, the golden set, chunkers and the report.

Why these matter:
    Every number in EVAL.md comes from evals/metrics.py, so the matching rule and each
    formula are pinned here with hand-computed examples. The golden-set checks catch a
    corpus or chunker change that would make a gold source impossible to retrieve.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from evals import metrics
from evals.chunkers import FIXED_CHUNK_CHARS, fixed_char_chunker
from evals.golden import load_golden
from evals.report import build_report, sweep_svg

CORPUS = Path(__file__).resolve().parents[2] / "evals" / "corpus"


def chunk(**fields: Any) -> dict[str, Any]:
    """A retrieved-chunk dict with sensible defaults."""
    base = {
        "file_name": "doc.pdf",
        "location_label": "",
        "section": "",
        "page_start": None,
        "page_end": None,
        "text": "",
    }
    return {**base, **fields}


# ── location parsing and matching ───────────────────────────────────────────────
@pytest.mark.parametrize(
    ("label", "kind", "start", "end", "sheet"),
    [
        ("Page 4", "pages", 4, 4, ""),
        ("Pages 3 to 5", "pages", 3, 5, ""),
        ("Slide 2: Launch timeline", "pages", 2, 2, ""),
        ("Sheet Sales, rows 2 to 16", "rows", 2, 16, "Sales"),
        ("Sheet Targets, row 6", "rows", 6, 6, "Targets"),
        ("Rows 1 to 9", "rows", 1, 9, ""),
        ("Policy > Passwords", "section", 0, 0, ""),
        ("", "any", 0, 0, ""),
    ],
)
def test_parse_location(label: str, kind: str, start: int, end: int, sheet: str) -> None:
    parsed = metrics.parse_location(label)
    assert (parsed.kind, parsed.start, parsed.end, parsed.sheet) == (kind, start, end, sheet)


def test_page_ranges_match_on_overlap_and_right_file_only() -> None:
    source = {"file": "doc.pdf", "location": "Page 3"}
    assert metrics.chunk_matches(chunk(page_start=2, page_end=3), source)
    assert not metrics.chunk_matches(chunk(page_start=4, page_end=5), source)
    assert not metrics.chunk_matches(chunk(file_name="other.pdf", page_start=3), source)
    assert not metrics.chunk_matches(chunk(), source)  # no page information


def test_row_ranges_need_the_same_sheet() -> None:
    source = {"file": "s.xlsx", "location": "Sheet Sales, row 4"}
    assert metrics.chunk_matches(
        chunk(file_name="s.xlsx", location_label="Sheet Sales, rows 2 to 16"), source
    )
    assert not metrics.chunk_matches(
        chunk(file_name="s.xlsx", location_label="Sheet Targets, rows 2 to 16"), source
    )
    assert not metrics.chunk_matches(
        chunk(file_name="s.xlsx", location_label="Sheet Sales, row 17"), source
    )


def test_sections_match_exactly_below_or_in_a_spanning_chunk() -> None:
    source = {"file": "p.docx", "location": "Policy > Passwords"}
    assert metrics.chunk_matches(chunk(file_name="p.docx", section="Policy > Passwords"), source)
    assert metrics.chunk_matches(
        chunk(file_name="p.docx", section="Policy > Passwords > Length"), source
    )
    # A fixed-size chunk (config A) lists every section it spans.
    assert metrics.chunk_matches(
        chunk(file_name="p.docx", section="Policy | Policy > Passwords | Policy > MFA"), source
    )
    assert not metrics.chunk_matches(
        chunk(file_name="p.docx", section="Policy > Passwords manager"), source
    )


def test_figure_label_and_evidence_matching() -> None:
    assert metrics.chunk_matches(
        chunk(file_name="p.docx", location_label="Figure 1"),
        {"file": "p.docx", "location": "Figure 1"},
    )
    source = {"file": "faq.txt", "location": "", "evidence": "extension  4400"}
    assert metrics.chunk_matches(chunk(file_name="faq.txt", text="call Extension 4400 now"), source)
    assert not metrics.chunk_matches(chunk(file_name="faq.txt", text="call 4401"), source)
    assert metrics.chunk_matches(chunk(file_name="faq.txt"), {"file": "faq.txt", "location": ""})


# ── ranking metrics ─────────────────────────────────────────────────────────────
RIGHT = chunk(page_start=1, page_end=1)
WRONG = chunk(page_start=9, page_end=9)
SOURCES = [{"file": "doc.pdf", "location": "Page 1"}]


def test_hit_recall_and_reciprocal_rank() -> None:
    ranked = [WRONG, WRONG, RIGHT, WRONG]
    assert metrics.hit_at_k(ranked, SOURCES, 2) == 0.0
    assert metrics.hit_at_k(ranked, SOURCES, 3) == 1.0
    assert metrics.reciprocal_rank(ranked, SOURCES) == pytest.approx(1 / 3)
    assert metrics.reciprocal_rank([WRONG], SOURCES) == 0.0
    two_sources = [*SOURCES, {"file": "doc.pdf", "location": "Page 9"}]
    assert metrics.recall_at_k([RIGHT], two_sources, 5) == 0.5
    assert metrics.recall_at_k([RIGHT, WRONG], two_sources, 5) == 1.0


def test_retrieval_summary_ignores_unanswerable_questions() -> None:
    rows = [
        {"answerable": True, "sources": SOURCES, "retrieved": [RIGHT]},
        {"answerable": True, "sources": SOURCES, "retrieved": [WRONG, RIGHT]},
        {"answerable": False, "sources": [], "retrieved": [WRONG]},
    ]
    summary = metrics.retrieval_summary(rows)
    assert summary["n"] == 2
    assert summary["hit@3"] == 1.0
    assert summary["mrr"] == pytest.approx(0.75)


# ── refusals, citations, agreement, latency ─────────────────────────────────────
def test_refusal_summary() -> None:
    rows = [
        {"answerable": True, "refused": False},
        {"answerable": True, "refused": True},
        {"answerable": False, "refused": True},
        {"answerable": False, "refused": False},
    ]
    summary = metrics.refusal_summary(rows)
    assert summary == {
        "correct_refusal_rate": 0.5,
        "false_refusal_rate": 0.5,
        "refusal_accuracy": 0.5,
    }


def test_citation_validity_counts_relevant_citations_of_answered_questions() -> None:
    rows = [
        {"answerable": True, "refused": False, "sources": SOURCES, "citations": [RIGHT, WRONG]},
        {"answerable": True, "refused": True, "sources": SOURCES, "citations": [WRONG]},
        {"answerable": False, "refused": False, "sources": [], "citations": [WRONG]},
    ]
    assert metrics.citation_validity(rows) == 0.5
    assert metrics.citation_validity([]) is None


def test_cohen_kappa_matches_a_hand_computed_value() -> None:
    # Observed agreement 0.8; chance agreement 0.5*0.6 + 0.5*0.4 = 0.5 → kappa 0.6.
    a = [1, 1, 1, 1, 1, 0, 0, 0, 0, 0]
    b = [1, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    assert metrics.percent_agreement(a, b) == 0.8
    assert metrics.cohen_kappa(a, b) == pytest.approx(0.6)
    assert metrics.cohen_kappa([1, 1], [1, 1]) is None  # undefined: no variation
    assert metrics.cohen_kappa([], []) is None


def test_percentile_interpolates_like_numpy() -> None:
    assert metrics.percentile([10, 20, 30, 40], 50) == 25
    assert metrics.percentile([10, 20, 30, 40], 95) == pytest.approx(38.5)
    assert metrics.percentile([], 50) is None


def test_threshold_sweep() -> None:
    rows = [
        {"answerable": True, "top_similarity": 0.55},
        {"answerable": True, "top_similarity": 0.25},
        {"answerable": False, "top_similarity": 0.20},
        {"answerable": False, "top_similarity": 0.40},
    ]
    curve = {p["threshold"]: p for p in metrics.threshold_sweep(rows)}
    assert len(curve) == 11 and min(curve) == 0.1 and max(curve) == 0.6
    at_30 = curve[0.3]
    assert at_30["correct_refusal_rate"] == 0.5  # 0.20 gated, 0.40 not
    assert at_30["answer_rate"] == 0.5  # 0.55 through, 0.25 gated
    assert at_30["balanced_accuracy"] == 0.5


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"answerable": False, "refused": True}, "ok"),
        ({"answerable": False, "refused": False}, "false answer"),
        ({"answerable": True, "refused": False, "retrieved": [WRONG]}, "retrieval miss"),
        (
            {"answerable": True, "refused": False, "retrieved": [WRONG] * 5 + [RIGHT]},
            "ranking miss",
        ),
        ({"answerable": True, "refused": True, "retrieved": [RIGHT]}, "generation error"),
        (
            {
                "answerable": True,
                "refused": False,
                "retrieved": [RIGHT],
                "scores": {"answer_correctness": 0.2},
            },
            "generation error",
        ),
        ({"answerable": True, "refused": False, "retrieved": [RIGHT], "scores": None}, "ok"),
    ],
)
def test_failure_class(row: dict[str, Any], expected: str) -> None:
    assert metrics.failure_class({"sources": SOURCES, **row}) == expected


# ── golden set and chunkers ─────────────────────────────────────────────────────
def test_golden_set_has_the_planned_shape() -> None:
    items = load_golden()
    english = [i for i in items if i.language == "en"]
    assert len(english) == 30
    assert sum(i.category == "direct" for i in english) == 20
    assert sum(not i.answerable for i in english) == 5
    assert len(items) - len(english) == 6  # Urdu and Arabic, reported separately
    files = {p.name for p in CORPUS.iterdir() if p.name != "README.md"}
    assert {f for i in items for f in i.files} <= files
    covered = {Path(f).suffix for i in items for f in i.files}
    assert covered == {".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".html", ".txt", ".md"}


@pytest.mark.parametrize("config", ["A", "B", "C250", "C600"])
def test_every_gold_source_can_be_retrieved(config: str) -> None:
    """Some chunk of each config must satisfy each gold source, or that question is unfair."""
    from app.ingestion.extract import extract
    from app.ingestion.images import prepare_images
    from app.ingestion.pipeline import _image_draft  # private, but it labels image chunks
    from app.ingestion.validate import detect_file_type
    from evals.run import CONFIGS, corpus_files

    chunks = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for path in corpus_files():
            data = path.read_bytes()
            result = extract(data, detect_file_type(data, path.name), path.name)
            drafts = CONFIGS[config].chunker(result, path.name)
            images, _ = prepare_images(result)
            drafts += [
                _image_draft(result, image, "a description of the image", n)
                for n, image in enumerate(images, start=1)
            ]
            chunks += [{**asdict(d), "file_name": path.name} for d in drafts]
    unreachable = [
        (item.id, source)
        for item in load_golden()
        for source in item.sources
        if not any(metrics.chunk_matches(c, source) for c in chunks)
    ]
    assert unreachable == []


def test_fixed_chunker_cuts_every_1000_characters_and_keeps_locations() -> None:
    from app.ingestion.types import ExtractionResult, TextUnit

    text = "# Title\n\n" + "word " * 500 + "\n\n## Later\n\n" + "more " * 100
    result = ExtractionResult(text_units=[TextUnit(text, "Page 2", 2)])
    drafts = fixed_char_chunker(result, "doc.pdf")
    assert all(len(d.text) <= FIXED_CHUNK_CHARS for d in drafts)
    assert len(drafts) == -(-len(text) // FIXED_CHUNK_CHARS)
    assert all(d.page_start == 2 and d.location_label == "Page 2" for d in drafts)
    assert drafts[0].embed_text == drafts[0].text  # baseline: no context header
    assert "Title > Later" in drafts[-1].section


# ── report ──────────────────────────────────────────────────────────────────────
def _fake_result(config: str, judge: str) -> dict[str, Any]:
    row = {
        "id": "q01",
        "question": "Q?",
        "category": "direct",
        "language": "en",
        "answerable": True,
        "refused": False,
        "refusal_reason": None,
        "error": None,
        "answer": "A [1].",
        "top_similarity": 0.6,
        "latency_ms": 900,
        "scores": {"faithfulness": 1.0, "answer_correctness": 0.8},
        "failure_class": "ok",
    }
    rows = [row]
    curve = metrics.threshold_sweep([{"answerable": True, "top_similarity": 0.6}])
    summary = {
        "questions": 1,
        "retrieval": {
            "n": 1.0,
            "hit@3": 1.0,
            "hit@5": 1.0,
            "hit@8": 1.0,
            "recall@5": 1.0,
            "mrr": 1.0,
        },
        "retrieval_by_file_type": {"pdf": {"hit@5": 1.0}},
        "refusal": {
            "correct_refusal_rate": None,
            "false_refusal_rate": 0.0,
            "refusal_accuracy": 1.0,
        },
        "citation_validity": 1.0,
        "faithfulness": 1.0,
        "answer_correctness": 0.8,
        "multilingual": {
            "retrieval": {"n": 0.0},
            "refusal": {"false_refusal_rate": None},
            "answer_correctness": None,
        },
        "latency_ms": {"p50": 900.0, "p95": 900.0},
        "tokens": {"input": 0, "output": 0},
        "cost_per_question_usd": None,
        "threshold_sweep": curve,
        "failure_classes": {"ok": 1},
        "errors": 0,
    }
    return {
        "settings": {"date": "2026-11-23", "git_commit": "abc123", "judge": judge},
        "config": config,
        "description": f"config {config}",
        "llm_model": "m",
        "summary": summary,
        "rows": rows,
    }


def test_report_builds_html_and_markdown_with_both_judges(tmp_path: Path) -> None:
    results, docs = tmp_path / "results", tmp_path / "docs"
    results.mkdir()
    for judge in ("qwen", "opus"):
        for config in ("B", "E"):
            path = results / f"20261123T000000Z_{config}_{judge}.json"
            path.write_text(json.dumps(_fake_result(config, judge)), encoding="utf-8")

    tables = build_report("qwen", results_dir=results, docs_dir=docs)

    html = (docs / "eval-report-qwen.html").read_text(encoding="utf-8")
    assert "<svg" in html and "Config B" in html and "self-graded" in html
    assert "| B |" in tables and "Winner (chunking): **B**" in tables
    assert "Judge vs judge" in tables  # the opus results exist, so agreement is reported


def test_sweep_svg_draws_three_series() -> None:
    curve = metrics.threshold_sweep(
        [{"answerable": True, "top_similarity": 0.5}, {"answerable": False, "top_similarity": 0.2}]
    )
    assert sweep_svg(curve).count("<polyline") == 3
