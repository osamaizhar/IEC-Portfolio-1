"""Run the evaluation: `python -m evals.run --all --judge qwen` (from backend/).

What one run does, per configuration:
    1. Sync the corpus into the config's own owner (its own Pinecone namespace and
       Postgres rows): new files are ingested through the real upload pipeline,
       changed or removed files are deleted, unchanged files are reused (409 = already
       there). So a rerun is cheap and the index always equals evals/corpus/.
    2. For every golden question: retrieval only (top 8, for hit@k / recall@k / MRR),
       then the full answer through ask.prepare → events → collect, the exact code
       path behind POST /ask and the browser's stream.
    3. Judge answered questions with RAGAS (faithfulness, answer correctness) using
       --judge qwen or opus (cached on disk), or skip judging with --judge none.
    4. Save evals/results/<timestamp>_<config>_<judge>.json, then rebuild the HTML
       report docs/eval-report-<judge>.html and print the Markdown tables for EVAL.md.

Configurations (see evals/chunkers.py): A fixed 1000 characters, B production
(structure-aware 400 tokens), C250 and C600 (B at other sizes), E (B's chunks with
qwen3.8-27b as the answer model; only the Opus judge counts for E, because Qwen
would be grading its own answers).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import ask
from app.config import (
    CONTEXT_CHUNKS,
    EMBED_MODEL,
    GUARD_MODEL,
    LLM_MODEL,
    MIN_SIMILARITY,
    RETRIEVAL_TOP_K,
    VISION_MODEL,
)
from app.errors import AppError, DuplicateDocumentError
from app.ingestion import pipeline
from app.ingestion.chunking import chunk_document
from app.ingestion.pipeline import Chunker, IngestionServices
from app.retrieval import retrieve
from evals import metrics
from evals.chunkers import fixed_char_chunker, sized_chunker
from evals.golden import GoldenItem, load_golden
from evals.judges import JudgeRunner, make_judge

EVALS_DIR = Path(__file__).parent
CORPUS_DIR = EVALS_DIR / "corpus"
RESULTS_DIR = EVALS_DIR / "results"
# Questions answered at the same time per config: fast, and under Groq rate limits.
EVAL_CONCURRENCY = 4
# Pinecone serverless makes new vectors searchable within seconds, not instantly;
# after ingesting anything we wait this long before the first question.
INDEX_SETTLE_SECONDS = 10
# Fixed namespace for the per-config owner ids, so reruns reuse the same data.
_EVAL_NAMESPACE = uuid.UUID("6f1d3c9e-8a52-4b7e-9d3a-2c4e5f607182")
_CORPUS_SUFFIXES = {".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".html", ".htm", ".txt", ".md"}


@dataclass(frozen=True)
class EvalConfig:
    """One configuration to compare."""

    name: str
    description: str
    chunker: Chunker
    ingest_key: str  # configs with the same key share one ingested copy (E reuses B)
    llm_model: str

    @property
    def owner_id(self) -> uuid.UUID:
        """The config's own owner: its own Pinecone namespace and Postgres rows."""
        return uuid.uuid5(_EVAL_NAMESPACE, f"rag-eval:{self.ingest_key}")


CONFIGS: dict[str, EvalConfig] = {
    "A": EvalConfig("A", "Fixed 1000 characters, no overlap", fixed_char_chunker, "A", LLM_MODEL),
    "B": EvalConfig(
        "B", "Structure-aware, 400 tokens (production)", chunk_document, "B", LLM_MODEL
    ),
    "C250": EvalConfig(
        "C250", "Structure-aware, 250 tokens", sized_chunker(250), "C250", LLM_MODEL
    ),
    "C600": EvalConfig(
        "C600", "Structure-aware, 600 tokens", sized_chunker(600), "C600", LLM_MODEL
    ),
    "E": EvalConfig(
        "E", "Config B with qwen3.8-27b as the answer model", chunk_document, "B", VISION_MODEL
    ),
}


class ServiceFactory(Protocol):
    """Builds the services a config needs (live clients, or fakes in tests)."""

    def ingestion(self, chunker: Chunker) -> IngestionServices: ...

    def asking(self, llm_model: str) -> ask.AskServices: ...


# ── corpus sync ─────────────────────────────────────────────────────────────────
def corpus_files(corpus_dir: Path = CORPUS_DIR, only: Sequence[str] | None = None) -> list[Path]:
    """The corpus documents (README.md excluded), optionally limited to some names."""
    files = sorted(
        p
        for p in corpus_dir.iterdir()
        if p.is_file() and p.suffix.lower() in _CORPUS_SUFFIXES and p.name != "README.md"
    )
    return [p for p in files if only is None or p.name in only]


