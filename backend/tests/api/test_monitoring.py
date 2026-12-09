"""API tests for monitoring (Bonus C): one query-log row per question, and /metrics.

What must hold:
    - Every /ask and /ask/stream request writes exactly one row (answer, refusal or
      error), with token counts and a cost; the question text is never stored.
    - The answer itself carries its token counts and cost (JSON body / `done` event).
    - /metrics computes counts, refusal rate, p50/p95 latency, tokens and cost for the
      caller only, over the requested number of days.
"""

from __future__ import annotations

import io
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.ask import AskServices
from app.config import API_PREFIX, LLM_MODEL, LLM_PRICES_PER_MILLION
from app.db.models import QueryLog
from app.monitoring import QueryTrace, percentile, record
from tests.conftest import MakeClient
from tests.fakes import FakeAnswerModel, FakeEmbedder

ASK = f"{API_PREFIX}/ask"
STREAM = f"{API_PREFIX}/ask/stream"
METRICS = f"{API_PREFIX}/metrics"
POLICY_MD = b"""# Leave policy

## Sick leave

Employees receive ten days of paid sick leave per calendar year after completing a
six-month probation period. Unused sick leave does not carry over to the next year.
"""
QUESTION = "How many days of paid sick leave do employees receive per year?"


async def _upload(http: AsyncClient) -> None:
    response = await http.post(
        f"{API_PREFIX}/documents",
        files={"file": ("policy.md", io.BytesIO(POLICY_MD), "text/markdown")},
    )
    assert response.status_code == 201, response.text


async def _logs(engine: AsyncEngine) -> list[QueryLog]:
    async with async_sessionmaker(engine)() as session:
        return list(await session.scalars(select(QueryLog).order_by(QueryLog.created_at)))


def _llm(ask_services: AskServices) -> FakeAnswerModel:
    assert isinstance(ask_services.llm, FakeAnswerModel)
    return ask_services.llm


def _sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in re.split(r"\r?\n\r?\n", text):
        name, data = None, []
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data.append(line[len("data:") :].lstrip())
        if name:
            events.append((name, json.loads("\n".join(data))))
    return events


