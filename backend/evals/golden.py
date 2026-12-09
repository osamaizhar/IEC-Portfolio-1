"""Load and check the golden set (evals/golden_set.jsonl).

Each line is one question:
    id, question, category (direct / reworded / multi_part / contradiction /
    unanswerable / off_topic), language (en / ur / ar), answerable, reference_answer
    ("" when unanswerable), sources [{file, location, evidence?}] and tags.
Non-English questions are reported separately (Bonus B), as the plan says.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GOLDEN_PATH = Path(__file__).parent / "golden_set.jsonl"
CATEGORIES = {"direct", "reworded", "multi_part", "contradiction", "unanswerable", "off_topic"}


@dataclass(frozen=True)
class GoldenItem:
    """One golden-set question with its expected answer and gold sources."""

    id: str
    question: str
    category: str
    language: str
    answerable: bool
    reference_answer: str
    sources: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    @property
    def files(self) -> set[str]:
        """The files this question's answer comes from."""
        return {s["file"] for s in self.sources}


def load_golden(path: Path = GOLDEN_PATH) -> list[GoldenItem]:
    """Parse and validate every line; a malformed golden set fails loudly."""
    items: list[GoldenItem] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        raw = json.loads(line)
        item = GoldenItem(
            id=raw["id"],
            question=raw["question"],
            category=raw["category"],
            language=raw["language"],
            answerable=bool(raw["answerable"]),
            reference_answer=raw["reference_answer"],
            sources=list(raw.get("sources", [])),
            tags=list(raw.get("tags", [])),
        )
        problems = []
        if item.id in seen:
            problems.append("duplicate id")
        if item.category not in CATEGORIES:
            problems.append(f"unknown category {item.category!r}")
        if item.answerable and (not item.sources or not item.reference_answer):
            problems.append("answerable questions need sources and a reference answer")
        if not item.answerable and item.sources:
            problems.append("unanswerable questions have no sources")
        if problems:
            raise ValueError(f"golden set line {number} ({item.id}): {'; '.join(problems)}")
        seen.add(item.id)
        items.append(item)
    return items
