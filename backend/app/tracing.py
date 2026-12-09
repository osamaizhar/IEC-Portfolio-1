"""Tracing (Bonus C): one Langfuse trace per question and per upload, metadata only.

What is sent:
    "ask" traces with child steps guard, retrieval and generation (model, input and
    output tokens, cost, latency, refusal reason); "ingest" traces with extract,
    vision, chunk, guard_scan, embed and upsert steps and their counts. Each trace
    carries the request id (matches the X-Request-ID header and the query_logs row)
    and the user id. Question, answer and document text are NOT sent unless
    TRACE_CAPTURE_CONTENT is turned on (see config.py for why it is off).

Why a wrapper:
    Business code calls this small API (`start_trace`, `Span.step`, `Span.update`)
    and never imports the Langfuse SDK. When the keys are not set, every call hits a
    shared no-op object, so tracing costs nothing and tests need no network.

How:
    Spans are created as explicit children ("start_observation"), never as the
    "current" OpenTelemetry span. A streamed answer finishes in a different task
    than the one that started it, and explicit parents keep the trace intact
    across that hand-over. Trace-level attributes (trace name, user id, request id)
    are applied to every span through `propagate_attributes`, as Langfuse requires
    for per-user aggregation.

Safety:
    A tracing failure must never break a request: every SDK call is wrapped, the
    first failure is logged once as a warning, and the request carries on.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Any, TypeVar

from app.config import TRACE_CAPTURE_CONTENT, Settings

logger = logging.getLogger(__name__)
T = TypeVar("T")

_client: Any = None  # the Langfuse client when tracing is on, else None
_warned = False


def _warn_once(action: str) -> None:
    """Log the first tracing failure only: a broken exporter must not flood the logs."""
    global _warned
    if not _warned:
        _warned = True
        logger.warning("tracing_failed", extra={"action": action}, exc_info=True)


def _clean(values: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop None values so optional fields are simply absent in Langfuse."""
    if not values:
        return None
    return {k: v for k, v in values.items() if v is not None} or None


def content(text: str | None) -> str | None:
    """User or document text, passed on only when TRACE_CAPTURE_CONTENT is on."""
    return text if TRACE_CAPTURE_CONTENT else None


class Span:
    """One observation in a trace. The base class is the no-op used when tracing is off."""

    def step(
        self, name: str, *, as_type: str = "span", metadata: dict[str, Any] | None = None
    ) -> _StepContext:
        """A child observation that ends when the `with` block ends (errors recorded)."""
        return _NOOP_STEP

    def update(
        self,
        *,
        metadata: dict[str, Any] | None = None,
        model: str | None = None,
        usage: dict[str, int] | None = None,
        cost_usd: float | None = None,
        input: str | None = None,
        output: str | None = None,
        error: str | None = None,
    ) -> None:
        """Add facts as they become known (all optional)."""

    def end(self) -> None:
        """Close the observation (idempotent)."""

    def _child(
        self, name: str, *, as_type: str = "span", metadata: dict[str, Any] | None = None
    ) -> Span:
        return self  # the no-op has no children: it is its own child

    async def traced(
        self, name: str, work: Awaitable[T], *, as_type: str = "span", **metadata: Any
    ) -> T:
        """Await `work` inside a child step, e.g. one branch of an asyncio.gather."""
        with self.step(name, as_type=as_type, metadata=metadata or None):
            return await work


NOOP = Span()


class _StepContext:
    """Context manager returned by `Span.step` (a shared instance when tracing is off)."""

    def __init__(self, parent: Span | None = None, name: str = "", **options: Any) -> None:
        self._parent, self._name, self._options = parent, name, options
        self._span: Span = NOOP

    def __enter__(self) -> Span:
        if self._parent is not None:
            self._span = self._parent._child(self._name, **self._options)
        return self._span

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, _: Any
    ) -> None:
        if exc_type is not None:
            if issubclass(exc_type, (GeneratorExit, asyncio.CancelledError)):
                self._span.update(metadata={"cancelled": True})  # the client went away
            else:
                # The exception type only: messages can contain user or vendor text.
                self._span.update(error=exc_type.__name__)
        self._span.end()