def _expected_llm_cost(input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = LLM_PRICES_PER_MILLION[LLM_MODEL]
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


# ── query logs ───────────────────────────────────────────────────────────────────
async def test_answer_is_logged_with_tokens_and_cost(
    client: AsyncClient, ask_services: AskServices, engine: AsyncEngine
) -> None:
    await _upload(client)

    response = await client.post(ASK, json={"question": QUESTION})

    body = response.json()
    assert body["answerable"] is True
    assert body["input_tokens"] == 1000 and body["output_tokens"] > 0
    assert body["cost_usd"] >= round(
        _expected_llm_cost(body["input_tokens"], body["output_tokens"]), 6
    )
    [row] = await _logs(engine)
    assert row.endpoint == "ask" and row.outcome == "answered"
    assert row.request_id == response.headers["x-request-id"]
    assert row.input_tokens == body["input_tokens"]
    assert row.citations == 1 and row.chunks_retrieved >= 1
    assert row.guard_ms is not None and row.retrieval_ms is not None
    assert row.generation_ms is not None and row.latency_ms >= 0
    # The question text is not stored anywhere in the row.
    assert QUESTION not in " ".join(str(v) for v in vars(row).values())


async def test_refusal_is_logged_with_its_reason(client: AsyncClient, engine: AsyncEngine) -> None:
    await client.post(ASK, json={"question": QUESTION})  # no documents yet

    [row] = await _logs(engine)
    assert row.outcome == "refused" and row.refusal_reason == "no_documents"
    assert row.input_tokens == 0 and row.cost_usd == 0.0


async def test_upstream_failure_is_logged_as_an_error(
    client: AsyncClient, ask_services: AskServices, engine: AsyncEngine
) -> None:
    await _upload(client)
    embedder = ask_services.embedder
    assert isinstance(embedder, FakeEmbedder)
    embedder.fail = True

    assert (await client.post(ASK, json={"question": QUESTION})).status_code == 503

    [row] = await _logs(engine)
    assert row.outcome == "error" and row.error_code == "upstream_unavailable"


async def test_stream_is_logged_once_and_done_carries_usage(
    client: AsyncClient, engine: AsyncEngine
) -> None:
    await _upload(client)

    events = _sse((await client.post(STREAM, json={"question": QUESTION})).text)

    done = events[-1]
    assert done[0] == "done"
    assert done[1]["input_tokens"] == 1000 and done[1]["output_tokens"] > 0
    assert done[1]["cost_usd"] > 0
    [row] = await _logs(engine)
    assert row.endpoint == "ask_stream" and row.outcome == "answered"


async def test_stream_failure_midway_is_logged_as_an_error(
    client: AsyncClient, ask_services: AskServices, engine: AsyncEngine
) -> None:
    await _upload(client)
    _llm(ask_services).fail_after = 2

    events = _sse((await client.post(STREAM, json={"question": QUESTION})).text)

    assert events[-1][0] == "error"
    [row] = await _logs(engine)
    assert row.outcome == "error" and row.error_code == "upstream_unavailable"


# ── metrics ──────────────────────────────────────────────────────────────────────
async def test_metrics_summarise_my_questions_only(
    make_client: MakeClient, ask_services: AskServices, engine: AsyncEngine
) -> None:
    me = await make_client("me@example.com")
    other = await make_client("other@example.com")
    await _upload(me)
    await me.post(ASK, json={"question": QUESTION})  # answered
    await me.post(ASK, json={"question": QUESTION})  # answered
    _llm(ask_services).answer = "NOT_IN_DOCUMENTS"
    await me.post(ASK, json={"question": QUESTION})  # refused by the model
    await other.post(ASK, json={"question": QUESTION})  # someone else's question
    # A row older than the window must not count.
    my_id = uuid.UUID((await me.get(f"{API_PREFIX}/auth/me")).json()["id"])
    async with async_sessionmaker(engine)() as session:
        session.add(
            QueryLog(
                owner_id=my_id,
                endpoint="ask",
                outcome="answered",
                latency_ms=99_999,
                created_at=datetime.now(UTC) - timedelta(days=10),
            )
        )
        await session.commit()

    body = (await me.get(METRICS, params={"days": 7})).json()

    assert body["days"] == 7
    assert body["questions"] == 3
    assert (body["answered"], body["refused"], body["errors"]) == (2, 1, 0)
    assert body["refusal_rate"] == round(1 / 3, 4)
    assert body["refusals_by_reason"] == {"not_in_documents": 1}
    assert body["latency_ms"]["p50"] is not None and body["latency_ms"]["p95"] < 99_999
    assert body["tokens"]["input"] == 3000
    assert body["cost_usd"]["per_question"] == pytest.approx(
        body["cost_usd"]["total"] / 3, abs=1e-6
    )
    wider = (await me.get(METRICS, params={"days": 30})).json()
    assert wider["questions"] == 4  # the old row is inside a 30-day window


async def test_metrics_with_no_questions(client: AsyncClient) -> None:
    body = (await client.get(METRICS)).json()

    assert body["questions"] == 0 and body["refusal_rate"] == 0.0
    assert body["latency_ms"] == {"p50": None, "p95": None}
    assert body["cost_usd"] == {"total": 0.0, "per_question": 0.0}


@pytest.mark.parametrize("days", [0, 91, "week"])
async def test_metrics_days_out_of_range_is_422(client: AsyncClient, days: object) -> None:
    assert (await client.get(METRICS, params={"days": days})).status_code == 422


@pytest.mark.parametrize(
    ("values", "q", "expected"),
    [
        ([], 50, None),
        ([5.0], 95, 5.0),
        ([1.0, 2.0, 3.0, 4.0], 50, 2.5),
        ([float(v) for v in range(1, 101)], 95, 95.05),
        ([10.0, 1.0, 5.0], 0, 1.0),
        ([10.0, 1.0, 5.0], 100, 10.0),
    ],
)
def test_percentile_interpolates(values: list[float], q: float, expected: float | None) -> None:
    result = percentile(values, q)
    assert result == (pytest.approx(expected) if expected is not None else None)


async def test_log_is_written_even_when_the_request_is_cancelled(engine: AsyncEngine) -> None:
    """A browser disconnect cancels the stream task via an anyio cancel scope; the write
    is shielded so the row still lands."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    trace = QueryTrace(uuid.uuid4(), "ask_stream", "req-1", outcome="cancelled")

    async with anyio.create_task_group() as group:
        group.cancel_scope.cancel()  # already cancelled before the write starts
        group.start_soon(record, factory, trace)

    [row] = await _logs(engine)
    assert row.outcome == "cancelled" and row.request_id == "req-1"
