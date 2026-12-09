"""The ask flow: one code path behind both POST /ask (JSON) and POST /ask/stream (SSE).

Two stages:
    `prepare()` runs before any response is sent: the no-documents check, then the
    injection guard and retrieval in parallel, then the relevance gate. Its failures
    (e.g. Cohere down) are ordinary HTTP errors (503), because no stream has started.

    `events()` then yields the answer as named events, in this order:
        retrieved   the chunks and scores (sent first so the evidence panel fills at once)
        token       each checked piece of answer text (any number)
        citations   the checked citation list, after the last token
        done        request id and latency
    or `refusal` in place of token/citations/done. A failure after the stream has
    started cannot change the HTTP status any more, so the SSE route turns it into
    an `error` event.

`collect()` consumes the same events into one JSON response, so the evaluation
measures exactly what users see in the browser.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from app import tracing
from app.clients.base import AnswerModel, Embedder, InjectionGuard, VectorStore
from app.clients.retry import is_transient
from app.config import (
    API_PREFIX,
    GUARD_MODEL,
    MIN_SIMILARITY,
    QUOTE_MAX_CHARS,
    RETRIEVAL_TOP_K,
    TRACE_CAPTURE_CONTENT,
)
from app.errors import AppError
from app.generation import (
    REFUSAL_MESSAGES,
    FinishedEvent,
    RefusalReason,
    TokenEvent,
    generate,
)
from app.guardrails import is_prompt_injection
from app.ingestion.chunking import count_tokens
from app.monitoring import QueryTrace, llm_cost_usd
from app.retrieval import RetrievedChunk, count_ready_documents, retrieve
from app.schemas import AskResponse, CitationOut, RetrievedOut, SourceChunkOut

logger = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass
class AskServices:
    """External services the ask flow needs (real clients in production, fakes in tests).

    `watched_secrets` are the literal secret values the output leak check blocks.
    """

    embedder: Embedder
    vector_store: VectorStore
    guard: InjectionGuard
    llm: AnswerModel
    watched_secrets: tuple[str, ...] = ()


@dataclass
class PreparedAsk:
    """The result of the pre-stream stage: the chunks to use, or why we refuse."""

    question: str
    chunks: list[RetrievedChunk] = field(default_factory=list)
    refusal: RefusalReason | None = None


@dataclass(frozen=True)
class AskEvent:
    """One named event with a JSON-ready payload."""

    name: str
    data: dict[str, Any]


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def source_chunk_out(chunk: RetrievedChunk, cited: bool = False) -> SourceChunkOut:
    """API view of a retrieved chunk (also used by POST /search)."""
    return SourceChunkOut(
        chunk_id=chunk.chunk_id,
        document_id=chunk.document_id,
        file_name=chunk.file_name,
        file_type=chunk.file_type,
        location_label=chunk.location_label,
        section=chunk.section,
        page_start=chunk.page_start,
        page_end=chunk.page_end,
        modality=chunk.modality,
        similarity=round(chunk.similarity, 4),
        text=chunk.text,
        image_url=f"{API_PREFIX}/chunks/{chunk.chunk_id}/image"
        if chunk.modality == "image"
        else None,
        cited=cited,
    )


def _citation_out(n: int, chunk: RetrievedChunk) -> CitationOut:
    quote = chunk.text if len(chunk.text) <= QUOTE_MAX_CHARS else chunk.text[:QUOTE_MAX_CHARS]
    return CitationOut(
        n=n,
        chunk_id=chunk.chunk_id,
        document_id=chunk.document_id,
        file_name=chunk.file_name,
        location_label=chunk.location_label,
        section=chunk.section,
        page_start=chunk.page_start,
        page_end=chunk.page_end,
        modality=chunk.modality,
        quote=quote.rstrip() + ("..." if len(chunk.text) > QUOTE_MAX_CHARS else ""),
    )


async def _timed(coro: Awaitable[T]) -> tuple[T, int]:
    """Await `coro` and return (result, milliseconds it took)."""
    started = time.perf_counter()
    result = await coro
    return result, _elapsed_ms(started)


async def _guard_step(services: AskServices, question: str, trace: QueryTrace) -> tuple[bool, int]:
    """Prompt Guard verdict and its latency, as the "guard" step of the trace."""
    with trace.span.step("guard", as_type="guardrail", metadata={"model": GUARD_MODEL}) as span:
        attack, elapsed = await _timed(is_prompt_injection(services.guard, question))
        span.update(metadata={"attack": attack})
    return attack, elapsed


async def _retrieval_step(
    session: AsyncSession,
    services: AskServices,
    owner_id: uuid.UUID,
    question: str,
    document_ids: list[uuid.UUID] | None,
    trace: QueryTrace,
) -> tuple[list[RetrievedChunk], int]:
    """Embed + Pinecone search + ready filter, as the "retrieval" step of the trace."""
    metadata = {
        "top_k": RETRIEVAL_TOP_K,
        "embed_tokens": trace.embed_tokens,
        "document_filter": len(document_ids) if document_ids else None,
    }
    with trace.span.step("retrieval", as_type="retriever", metadata=metadata) as span:
        chunks, elapsed = await _timed(
            retrieve(
                session, services.embedder, services.vector_store, owner_id, question, document_ids
            )
        )
        span.update(
            metadata={
                "chunks": len(chunks),
                "top_similarity": round(chunks[0].similarity, 4) if chunks else None,
            }
        )
    return chunks, elapsed


async def prepare(
    session: AsyncSession,
    services: AskServices,
    owner_id: uuid.UUID,
    question: str,
    document_ids: list[uuid.UUID] | None = None,
    trace: QueryTrace | None = None,
) -> PreparedAsk:
    """Everything before generation. Raises AppError (e.g. 404, 503) before any stream starts.

    Order and why:
        1. No ready documents → refuse with no API calls at all.
        2. Injection guard and retrieval run in parallel (independent; saves ~100 ms).
           The guard's verdict wins: an attack is refused even if chunks were found.
        3. Relevance gate: best similarity below MIN_SIMILARITY → refuse without
           calling the LLM, so nothing can be invented and nothing is paid for.

    `trace` (Bonus C) receives step timings; omit it when nothing is logged (evaluation).
    """
    trace = trace or QueryTrace(owner_id, "untracked", None)
    trace.span.update(input=tracing.content(question))  # None unless content capture is on
    if await count_ready_documents(session, owner_id, document_ids) == 0:
        return PreparedAsk(question, refusal=RefusalReason.NO_DOCUMENTS)
    trace.embed_tokens = count_tokens(question)
    # return_exceptions=True waits for both, so a failed guard never leaves retrieval
    # still running on the request's database session; the first error is then raised.
    guarded, retrieved = await asyncio.gather(
        _guard_step(services, question, trace),
        _retrieval_step(session, services, owner_id, question, document_ids, trace),
        return_exceptions=True,
    )
    if isinstance(guarded, BaseException):
        raise guarded
    if isinstance(retrieved, BaseException):
        raise retrieved
    (attack, trace.guard_ms), (chunks, trace.retrieval_ms) = guarded, retrieved
    if attack:
        return PreparedAsk(question, refusal=RefusalReason.PROMPT_INJECTION)
    trace.chunks_retrieved = len(chunks)
    if not chunks or chunks[0].similarity < MIN_SIMILARITY:
        return PreparedAsk(question, chunks, RefusalReason.NOT_IN_DOCUMENTS)
    return PreparedAsk(question, chunks)


def _usage_fields(trace: QueryTrace) -> dict[str, Any]:
    """Token counts and cost, added to the closing `done` / `refusal` event."""
    return {
        "input_tokens": trace.usage.input_tokens,
        "output_tokens": trace.usage.output_tokens,
        "cost_usd": round(trace.cost_usd(), 6),
    }


def _refusal(
    reason: RefusalReason, request_id: str | None, started: float, trace: QueryTrace
) -> AskEvent:
    logger.info("ask_refused", extra={"reason": reason.value})
    trace.refused(reason.value)
    return AskEvent(
        "refusal",
        {
            "reason": reason.value,
            "message": REFUSAL_MESSAGES[reason],
            "request_id": request_id,
            "latency_ms": _elapsed_ms(started),
            **_usage_fields(trace),
        },
    )


async def events(
    services: AskServices,
    prepared: PreparedAsk,
    request_id: str | None,
    started: float,
    trace: QueryTrace | None = None,
) -> AsyncIterator[AskEvent]:
    """The answer as a sequence of named events (see the module docstring for the order)."""
    trace = trace or QueryTrace(uuid.UUID(int=0), "untracked", request_id)
    chunks = prepared.chunks
    if chunks:
        yield AskEvent(
            "retrieved",
            RetrievedOut(
                count=len(chunks), chunks=[source_chunk_out(c) for c in chunks]
            ).model_dump(mode="json"),
        )
    if prepared.refusal is not None:
        yield _refusal(prepared.refusal, request_id, started, trace)
        return

    finished = FinishedEvent(RefusalReason.NOT_IN_DOCUMENTS)
    generation_started = time.perf_counter()
    shown: list[str] | None = [] if TRACE_CAPTURE_CONTENT else None
    with trace.span.step(
        "generation", as_type="generation", metadata={"sources": len(chunks)}
    ) as span:
        async for event in generate(
            services.llm, prepared.question, chunks, services.watched_secrets, trace.usage
        ):
            if isinstance(event, FinishedEvent):
                finished = event
            else:
                if shown is not None and isinstance(event, TokenEvent):
                    shown.append(event.text)
                yield AskEvent("token", {"text": event.text})
        span.update(
            model=trace.usage.model or None,
            usage={"input": trace.usage.input_tokens, "output": trace.usage.output_tokens},
            cost_usd=llm_cost_usd(trace.usage),
            output="".join(shown) if shown is not None else None,
            metadata={
                "refusal": finished.refusal.value if finished.refusal else None,
                "cited_sources": len(finished.cited),
            },
        )
    trace.generation_ms = _elapsed_ms(generation_started)

    if finished.refusal is not None:
        yield _refusal(finished.refusal, request_id, started, trace)
        return
    if not finished.cited:
        # An "answer" that cites nothing we sent is not grounded: refuse rather than
        # show it. The UI replaces the streamed text with the refusal message.
        yield _refusal(RefusalReason.NOT_IN_DOCUMENTS, request_id, started, trace)
        return
    citations = [_citation_out(n, chunks[n - 1]) for n in finished.cited]
    yield AskEvent(
        "citations",
        {
            "citations": [c.model_dump(mode="json") for c in citations],
            "cited_chunk_ids": [c.chunk_id for c in citations],
        },
    )
    trace.outcome, trace.citations = "answered", len(citations)
    latency = _elapsed_ms(started)
    logger.info("ask_answered", extra={"latency_ms": latency, "citations": len(citations)})
    yield AskEvent(
        "done", {"request_id": request_id, "latency_ms": latency, **_usage_fields(trace)}
    )


async def sse_events(
    stream: AsyncIterator[AskEvent],
    request_id: str | None,
    trace: QueryTrace | None = None,
    on_finish: Callable[[QueryTrace], Awaitable[None]] | None = None,
) -> AsyncIterator[dict[str, str]]:
    """Format events for Server-Sent Events; a failure mid-stream becomes an `error` event.

    A client disconnect cancels this generator; the cancellation closes the model
    stream inside `generate()`, which stops the Groq request. `on_finish(trace)` runs
    exactly once at the end, whatever happened (it writes the query log).
    """
    try:
        async for event in stream:
            yield {"event": event.name, "data": json.dumps(event.data, ensure_ascii=False)}
    except asyncio.CancelledError:
        logger.info("ask_cancelled")  # the browser went away
        if trace is not None:
            trace.outcome = "cancelled"
        raise
    except AppError as exc:
        if trace is not None:
            trace.failed(exc.code)
        yield _error_event(exc.code, exc.message, request_id)
    except Exception as exc:
        if is_transient(exc):  # e.g. the Groq connection dropped halfway through
            logger.warning("ask_stream_interrupted", extra={"error": type(exc).__name__})
            if trace is not None:
                trace.failed("upstream_unavailable")
            yield _error_event(
                "upstream_unavailable",
                "The answer was interrupted because a service stopped responding. "
                "Please try again.",
                request_id,
            )
        else:
            logger.exception("ask_stream_failed")
            if trace is not None:
                trace.failed("internal_error")
            yield _error_event("internal_error", "Something went wrong on our side.", request_id)
    finally:
        if trace is not None and on_finish is not None:
            await on_finish(trace)


def _error_event(code: str, message: str, request_id: str | None) -> dict[str, str]:
    return {
        "event": "error",
        "data": json.dumps({"code": code, "message": message, "request_id": request_id}),
    }


async def collect(stream: AsyncIterator[AskEvent]) -> AskResponse:
    """Consume the events into one JSON answer (the POST /ask response).

    Errors propagate unchanged, so /ask returns a normal error response (e.g. 503).
    """
    answer_parts: list[str] = []
    retrieved = RetrievedOut(count=0, chunks=[])
    citations: list[CitationOut] = []
    refusal: RefusalReason | None = None
    message: str | None = None
    closing: dict[str, Any] = {}
    async for event in stream:
        if event.name == "retrieved":
            retrieved = RetrievedOut.model_validate(event.data)
        elif event.name == "token":
            answer_parts.append(event.data["text"])
        elif event.name == "citations":
            citations = [CitationOut.model_validate(c) for c in event.data["citations"]]
        elif event.name in ("done", "refusal"):
            closing = event.data
            if event.name == "refusal":
                refusal = RefusalReason(event.data["reason"])
                message = event.data["message"]
    cited_ids = {c.chunk_id for c in citations}
    for chunk in retrieved.chunks:
        chunk.cited = chunk.chunk_id in cited_ids
    return AskResponse(
        answerable=refusal is None,
        answer="" if refusal is not None else "".join(answer_parts).strip(),
        citations=citations,
        retrieved=retrieved,
        refusal_reason=refusal,
        message=message,
        request_id=closing.get("request_id"),
        latency_ms=closing.get("latency_ms", 0),
        input_tokens=closing.get("input_tokens", 0),
        output_tokens=closing.get("output_tokens", 0),
        cost_usd=closing.get("cost_usd", 0.0),
    )