async def sync_corpus(
    session_factory: async_sessionmaker[AsyncSession],
    services: IngestionServices,
    owner_id: uuid.UUID,
    files: Sequence[Path],
) -> dict[str, Any]:
    """Make the owner's documents equal the corpus files; returns what changed."""
    wanted = {p.name: p.read_bytes() for p in files}
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in wanted.items()}
    report: dict[str, Any] = {"ingested": [], "reused": [], "deleted": [], "warnings": {}}
    async with session_factory() as session:
        for document in await pipeline.list_documents(session, owner_id):
            if digests.get(document.file_name) != document.sha256:
                await pipeline.delete_document(session, services, owner_id, document.id)
                report["deleted"].append(document.file_name)
    for name, data in wanted.items():
        async with session_factory() as session:
            try:
                outcome = await pipeline.ingest_document(session, services, owner_id, name, data)
            except DuplicateDocumentError:
                report["reused"].append(name)
                continue
        report["ingested"].append(name)
        if outcome.warnings or outcome.skipped_units:
            report["warnings"][name] = outcome.skipped_units + outcome.warnings
    return report


# ── one question ────────────────────────────────────────────────────────────────
def _chunk_dict(chunk: Any) -> dict[str, Any]:
    return {
        "chunk_id": chunk.chunk_id,
        "file_name": chunk.file_name,
        "file_type": chunk.file_type,
        "location_label": chunk.location_label,
        "section": chunk.section,
        "page_start": chunk.page_start,
        "page_end": chunk.page_end,
        "modality": chunk.modality,
        "similarity": round(float(chunk.similarity), 4),
        "text": chunk.text,
    }


async def answer_question(
    session_factory: async_sessionmaker[AsyncSession],
    ask_services: ask.AskServices,
    owner_id: uuid.UUID,
    item: GoldenItem,
) -> dict[str, Any]:
    """Retrieval metrics input plus the full answer, for one golden question."""
    row: dict[str, Any] = {
        "id": item.id,
        "question": item.question,
        "category": item.category,
        "language": item.language,
        "answerable": item.answerable,
        "reference_answer": item.reference_answer,
        "sources": item.sources,
        "tags": item.tags,
        "context_size": CONTEXT_CHUNKS,
        "error": None,
    }
    try:
        async with session_factory() as session:
            ranked = await retrieve(
                session,
                ask_services.embedder,
                ask_services.vector_store,
                owner_id,
                item.question,
                limit=RETRIEVAL_TOP_K,
            )
        row["retrieved"] = [_chunk_dict(c) for c in ranked]
        row["top_similarity"] = ranked[0].similarity if ranked else 0.0
        started = time.perf_counter()
        async with session_factory() as session:
            prepared = await ask.prepare(session, ask_services, owner_id, item.question)
            response = await ask.collect(ask.events(ask_services, prepared, None, started))
    except AppError as exc:  # e.g. a 503 after retries: recorded, the run continues
        row.update(
            retrieved=row.get("retrieved", []),
            top_similarity=row.get("top_similarity", 0.0),
            answer="",
            refused=True,
            refusal_reason=None,
            citations=[],
            context=[],
            latency_ms=None,
            error=f"{exc.code}: {exc.message}",
        )
        return row
    by_id = {c.chunk_id: c for c in response.retrieved.chunks}
    data = response.model_dump(mode="json")
    row.update(
        answer=response.answer,
        refused=not response.answerable,
        refusal_reason=data["refusal_reason"],
        citations=[
            {**c, "text": by_id[c["chunk_id"]].text if c["chunk_id"] in by_id else ""}
            for c in data["citations"]
        ],
        context=[c.text for c in response.retrieved.chunks],
        latency_ms=response.latency_ms,
        input_tokens=data.get("input_tokens"),
        output_tokens=data.get("output_tokens"),
        cost_usd=data.get("cost_usd"),
    )
    return row


