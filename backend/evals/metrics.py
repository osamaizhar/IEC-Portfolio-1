"""Evaluation metrics, written here (no library) so every number is easy to audit.

Matching rule (when does a retrieved chunk count as "correct" for a question?):
    The chunk must come from the right file AND its location must overlap the gold
    source's location:
      - "Page 4", "Pages 3 to 5", "Slide 2", "Slides 2 to 3": page/slide ranges overlap
        (the chunk's page_start..page_end).
      - "Sheet Sales, rows 2 to 16" / "Rows 5 to 9": same sheet and row ranges overlap
        (parsed from the chunk's location label).
      - Anything else is a section path or a label ("Policy > Passwords", "Figure 1"):
        the chunk's section equals it or lies under it, or its label equals it. A
        fixed-size chunk (config A) that spans several sections lists them all,
        separated by " | ", and matches any of them.
      - No location: an `evidence` phrase found in the chunk text, or else the file alone
        (used for plain-text files, whose "Part i of n" labels depend on chunk size).

Metrics:
    hit@k     did any correct chunk appear in the top k (answerable questions only)
    recall@k  share of a question's gold sources found in the top k
    MRR       1 / rank of the first correct chunk (1st = 1.0, 2nd = 0.5, none = 0)
    refusal accuracy, citation validity, Cohen's kappa, percentiles and the
    similarity-threshold sweep are defined in their functions below.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

K_VALUES = (3, 5, 8)
# The threshold sweep from the plan: 0.10 to 0.60 in steps of 0.05.
SWEEP_THRESHOLDS = tuple(round(0.10 + 0.05 * i, 2) for i in range(11))

_PAGES = re.compile(r"^(?:Pages?|Slides?)\s+(\d+)(?:\s+to\s+(\d+))?", re.IGNORECASE)
_SHEET_ROWS = re.compile(r"^Sheet\s+(.+?),\s+rows?\s+(\d+)(?:\s+to\s+(\d+))?", re.IGNORECASE)
_ROWS = re.compile(r"^Rows?\s+(\d+)(?:\s+to\s+(\d+))?", re.IGNORECASE)
SECTION_JOINER = " | "


@dataclass(frozen=True)
class ParsedLocation:
    """A location label parsed into a comparable form."""

    kind: str  # "pages", "rows", "section" or "any"
    start: int = 0
    end: int = 0
    sheet: str = ""
    text: str = ""


def parse_location(label: str) -> ParsedLocation:
    """Parse an app location label ("Page 4", "Sheet Sales, rows 2 to 16", ...)."""
    label = (label or "").strip()
    if not label:
        return ParsedLocation("any")
    if match := _SHEET_ROWS.match(label):
        start = int(match.group(2))
        return ParsedLocation("rows", start, int(match.group(3) or start), match.group(1))
    if match := _ROWS.match(label):
        start = int(match.group(1))
        return ParsedLocation("rows", start, int(match.group(2) or start))
    if match := _PAGES.match(label):
        start = int(match.group(1))
        return ParsedLocation("pages", start, int(match.group(2) or start))
    return ParsedLocation("section", text=label)


def _overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start <= b_end and b_start <= a_end


def _normalise(text: str) -> str:
    return " ".join(text.split()).casefold()


def chunk_matches(chunk: dict[str, Any], source: dict[str, Any]) -> bool:
    """True when a retrieved chunk satisfies one gold source (see module docstring).

    `chunk` needs: file_name, location_label, section, page_start, page_end, text.
    `source` has: file, location (may be ""), and optionally evidence.
    """
    if chunk.get("file_name") != source["file"]:
        return False
    expected = parse_location(source.get("location", ""))
    if expected.kind == "any":
        evidence = source.get("evidence")
        return not evidence or _normalise(evidence) in _normalise(chunk.get("text", ""))
    if expected.kind == "pages":
        start, end = chunk.get("page_start"), chunk.get("page_end")
        if start is None:
            return False
        return _overlap(expected.start, expected.end, int(start), int(end or start))
    if expected.kind == "rows":
        found = parse_location(chunk.get("location_label", ""))
        return (
            found.kind == "rows"
            and found.sheet.casefold() == expected.sheet.casefold()
            and _overlap(expected.start, expected.end, found.start, found.end)
        )
    label = expected.text
    if chunk.get("location_label", "") == label:
        return True
    sections = [s for s in str(chunk.get("section", "")).split(SECTION_JOINER) if s]
    return any(s == label or s.startswith(label + " > ") for s in sections)


def is_correct(chunk: dict[str, Any], sources: Sequence[dict[str, Any]]) -> bool:
    """True when the chunk satisfies any of the question's gold sources."""
    return any(chunk_matches(chunk, source) for source in sources)


