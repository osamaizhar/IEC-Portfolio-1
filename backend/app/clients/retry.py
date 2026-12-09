"""One retry and timeout policy for every external call (written once, used everywhere).

Policy:
    - Each attempt gets a hard timeout (EXTERNAL_TIMEOUT_SECONDS).
    - Transient failures (timeouts, connection errors, HTTP 408/409/425/429/5xx) are
      retried up to RETRY_ATTEMPTS times with exponential backoff plus jitter
      (about 1 s, 2 s, 4 s), so brief outages and rate limits are ridden out.
    - When retries run out the caller gets `UpstreamUnavailableError` (HTTP 503).
    - A non-transient failure (e.g. HTTP 400 from the vendor: our request was wrong)
      is not retried and becomes `UpstreamRequestError` (HTTP 502).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.config import EXTERNAL_TIMEOUT_SECONDS, RETRY_ATTEMPTS, RETRY_MAX_WAIT_SECONDS
from app.errors import AppError, UpstreamRequestError, UpstreamUnavailableError

logger = logging.getLogger(__name__)
T = TypeVar("T")

# HTTP statuses worth retrying: timeout, conflict/too-early, rate limit.
_RETRYABLE_STATUSES = {408, 409, 425, 429}


def _status_of(exc: BaseException) -> int | None:
    """Find an HTTP status code on a vendor SDK exception, whatever its shape."""
    for candidate in (exc, getattr(exc, "response", None)):
        for attr in ("status_code", "status", "http_status"):
            value = getattr(candidate, attr, None)
            if isinstance(value, int):
                return value
    return None


def is_transient(exc: BaseException) -> bool:
    """True when retrying might succeed (timeouts, network errors, 429, 5xx).

    Vendor SDKs wrap network failures in their own types (e.g. groq.APIConnectionError
    raised `from` an httpx error), so the cause chain is checked as well.
    """
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(
            cause, (TimeoutError, asyncio.TimeoutError, ConnectionError, httpx.TransportError)
        ):
            return True
        cause = cause.__cause__
    status = _status_of(exc)
    return status is not None and (status in _RETRYABLE_STATUSES or status >= 500)


async def call_external(service: str, operation: Callable[[], Awaitable[T]]) -> T:
    """Run one external call with the timeout + retry policy.

    Args:
        service: Name shown in errors and logs ("cohere", "pinecone", "groq").
        operation: Zero-argument coroutine factory; called again for each attempt.

    Raises:
        UpstreamUnavailableError: transient failures persisted after all retries.
        UpstreamRequestError: the vendor rejected the request (not retried).
    """
    try:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(RETRY_ATTEMPTS),
            wait=wait_exponential_jitter(initial=1, max=RETRY_MAX_WAIT_SECONDS),
            retry=retry_if_exception(is_transient),
            reraise=False,
        ):
            with attempt:
                async with asyncio.timeout(EXTERNAL_TIMEOUT_SECONDS):
                    return await operation()
    except RetryError as exc:  # every attempt failed with a transient error
        logger.warning("external_unavailable", extra={"service": service})
        raise UpstreamUnavailableError(
            f"The {service} service is unavailable right now. Please try again shortly.",
            {"service": service},
        ) from exc.last_attempt.exception()
    except AppError:
        raise  # already one of ours
    except Exception as exc:  # non-transient: do not retry, do not leak vendor details
        logger.error("external_rejected", extra={"service": service, "status": _status_of(exc)})
        raise UpstreamRequestError(
            f"The {service} service rejected the request.", {"service": service}
        ) from exc
    raise AssertionError("unreachable")  # AsyncRetrying always returns or raises