# ── summaries ───────────────────────────────────────────────────────────────────
def _file_type(row: dict[str, Any]) -> str:
    return Path(row["sources"][0]["file"]).suffix.lstrip(".") if row["sources"] else "none"


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Every aggregate the report shows, for one config's rows."""
    english = [r for r in rows if r["language"] == "en"]
    other = [r for r in rows if r["language"] != "en"]
    answered = [r for r in english if r["answerable"] and not r["refused"]]
    latencies = [float(r["latency_ms"]) for r in rows if r.get("latency_ms") is not None]
    costs = [float(r["cost_usd"]) for r in rows if r.get("cost_usd") is not None]
    by_type: dict[str, list[dict[str, Any]]] = {}
    for row in english:
        if row["answerable"]:
            by_type.setdefault(_file_type(row), []).append(row)
    failures: dict[str, int] = {}
    for row in rows:
        failures[row["failure_class"]] = failures.get(row["failure_class"], 0) + 1
    return {
        "questions": len(rows),
        "retrieval": metrics.retrieval_summary(english),
        "retrieval_by_file_type": {
            t: metrics.retrieval_summary(group) for t, group in sorted(by_type.items())
        },
        "refusal": metrics.refusal_summary(english),
        "citation_validity": metrics.citation_validity(english),
        "faithfulness": metrics.mean((r.get("scores") or {}).get("faithfulness") for r in answered),
        "answer_correctness": metrics.mean(
            (r.get("scores") or {}).get("answer_correctness") for r in answered
        ),
        "multilingual": {
            "retrieval": metrics.retrieval_summary(other),
            "refusal": metrics.refusal_summary(other),
            "answer_correctness": metrics.mean(
                (r.get("scores") or {}).get("answer_correctness") for r in other if not r["refused"]
            ),
        },
        "latency_ms": {
            "p50": metrics.percentile(latencies, 50),
            "p95": metrics.percentile(latencies, 95),
        },
        "tokens": {
            "input": sum(int(r.get("input_tokens") or 0) for r in rows),
            "output": sum(int(r.get("output_tokens") or 0) for r in rows),
        },
        "cost_per_question_usd": metrics.mean(costs) if costs else None,
        "threshold_sweep": metrics.threshold_sweep(english),
        "failure_classes": failures,
        "errors": sum(1 for r in rows if r["error"]),
    }


# ── one config ──────────────────────────────────────────────────────────────────
async def run_config(
    config: EvalConfig,
    items: Sequence[GoldenItem],
    factory: ServiceFactory,
    session_factory: async_sessionmaker[AsyncSession],
    judge: JudgeRunner | None,
    files: Sequence[Path],
    settle_seconds: float = INDEX_SETTLE_SECONDS,
) -> dict[str, Any]:
    """Ingest (sync), answer, judge and summarise one configuration."""
    ingestion = factory.ingestion(config.chunker)
    sync = await sync_corpus(session_factory, ingestion, config.owner_id, files)
    if sync["ingested"] and settle_seconds:
        await asyncio.sleep(settle_seconds)

    asking = factory.asking(config.llm_model)
    semaphore = asyncio.Semaphore(EVAL_CONCURRENCY)

    async def one(item: GoldenItem) -> dict[str, Any]:
        async with semaphore:
            return await answer_question(session_factory, asking, config.owner_id, item)

    rows = list(await asyncio.gather(*(one(item) for item in items)))

    if judge is not None:

        async def judge_row(row: dict[str, Any]) -> None:
            if row["refused"] or not row["context"]:
                row["scores"] = None
                return
            row["scores"] = await judge.score(
                row["question"], row["answer"], row["context"], row["reference_answer"]
            )

        await asyncio.gather(*(judge_row(r) for r in rows))
    for row in rows:
        row.setdefault("scores", None)
        row["failure_class"] = "error" if row["error"] else metrics.failure_class(row)
    return {
        "config": config.name,
        "description": config.description,
        "llm_model": config.llm_model,
        "owner_id": str(config.owner_id),
        "corpus_sync": sync,
        "summary": summarise(rows),
        "rows": rows,
    }


def _git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            cwd=EVALS_DIR,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def run_settings(judge_name: str, files: Sequence[Path]) -> dict[str, Any]:
    """Everything needed to reproduce a run, recorded in every result file."""
    from evals.judges import OPUS_JUDGE_MODEL, QWEN_JUDGE_MODEL

    return {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_commit": _git_commit(),
        "judge": judge_name,
        "judge_model": {"qwen": QWEN_JUDGE_MODEL, "opus": OPUS_JUDGE_MODEL}.get(judge_name),
        "embedding_model": EMBED_MODEL,
        "answer_model_default": LLM_MODEL,
        "vision_model": VISION_MODEL,
        "guard_model": GUARD_MODEL,
        "retrieval_top_k": RETRIEVAL_TOP_K,
        "context_chunks": CONTEXT_CHUNKS,
        "min_similarity": MIN_SIMILARITY,
        "corpus_files": [p.name for p in files],
    }


