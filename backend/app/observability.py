"""Request ids, structured JSON logs and per-request latency.

Why:
    The brief asks to "log each request with an id, latency and errors; never log
    secrets". Every request gets an id (returned in the `X-Request-ID` header and in
    every error body) so a user's report can be matched to the server log line.

How:
    `RequestContextMiddleware` is a plain ASGI middleware (not Starlette's
    BaseHTTPMiddleware), because plain ASGI passes streamed responses (Server-Sent
    Events for answers) through untouched. It logs one JSON line per request when the
    response finishes. Logs never contain request bodies, document text or secrets.
"""

from __future__ import annotations

import logging
import sys
import time
import uuid
from contextvars import ContextVar

from pythonjsonlogger.json import JsonFormatter
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# The current request's id, readable from anywhere (e.g. in log records) without
# passing it through every function.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

logger = logging.getLogger("app.request")


class _RequestIdFilter(logging.Filter):
    """Adds the current request id to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def configure_logging(level: int = logging.INFO) -> None:
    """Send all logs to stdout as one JSON object per line (easy to search and ship)."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        JsonFormatter("%(asctime)s %(levelname)s %(name)s %(message)s %(request_id)s")
    )
    handler.addFilter(_RequestIdFilter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)


class RequestContextMiddleware:
    """Assigns a request id, exposes it as `X-Request-ID`, and logs status + latency."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # websockets / lifespan pass straight through
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex
        token = request_id_var.set(request_id)
        # FastAPI's `request.state` reads from scope["state"]; error handlers use it.
        scope.setdefault("state", {})["request_id"] = request_id
        started = time.perf_counter()
        status_code = 500  # if the app crashes before responding, log it as 500

        async def send_with_header(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            # Path only, never the query string (it could contain user text).
            logger.info(
                "request",
                extra={
                    "method": scope.get("method"),
                    "path": scope.get("path"),
                    "status": status_code,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            request_id_var.reset(token)
