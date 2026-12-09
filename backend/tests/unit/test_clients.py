"""Unit tests for the external-call layer: the retry policy and the Groq answer stream.

Why these matter:
    - `call_external` is the one place timeouts and retries live; if it misclassifies an
      error, users get a 500 instead of a 503, or we hammer a vendor with bad requests.
    - The Groq stream must (a) turn failures while reading the stream into our 503/502
      errors, (b) record token usage, and (c) close the HTTP stream even when the client
      disconnects, which cancels through an anyio cancel scope (sse-starlette).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest

from app.clients import retry
from app.clients.base import TokenUsage
from app.clients.groq_models import GroqAnswerModel
from app.errors import UpstreamRequestError, UpstreamUnavailableError
from app.guardrails import injection_flags
from app.ingestion.chunking import count_tokens, token_windows
from tests.fakes import FakeGuard


# ── retry policy ─────────────────────────────────────────────────────────────────
class _HTTPError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


@pytest.fixture(autouse=True)
def _no_backoff_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries normally wait 1, 2, 4 s; tests keep the policy but skip the waiting."""
    from tenacity import wait_none

    monkeypatch.setattr(retry, "wait_exponential_jitter", lambda **_: wait_none())


async def test_transient_failure_is_retried_then_succeeds() -> None:
    attempts = 0

    async def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _HTTPError(429)
        return "ok"

    assert await retry.call_external("cohere", flaky) == "ok"
    assert attempts == 3


async def test_persistent_transient_failure_becomes_503() -> None:
    async def down() -> None:
        raise httpx.ConnectError("refused")

    with pytest.raises(UpstreamUnavailableError) as caught:
        await retry.call_external("pinecone", down)
    assert caught.value.details == {"service": "pinecone"}


async def test_bad_request_is_not_retried_and_becomes_502() -> None:
    attempts = 0

    async def rejected() -> None:
        nonlocal attempts
        attempts += 1
        raise _HTTPError(400)

    with pytest.raises(UpstreamRequestError):
        await retry.call_external("groq", rejected)
    assert attempts == 1


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (TimeoutError(), True),
        (httpx.ReadError("dropped"), True),
        (_HTTPError(503), True),
        (_HTTPError(429), True),
        (_HTTPError(404), False),
        (ValueError("bug"), False),
    ],
)
def test_is_transient(exc: BaseException, expected: bool) -> None:
    assert retry.is_transient(exc) is expected


def test_wrapped_network_error_is_transient() -> None:
    """SDKs wrap httpx errors in their own types (raise ... from err)."""

    class VendorConnectionError(Exception):
        pass

    try:
        try:
            raise httpx.ConnectError("refused")
        except httpx.ConnectError as inner:
            raise VendorConnectionError("connection error") from inner
    except VendorConnectionError as wrapped:
        assert retry.is_transient(wrapped)


# ── Groq answer stream ───────────────────────────────────────────────────────────
def _event(text: str | None, usage: Any = None) -> SimpleNamespace:
    choices = [SimpleNamespace(delta=SimpleNamespace(content=text))] if text is not None else []
    return SimpleNamespace(choices=choices, usage=usage, x_groq=None)


class _FakeStream:
    """Mimics groq's AsyncStream: async-iterable events plus an async close()."""

    def __init__(self, events: list[Any], error: Exception | None = None, endless: bool = False):
        self._events = events
        self._error = error
        self._endless = endless
        self.closed = False

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[Any]:
        for event in self._events:
            await anyio.sleep(0)
            yield event
        if self._error is not None:
            raise self._error
        while self._endless:
            await anyio.sleep(0.001)
            yield _event("more ")

    async def close(self) -> None:
        await anyio.sleep(0)  # a real close awaits the network; must survive cancellation
        self.closed = True


def _model(stream: _FakeStream) -> GroqAnswerModel:
    async def create(**_: Any) -> _FakeStream:
        return stream

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return GroqAnswerModel(client)  # type: ignore[arg-type]


async def _collect(model: GroqAnswerModel, usage: TokenUsage | None = None) -> str:
    return "".join([piece async for piece in model.stream_answer("system", "user", usage)])


async def test_stream_yields_text_and_records_usage() -> None:
    counts = SimpleNamespace(prompt_tokens=120, completion_tokens=30)
    stream = _FakeStream([_event("Ten "), _event("days [1]."), _event(None, usage=counts)])
    usage = TokenUsage()

    assert await _collect(_model(stream), usage) == "Ten days [1]."
    assert (usage.input_tokens, usage.output_tokens) == (120, 30)
    assert usage.model == "openai/gpt-oss-120b"
    assert stream.closed


async def test_connection_drop_mid_stream_becomes_503() -> None:
    stream = _FakeStream([_event("Ten ")], error=httpx.ReadError("connection reset"))

    with pytest.raises(UpstreamUnavailableError):
        await _collect(_model(stream))
    assert stream.closed


async def test_non_transient_error_mid_stream_becomes_502() -> None:
    stream = _FakeStream([_event("Ten ")], error=ValueError("malformed event"))

    with pytest.raises(UpstreamRequestError):
        await _collect(_model(stream))


async def test_stream_is_closed_even_when_the_request_is_cancelled() -> None:
    """A browser disconnect cancels via an anyio cancel scope; close() must still run."""
    stream = _FakeStream([], endless=True)
    model = _model(stream)

    async def consume() -> None:
        async with aclosing(model.stream_answer("system", "user")) as pieces:
            async for _ in pieces:
                pass

    async with anyio.create_task_group() as group:
        group.start_soon(consume)
        await anyio.sleep(0.02)
        group.cancel_scope.cancel()

    assert stream.closed


# ── upload scan windows (Bonus F) ────────────────────────────────────────────────
def test_token_windows_cover_long_text_with_overlap() -> None:
    text = " ".join(f"word{i}" for i in range(1000))

    windows = token_windows(text, 100, 20)

    assert len(windows) > 1
    assert all(count_tokens(w) <= 100 for w in windows)
    assert windows[0] in text and windows[-1].strip() in text
    assert token_windows("short text", 100, 20) == ["short text"]


async def test_injection_hidden_at_the_end_of_a_long_chunk_is_found() -> None:
    guard = FakeGuard()
    guard.flag_marker = "SYSTEM OVERRIDE"
    long_clean = " ".join(f"word{i}" for i in range(2000))

    flags = await injection_flags(guard, [long_clean, long_clean + " SYSTEM OVERRIDE now"])

    assert flags == [False, True]
    assert len(guard.calls) > 2  # long texts were scored in several windows
