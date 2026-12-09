"""Tracing tests (Bonus C): the off switch costs nothing, and traces carry no content.

The "on" tests use a real Langfuse client whose spans go to an in-memory exporter
instead of the network, on a private OpenTelemetry provider (the global one is not
touched). They check the span tree for /ask and for an upload, and that no question,
answer, file name or document text appears anywhere in the exported spans.
"""

from __future__ import annotations

import io
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import tracing
from app.config import API_PREFIX, LLM_MODEL

POLICY_MD = b"""# Leave policy

## Sick leave

Employees receive ten days of paid sick leave per calendar year after completing a
six-month probation period. Unused sick leave does not carry over to the next year.
"""
QUESTION = "How many days of paid sick leave do employees receive per year?"
ANSWER_WORDS = "10 days of sick leave"  # from FakeAnswerModel's fixed answer


@pytest.fixture
def exporter() -> Iterator[InMemorySpanExporter]:
    """Tracing on, exporting to memory. A unique key: the SDK keeps one client per key."""
    memory = InMemorySpanExporter()
    tracing.configure(
        public_key=f"pk-lf-test-{uuid.uuid4().hex}",
        secret_key="sk-lf-test",
        base_url="http://localhost:1",  # never contacted: spans go to `memory`
        span_exporter=memory,
        tracer_provider=TracerProvider(),
    )
    yield memory
    tracing.shutdown()


def _spans(memory: InMemorySpanExporter) -> list[ReadableSpan]:
    tracing.flush()
    return list(memory.get_finished_spans())


def _by_name(spans: list[ReadableSpan]) -> dict[str, ReadableSpan]:
    return {span.name: span for span in spans}


def _attributes_text(spans: list[ReadableSpan]) -> str:
    """Every exported attribute value of every span, as one string to search."""
    return json.dumps([dict(span.attributes or {}) for span in spans], default=str)


def _attr(span: ReadableSpan, suffix: str) -> Any:
    """The attribute whose key ends with `suffix` (keys are SDK-namespaced)."""
    matches = [v for k, v in (span.attributes or {}).items() if k.endswith(suffix)]
    assert matches, f"{span.name} has no attribute ending in {suffix!r}"
    return matches[0]


def _meta(span: ReadableSpan, key: str) -> Any:
    """One metadata value (the SDK stores each one JSON-encoded)."""
    return json.loads(_attr(span, f"observation.metadata.{key}"))


async def _upload(client: AsyncClient) -> None:
    response = await client.post(
        f"{API_PREFIX}/documents",
        files={"file": ("leave-policy.md", io.BytesIO(POLICY_MD), "text/markdown")},
    )
    assert response.status_code == 201, response.text


# ── off ─────────────────────────────────────────────────────────────────────────
def test_tracing_is_off_without_keys() -> None:
    assert tracing.start_trace("ask", request_id="r", user_id="u") is tracing.NOOP
    with tracing.NOOP.step("guard") as step:
        assert step is tracing.NOOP
        step.update(metadata={"x": 1}, usage={"input": 1}, cost_usd=0.1, error="E")
    tracing.NOOP.end()
    tracing.flush()  # no client: nothing to do, nothing raised


async def test_requests_work_with_tracing_off(client: AsyncClient) -> None:
    await _upload(client)
    response = await client.post(f"{API_PREFIX}/ask", json={"question": QUESTION})
    assert response.status_code == 200
    assert response.json()["answerable"] is True


# ── on ──────────────────────────────────────────────────────────────────────────
async def test_ask_trace_has_steps_and_metadata_but_no_text(
    client: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    await _upload(client)
    exporter.clear()

    response = await client.post(f"{API_PREFIX}/ask", json={"question": QUESTION})
    assert response.status_code == 200 and response.json()["answerable"] is True

    spans = _spans(exporter)
    named = _by_name(spans)
    assert {"ask", "guard", "retrieval", "generation"} <= named.keys()
    root = named["ask"]
    for step in ("guard", "retrieval", "generation"):
        assert named[step].parent is not None
        assert named[step].parent.span_id == root.context.span_id
        assert named[step].context.trace_id == root.context.trace_id

    generation = named["generation"]
    assert _attr(generation, "observation.model.name") == LLM_MODEL
    usage = json.loads(_attr(generation, "observation.usage_details"))
    assert usage["input"] > 0 and usage["output"] > 0
    assert json.loads(_attr(generation, "observation.cost_details"))["total"] > 0
    assert json.loads(_attr(root, "trace.metadata.request_id")) == response.headers["x-request-id"]
    assert _meta(root, "outcome") == "answered"
    for span in (root, *(named[step] for step in ("guard", "retrieval", "generation"))):
        uuid.UUID(_attr(span, "user.id"))  # the owner id, on every span of the trace
    assert _meta(named["retrieval"], "chunks") >= 1
    assert _meta(named["guard"], "attack") is False

    text = _attributes_text(spans)
    assert QUESTION not in text and "sick leave" not in text.lower()
    assert ANSWER_WORDS not in text


async def test_ask_refusal_reason_is_traced(
    client: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    await _upload(client)
    exporter.clear()

    question = "Explain quantum chromodynamics gluon confinement"
    response = await client.post(f"{API_PREFIX}/ask", json={"question": question})
    assert response.json()["answerable"] is False

    spans = _spans(exporter)
    root = _by_name(spans)["ask"]
    assert _meta(root, "outcome") == "refused"
    assert _meta(root, "refusal_reason") == response.json()["refusal_reason"]
    assert question not in _attributes_text(spans)


async def test_stream_trace_ends_after_the_stream(
    client: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    await _upload(client)
    exporter.clear()

    response = await client.post(f"{API_PREFIX}/ask/stream", json={"question": QUESTION})
    assert response.status_code == 200 and "event: done" in response.text

    named = _by_name(_spans(exporter))
    assert {"ask", "guard", "retrieval", "generation"} <= named.keys()
    assert named["generation"].parent.span_id == named["ask"].context.span_id


async def test_ingest_trace_has_steps_and_counts_but_no_text(
    client: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    await _upload(client)

    spans = _spans(exporter)
    named = _by_name(spans)
    assert {"ingest", "extract", "chunk", "guard_scan", "embed_text", "upsert"} <= named.keys()
    root = named["ingest"]
    assert _meta(root, "chunks") == 1
    assert _meta(named["upsert"], "vectors") == 1

    text = _attributes_text(spans)
    assert "leave-policy" not in text and "probation" not in text


async def test_tracing_errors_never_break_a_request(
    client: AsyncClient, exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("exporter down")

    monkeypatch.setattr(tracing._client, "start_observation", broken)

    await _upload(client)
    response = await client.post(f"{API_PREFIX}/ask", json={"question": QUESTION})
    assert response.status_code == 200 and response.json()["answerable"] is True