def hit_at_k(
    retrieved: Sequence[dict[str, Any]], sources: Sequence[dict[str, Any]], k: int
) -> float:
    """1.0 if any of the top k chunks is correct, else 0.0."""
    return 1.0 if any(is_correct(c, sources) for c in retrieved[:k]) else 0.0


def recall_at_k(
    retrieved: Sequence[dict[str, Any]], sources: Sequence[dict[str, Any]], k: int
) -> float:
    """Share of gold sources matched by at least one of the top k chunks."""
    if not sources:
        return 0.0
    top = retrieved[:k]
    found = sum(1 for s in sources if any(chunk_matches(c, s) for c in top))
    return found / len(sources)


def reciprocal_rank(
    retrieved: Sequence[dict[str, Any]], sources: Sequence[dict[str, Any]]
) -> float:
    """1 / rank of the first correct chunk; 0.0 when none is correct."""
    for rank, chunk in enumerate(retrieved, start=1):
        if is_correct(chunk, sources):
            return 1.0 / rank
    return 0.0


def first_correct_rank(
    retrieved: Sequence[dict[str, Any]], sources: Sequence[dict[str, Any]]
) -> int | None:
    """1-based rank of the first correct chunk, or None."""
    for rank, chunk in enumerate(retrieved, start=1):
        if is_correct(chunk, sources):
            return rank
    return None


def mean(values: Iterable[float | None]) -> float | None:
    """Mean of the non-missing, non-NaN values; None when there are none."""
    kept = [v for v in values if v is not None and not math.isnan(v)]
    return sum(kept) / len(kept) if kept else None


def retrieval_summary(rows: Sequence[dict[str, Any]]) -> dict[str, float | None]:
    """hit@k, recall@k and MRR over the answerable questions in `rows`.

    Each row needs `answerable`, `sources` and `retrieved` (ranked chunk dicts).
    """
    answerable = [r for r in rows if r["answerable"]]
    summary: dict[str, float | None] = {"n": float(len(answerable))}
    for k in K_VALUES:
        summary[f"hit@{k}"] = mean(hit_at_k(r["retrieved"], r["sources"], k) for r in answerable)
        summary[f"recall@{k}"] = mean(
            recall_at_k(r["retrieved"], r["sources"], k) for r in answerable
        )
    summary["mrr"] = mean(reciprocal_rank(r["retrieved"], r["sources"]) for r in answerable)
    return summary


def refusal_summary(rows: Sequence[dict[str, Any]]) -> dict[str, float | None]:
    """How well the service refuses exactly when it should.

    correct_refusal_rate: unanswerable questions that were refused.
    false_refusal_rate:   answerable questions that were refused (lower is better).
    refusal_accuracy:     share of all questions whose answered/refused outcome is right.
    """
    unanswerable = [r for r in rows if not r["answerable"]]
    answerable = [r for r in rows if r["answerable"]]
    correct = [r["refused"] == (not r["answerable"]) for r in rows]
    return {
        "correct_refusal_rate": mean(1.0 if r["refused"] else 0.0 for r in unanswerable),
        "false_refusal_rate": mean(1.0 if r["refused"] else 0.0 for r in answerable),
        "refusal_accuracy": mean(1.0 if ok else 0.0 for ok in correct),
    }


