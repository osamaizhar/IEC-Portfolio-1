"""Monitoring (Bonus C): one log row per question, cost estimates, and the metrics view.

What is recorded:
    For every POST /ask and /ask/stream: the outcome (answered, refused, error or
    cancelled), the refusal reason or error code, latency in total and per step (guard,
    retrieval, generation), chunks retrieved, citations, LLM tokens and the estimated
    cost. The question text is not stored: the metrics need numbers, not content.

How:
    The route creates a `QueryTrace`; `ask.prepare` and `ask.events` fill it in as the
    request runs; `record` writes it once at the end with its own database session
    (a streamed answer outlives the request's session). Writing the log never breaks
    the answer: a failure is logged and swallowed.

Metrics:
    `metrics` reads the caller's rows for the last N days and computes counts, the
    refusal rate, p50/p95 latency, tokens and cost in Python, so the same code works
    on Postgres and on SQLite in tests.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import anyio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import tracing
from app.clients.base import TokenUsage
from app.config import EMBED_PRICE_PER_MILLION, LLM_PRICES_PER_MILLION
from app.db.models import QueryLog
from app.schemas import CostOut, LatencyOut, MetricsOut, TokensOut

logger = logging.getLogger(__name__)


def llm_cost_usd(usage: TokenUsage) -> float:
    """Estimated LLM cost from the token counts and the model's list price."""
    prices = LLM_PRICES_PER_MILLION.get(usage.model)
    if prices is None:
        if usage.input_tokens or usage.output_tokens:
            logger.warning("no_price_for_model", extra={"model": usage.model})
        return 0.0
    input_price, output_price = prices
    return (usage.input_tokens * input_price + usage.output_tokens * output_price) / 1_000_000


def embed_cost_usd(tokens: int) -> float:
    """Estimated cost of embedding the question."""
    return tokens * EMBED_PRICE_PER_MILLION / 1_000_000


@dataclass
class QueryTrace:
    """Everything measured about one question, filled in as the request runs."""

    owner_id: uuid.UUID
    endpoint: str
    request_id: str | None
    started: float = field(default_factory=time.perf_counter)
    outcome: str = "error"  # overwritten on success; stays "error" if we never finish
    refusal_reason: str | None = None
    error_code: str | None = None
    guard_ms: int | None = None
    retrieval_ms: int | None = None
    generation_ms: int | None = None
    chunks_retrieved: int = 0
    citations: int = 0
    embed_tokens: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    # The Langfuse "ask" trace (a no-op when tracing is off); `record` closes it.
    span: tracing.Span = tracing.NOOP

    @classmethod
    def begin(cls, owner_id: uuid.UUID, endpoint: str, request_id: str | None) -> QueryTrace:
        """A new trace for one question, with its Langfuse trace opened."""
        span = tracing.start_trace(
            "ask",
            request_id=request_id,
            user_id=str(owner_id),
            tags=[endpoint],
            metadata={"endpoint": endpoint},
        )
        return cls(owner_id, endpoint, request_id, span=span)

    def latency_ms(self) -> int:
        return round((time.perf_counter() - self.started) * 1000)

    def cost_usd(self) -> float:
        return llm_cost_usd(self.usage) + embed_cost_usd(self.embed_tokens)

    def refused(self, reason: str) -> None:
        self.outcome, self.refusal_reason = "refused", reason

    def failed(self, code: str) -> None:
        self.outcome, self.error_code = "error", code


async def _write(factory: async_sessionmaker[AsyncSession], row: QueryLog) -> None:
    try:
        async with factory() as session:
            session.add(row)
            await session.commit()
    except Exception:  # monitoring must never break answering
        logger.exception("query_log_failed")


def _close_span(trace: QueryTrace) -> None:
    """Put the final numbers on the Langfuse trace and close it (metadata only)."""
    trace.span.update(
        metadata={
            "outcome": trace.outcome,
            "refusal_reason": trace.refusal_reason,
            "error_code": trace.error_code,
            "latency_ms": trace.latency_ms(),
            "guard_ms": trace.guard_ms,
            "retrieval_ms": trace.retrieval_ms,
            "generation_ms": trace.generation_ms,
            "chunks_retrieved": trace.chunks_retrieved,
            "citations": trace.citations,
            "input_tokens": trace.usage.input_tokens,
            "output_tokens": trace.usage.output_tokens,
            "cost_usd": round(trace.cost_usd(), 8),
        },
        error=trace.error_code if trace.outcome == "error" else None,
    )
    trace.span.end()


async def record(factory: async_sessionmaker[AsyncSession], trace: QueryTrace) -> None:
    """Write the trace as one query_logs row (even if the caller is being cancelled).

    Also closes the Langfuse trace, so both see exactly the same numbers.
    """
    _close_span(trace)
    row = QueryLog(
        request_id=trace.request_id,
        owner_id=trace.owner_id,
        endpoint=trace.endpoint,
        outcome=trace.outcome,
        refusal_reason=trace.refusal_reason,
        error_code=trace.error_code,
        latency_ms=trace.latency_ms(),
        guard_ms=trace.guard_ms,
        retrieval_ms=trace.retrieval_ms,
        generation_ms=trace.generation_ms,
        chunks_retrieved=trace.chunks_retrieved,
        citations=trace.citations,
        input_tokens=trace.usage.input_tokens,
        output_tokens=trace.usage.output_tokens,
        cost_usd=round(trace.cost_usd(), 8),
    )
    # Shielded: after a client disconnect sse-starlette cancels this task through an
    # anyio cancel scope, which would cancel every await here too and lose the row.
    with anyio.CancelScope(shield=True):
        await _write(factory, row)


def percentile(values: list[float], q: float) -> float | None:
    """The q-th percentile (0-100) with linear interpolation; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * q / 100
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


async def metrics(session: AsyncSession, owner_id: uuid.UUID, days: int) -> MetricsOut:
    """The caller's question statistics over the last `days` days."""
    since = datetime.now(UTC) - timedelta(days=days)
    rows = list(
        await session.scalars(
            select(QueryLog).where(QueryLog.owner_id == owner_id, QueryLog.created_at >= since)
        )
    )
    questions = len(rows)
    answered = sum(r.outcome == "answered" for r in rows)
    refused = [r for r in rows if r.outcome == "refused"]
    errors = sum(r.outcome == "error" for r in rows)
    by_reason: dict[str, int] = {}
    for r in refused:
        by_reason[r.refusal_reason or "unknown"] = (
            by_reason.get(r.refusal_reason or "unknown", 0) + 1
        )
    # Latency of completed questions only: errors and cancellations end early and would
    # make the service look faster than it is.
    latencies = [float(r.latency_ms) for r in rows if r.outcome in ("answered", "refused")]
    total_cost = sum(r.cost_usd for r in rows)
    p50, p95 = percentile(latencies, 50), percentile(latencies, 95)
    return MetricsOut(
        days=days,
        questions=questions,
        answered=answered,
        refused=len(refused),
        errors=errors,
        refusal_rate=round(len(refused) / questions, 4) if questions else 0.0,
        refusals_by_reason=by_reason,
        latency_ms=LatencyOut(
            p50=round(p50, 1) if p50 is not None else None,
            p95=round(p95, 1) if p95 is not None else None,
        ),
        tokens=TokensOut(
            input=sum(r.input_tokens for r in rows), output=sum(r.output_tokens for r in rows)
        ),
        cost_usd=CostOut(
            total=round(total_cost, 6),
            per_question=round(total_cost / questions, 6) if questions else 0.0,
        ),
    )