def save_result(result: dict[str, Any], settings: dict[str, Any], stamp: str) -> Path:
    """Write one config's result JSON; returns its path."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"{stamp}_{result['config']}_{settings['judge']}.json"
    path.write_text(
        json.dumps({"settings": settings, **result}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


# ── live wiring ─────────────────────────────────────────────────────────────────
class LiveServices:
    """Real Cohere, Pinecone and Groq clients, built once and shared by all configs."""

    def __init__(self) -> None:
        from app.clients.cohere_embedder import CohereEmbedder
        from app.clients.groq_models import (
            GroqInjectionGuard,
            GroqVisionDescriber,
            make_groq_client,
        )
        from app.clients.pinecone_store import PineconeVectorStore
        from app.config import get_settings

        settings = get_settings()
        self._settings = settings
        self._groq = make_groq_client(settings.groq_api_key.get_secret_value())
        self.embedder = CohereEmbedder(settings.cohere_api_key.get_secret_value())
        self.vector_store = PineconeVectorStore(settings.pinecone_api_key.get_secret_value())
        self.vision = GroqVisionDescriber(self._groq)
        self.guard = GroqInjectionGuard(self._groq)

    def ingestion(self, chunker: Chunker) -> IngestionServices:
        return IngestionServices(
            embedder=self.embedder,
            vector_store=self.vector_store,
            vision=self.vision,
            guard=self.guard,
            chunker=chunker,
        )

    def asking(self, llm_model: str) -> ask.AskServices:
        from app.clients.groq_models import GroqAnswerModel

        return ask.AskServices(
            embedder=self.embedder,
            vector_store=self.vector_store,
            guard=self.guard,
            llm=GroqAnswerModel(self._groq, model=llm_model),
            watched_secrets=tuple(self._settings.secret_values()),
        )


def _check_live_settings() -> None:
    """Fail early with a clear message instead of a stack trace deep in a client.

    Only variable names are reported: pydantic's own error would echo the .env values.
    """
    from pydantic import ValidationError

    from app.config import get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        names = sorted({str(err["loc"][0]).upper() for err in exc.errors()})
        raise SystemExit(
            f"Fill these in .env before running the evaluation: {', '.join(names)}"
        ) from None
    missing = [
        name
        for name, value in (
            ("DATABASE_URL", settings.database_url),
            ("PINECONE_API_KEY", settings.pinecone_api_key),
            ("COHERE_API_KEY", settings.cohere_api_key),
            ("GROQ_API_KEY", settings.groq_api_key),
        )
        if not value.get_secret_value()
    ]
    if missing:
        raise SystemExit(f"Fill these in .env before running the evaluation: {', '.join(missing)}")


async def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__.split("\n")[0])
    parser.add_argument("--config", nargs="+", choices=list(CONFIGS), default=["B"])
    parser.add_argument("--all", action="store_true", help="run every configuration")
    parser.add_argument("--judge", choices=["qwen", "opus", "none"], default="none")
    parser.add_argument("--limit", type=int, default=None, help="only the first N questions")
    parser.add_argument(
        "--report-only", action="store_true", help="rebuild the report from saved results"
    )
    args = parser.parse_args(argv)

    from evals.report import build_report

    if args.report_only:
        print(build_report(args.judge))
        return

    _check_live_settings()
    items = load_golden()[: args.limit] if args.limit else load_golden()
    files = corpus_files()
    names = list(CONFIGS) if args.all else args.config
    judge = None if args.judge == "none" else JudgeRunner(make_judge(args.judge))

    from app.config import get_settings
    from app.db.session import create_engine, create_session_factory

    engine = create_engine(get_settings().database_url.get_secret_value())
    session_factory = create_session_factory(engine)
    factory = LiveServices()
    await factory.vector_store.ensure_index()
    settings = run_settings(args.judge, files)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    try:
        for name in names:
            started = time.perf_counter()
            print(f"[{name}] {CONFIGS[name].description}: ingesting and answering...")
            result = await run_config(CONFIGS[name], items, factory, session_factory, judge, files)
            path = save_result(result, settings, stamp)
            summary = result["summary"]
            print(
                f"[{name}] done in {time.perf_counter() - started:.0f}s: "
                f"hit@5={summary['retrieval'].get('hit@5')}, "
                f"refusal_accuracy={summary['refusal']['refusal_accuracy']}, "
                f"errors={summary['errors']} -> {path.name}"
            )
    finally:
        await engine.dispose()
    print(build_report(args.judge))


if __name__ == "__main__":
    asyncio.run(main())