def citation_validity(rows: Sequence[dict[str, Any]]) -> float | None:
    """Share of all citations (answered, answerable questions) that point at a correct chunk.

    Every citation already points at a retrieved chunk (the server removes the rest),
    so this measures relevance: did the model cite the chunk that holds the answer?
    """
    total = valid = 0
    for row in rows:
        if not row["answerable"] or row["refused"]:
            continue
        for citation in row.get("citations", []):
            total += 1
            valid += is_correct(citation, row["sources"])
    return valid / total if total else None


def cohen_kappa(a: Sequence[int], b: Sequence[int]) -> float | None:
    """Cohen's kappa for two binary raters: agreement corrected for chance.

    1.0 = perfect agreement, 0 = no better than chance. None when undefined (no
    items, or both raters always give the same single label).
    """
    if len(a) != len(b) or not a:
        return None
    n = len(a)
    observed = sum(1 for x, y in zip(a, b, strict=True) if x == y) / n
    p_a, p_b = sum(a) / n, sum(b) / n
    expected = p_a * p_b + (1 - p_a) * (1 - p_b)
    if expected == 1:
        return None
    return (observed - expected) / (1 - expected)


def percent_agreement(a: Sequence[int], b: Sequence[int]) -> float | None:
    """Share of items where two raters agree."""
    if len(a) != len(b) or not a:
        return None
    return sum(1 for x, y in zip(a, b, strict=True) if x == y) / len(a)


def percentile(values: Sequence[float], q: float) -> float | None:
    """The q-th percentile (0-100) with linear interpolation, like numpy's default."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * q / 100
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def threshold_sweep(
    rows: Sequence[dict[str, Any]], thresholds: Sequence[float] = SWEEP_THRESHOLDS
) -> list[dict[str, float | None]]:
    """What the relevance gate alone would do at each similarity threshold.

    For each threshold t, a question is gated (refused before the LLM) when its best
    retrieved similarity is below t. Reported per t:
        correct_refusal_rate  unanswerable questions gated
        answer_rate           answerable questions let through
        balanced_accuracy     the mean of the two (the value to maximise)
    Unanswerable questions that pass the gate can still be refused by the LLM, so
    this curve is a lower bound on the service's refusal accuracy.
    """
    curve = []
    for t in thresholds:
        unanswerable = [r for r in rows if not r["answerable"]]
        answerable = [r for r in rows if r["answerable"]]
        gated_unanswerable = mean(1.0 if r["top_similarity"] < t else 0.0 for r in unanswerable)
        passed_answerable = mean(1.0 if r["top_similarity"] >= t else 0.0 for r in answerable)
        balanced = mean([gated_unanswerable, passed_answerable])
        curve.append(
            {
                "threshold": t,
                "correct_refusal_rate": gated_unanswerable,
                "answer_rate": passed_answerable,
                "balanced_accuracy": balanced,
            }
        )
    return curve


def failure_class(row: dict[str, Any], correctness_cutoff: float = 0.5) -> str:
    """Why an answer went wrong, so the report shows where to improve.

    Answerable questions:
        retrieval miss   no correct chunk in the top 8
        ranking miss     a correct chunk in the top 8 but not in the 5 sent to the LLM
        generation error the right chunk was sent, but the answer was refused or
                         judged incorrect (correctness below the cutoff)
        ok
    Unanswerable questions: "ok" when refused, "false answer" otherwise.
    """
    if not row["answerable"]:
        return "ok" if row["refused"] else "false answer"
    rank = first_correct_rank(row["retrieved"], row["sources"])
    if rank is None:
        return "retrieval miss"
    if rank > row.get("context_size", 5):
        return "ranking miss"
    correctness = (row.get("scores") or {}).get("answer_correctness")
    if row["refused"] or (correctness is not None and correctness < correctness_cutoff):
        return "generation error"
    return "ok"
