"""Offline end-to-end test of the evaluation runner (evals/run.py).

The real runner code (corpus sync through the upload pipeline, retrieval, the ask flow,
judging, summaries, result files and the report) runs against an in-memory SQLite
database and the fakes from tests/fakes.py, injected through a service factory. So the
one-command eval is known to work before any key or paid call is involved.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.ask import AskServices
from app.ingestion.pipeline import Chunker, IngestionServices
from evals import run
from evals.golden import load_golden
from evals.report import build_report
from tests.fakes import FakeAnswerModel, FakeEmbedder, FakeGuard, FakeVectorStore, FakeVision

FILES = ["it_faq.txt", "remote_work_update.md"]


class FakeFactory:
    """Same shape as run.LiveServices, built from the shared fakes."""

    def __init__(self) -> None:
        self.embedder = FakeEmbedder()
        self.vector_store = FakeVectorStore()
        self.guard = FakeGuard()
        self.models: list[str] = []

    def ingestion(self, chunker: Chunker) -> IngestionServices:
        return IngestionServices(
            embedder=self.embedder,
            vector_store=self.vector_store,
            vision=FakeVision(),
            guard=self.guard,
            chunker=chunker,
        )

    def asking(self, llm_model: str) -> AskServices:
        self.models.append(llm_model)
        return AskServices(
            embedder=self.embedder,
            vector_store=self.vector_store,
            guard=self.guard,
            llm=FakeAnswerModel("The help desk is on extension 4400 [1]."),
        )


class FakeJudge:
    """Stands in for JudgeRunner: fixed scores, records what it was asked."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def score(
        self, question: str, answer: str, contexts: list[str], reference: str
    ) -> dict[str, float | None]:
        self.calls.append(question)
        return {"faithfulness": 1.0, "answer_correctness": 0.9 if reference else None}


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    """A small copy of the corpus, so the test can add and remove files freely."""
    target = tmp_path / "corpus"
    target.mkdir()
    for name in FILES:
        shutil.copy(run.CORPUS_DIR / name, target / name)
    return target


def _items() -> list[Any]:
    wanted = {"q04", "q19", "q29"}  # md answerable, txt answerable, unanswerable
    return [item for item in load_golden() if item.id in wanted]


async def test_run_config_end_to_end_with_fakes(engine: AsyncEngine, corpus: Path) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    factory, judge = FakeFactory(), FakeJudge()

    result = await run.run_config(
        run.CONFIGS["B"],
        _items(),
        factory,
        sessions,
        judge,  # type: ignore[arg-type]
        run.corpus_files(corpus),
        settle_seconds=0,
    )

    assert sorted(result["corpus_sync"]["ingested"]) == FILES
    rows = {r["id"]: r for r in result["rows"]}
    assert set(rows) == {"q04", "q19", "q29"}
    faq = rows["q19"]
    assert faq["retrieved"] and faq["retrieved"][0]["file_name"] == "it_faq.txt"
    assert faq["refused"] is False and faq["citations"][0]["n"] == 1
    assert faq["scores"] == {"faithfulness": 1.0, "answer_correctness": 0.9}
    assert faq["failure_class"] == "ok"
    summary = result["summary"]
    assert summary["questions"] == 3
    assert summary["retrieval"]["hit@8"] == 1.0
    assert len(summary["threshold_sweep"]) == 11
    assert factory.models == [run.CONFIGS["B"].llm_model]
    # Refused questions are never sent to the judge.
    assert set(judge.calls) == {r["question"] for r in result["rows"] if not r["refused"]}


async def test_corpus_sync_is_idempotent_and_follows_the_folder(
    engine: AsyncEngine, corpus: Path
) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    factory = FakeFactory()
    config = run.CONFIGS["A"]
    services = factory.ingestion(config.chunker)

    first = await run.sync_corpus(sessions, services, config.owner_id, run.corpus_files(corpus))
    second = await run.sync_corpus(sessions, services, config.owner_id, run.corpus_files(corpus))
    (corpus / "it_faq.txt").unlink()
    third = await run.sync_corpus(sessions, services, config.owner_id, run.corpus_files(corpus))

    assert sorted(first["ingested"]) == FILES
    assert second["ingested"] == [] and sorted(second["reused"]) == FILES
    assert third["deleted"] == ["it_faq.txt"]
    assert third["reused"] == ["remote_work_update.md"]


def test_configs_have_distinct_owners_and_e_reuses_b() -> None:
    owners = {name: config.owner_id for name, config in run.CONFIGS.items()}
    assert owners["E"] == owners["B"]
    assert len({owners[n] for n in ("A", "B", "C250", "C600")}) == 4
    assert run.CONFIGS["E"].llm_model != run.CONFIGS["B"].llm_model


async def test_saved_results_feed_the_report(
    engine: AsyncEngine, corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    files = run.corpus_files(corpus)
    result = await run.run_config(
        run.CONFIGS["B"], _items(), FakeFactory(), sessions, None, files, settle_seconds=0
    )
    monkeypatch.setattr(run, "RESULTS_DIR", tmp_path / "results")

    path = run.save_result(result, run.run_settings("none", files), "20261123T000000Z")
    tables = build_report("none", results_dir=tmp_path / "results", docs_dir=tmp_path / "docs")

    assert path.name == "20261123T000000Z_B_none.json"
    assert (tmp_path / "docs" / "eval-report-none.html").exists()
    assert "| B |" in tables


async def test_opus_judge_refuses_to_run_with_an_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from evals.judges import ensure_subscription_auth

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    with pytest.raises(SystemExit, match="subscription"):
        ensure_subscription_auth()