_NOOP_STEP = _StepContext()


class _LangfuseSpan(Span):
    """A live Langfuse observation. Every SDK call is guarded by `_warn_once`."""

    def __init__(self, observation: Any, trace_attributes: dict[str, Any]) -> None:
        self._observation = observation
        self._trace_attributes = trace_attributes
        self._ended = False

    def _child(
        self, name: str, *, as_type: str = "span", metadata: dict[str, Any] | None = None
    ) -> Span:
        try:
            from langfuse import propagate_attributes

            with propagate_attributes(**self._trace_attributes):
                child = self._observation.start_observation(
                    name=name, as_type=as_type, metadata=_clean(metadata)
                )
            return _LangfuseSpan(child, self._trace_attributes)
        except Exception:
            _warn_once("start_span")
            return NOOP

    def step(
        self, name: str, *, as_type: str = "span", metadata: dict[str, Any] | None = None
    ) -> _StepContext:
        return _StepContext(self, name, as_type=as_type, metadata=metadata)

    def update(
        self,
        *,
        metadata: dict[str, Any] | None = None,
        model: str | None = None,
        usage: dict[str, int] | None = None,
        cost_usd: float | None = None,
        input: str | None = None,
        output: str | None = None,
        error: str | None = None,
    ) -> None:
        fields: dict[str, Any] = {
            "metadata": _clean(metadata),
            "model": model,
            "usage_details": usage,
            "cost_details": {"total": cost_usd} if cost_usd is not None else None,
            "input": input,
            "output": output,
        }
        if error is not None:
            fields["level"], fields["status_message"] = "ERROR", error
        try:
            self._observation.update(**{k: v for k, v in fields.items() if v is not None})
        except Exception:
            _warn_once("update_span")

    def end(self) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            self._observation.end()
        except Exception:
            _warn_once("end_span")


def start_trace(
    name: str,
    *,
    request_id: str | None,
    user_id: str | None,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> Span:
    """Open a new trace (its root observation). The caller must `end()` it."""
    if _client is None:
        return NOOP
    attributes: dict[str, Any] = {"trace_name": name, "tags": tags}
    if user_id:
        attributes["user_id"] = user_id
    if request_id:
        attributes["metadata"] = {"request_id": request_id}
    attributes = {k: v for k, v in attributes.items() if v is not None}
    try:
        from langfuse import propagate_attributes

        with propagate_attributes(**attributes):
            root = _client.start_observation(name=name, as_type="span", metadata=_clean(metadata))
        return _LangfuseSpan(root, attributes)
    except Exception:
        _warn_once("start_trace")
        return NOOP


def configure(
    public_key: str,
    secret_key: str,
    base_url: str | None = None,
    **client_options: Any,
) -> None:
    """Start the Langfuse client (tests pass `span_exporter` / `tracer_provider`)."""
    global _client
    from langfuse import Langfuse

    _client = Langfuse(
        public_key=public_key, secret_key=secret_key, base_url=base_url, **client_options
    )


def init_from_settings(settings: Settings) -> bool:
    """Turn tracing on when both Langfuse keys are set. Returns whether it is on."""
    public = settings.langfuse_public_key.get_secret_value() if settings.langfuse_public_key else ""
    secret = settings.langfuse_secret_key.get_secret_value() if settings.langfuse_secret_key else ""
    if not (public and secret):
        return False
    try:
        configure(public, secret, settings.langfuse_base_url)
    except Exception:
        _warn_once("init")
        return False
    logger.info("tracing_enabled", extra={"provider": "langfuse"})
    return True


def flush() -> None:
    """Send buffered spans now (spans are exported in the background in batches)."""
    if _client is not None:
        try:
            _client.flush()
        except Exception:
            _warn_once("flush")


def shutdown() -> None:
    """Flush and stop the exporter (app shutdown); tracing is off afterwards."""
    global _client
    if _client is not None:
        try:
            _client.shutdown()
        except Exception:
            _warn_once("shutdown")
        _client = None
