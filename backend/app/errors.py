"""Application errors and the single JSON error shape every failure uses.

Why:
    The brief asks for "clear, consistent error responses with the correct HTTP status
    codes". Business code raises a typed `AppError` (never builds HTTP responses); the
    handlers below turn every error, including FastAPI's own validation errors and the
    rate limiter's, into one shape:

        {"error": {"code": "...", "message": "...", "request_id": "...", "details": {...}}}

How:
    Each subclass fixes its status code and machine-readable `code`; the message is
    plain language for the user and must never contain secrets or stack traces.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base class for every error the API reports on purpose.

    Attributes:
        status_code: HTTP status returned to the client.
        code: Stable machine-readable identifier (the frontend switches on it).
        message: Human-readable explanation shown to the user.
        details: Optional extra data (e.g. the id of the existing duplicate).
    """

    status_code = 500
    code = "internal_error"
    # Extra response headers (e.g. WWW-Authenticate on 401); None for most errors.
    headers: dict[str, str] | None = None

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


# ── 400 Bad Request: the file itself is the problem ─────────────────────────────
class EmptyFileError(AppError):
    status_code = 400
    code = "empty_file"


class UnreadableFileError(AppError):
    status_code = 400
    code = "unreadable_file"


class NoExtractableTextError(AppError):
    status_code = 400
    code = "no_extractable_text"


# ── 401: who is asking? (Bonus A) ───────────────────────────────────────────────
class InvalidCredentialsError(AppError):
    """Wrong email or password. One message for both, so emails cannot be probed."""

    status_code = 401
    code = "invalid_credentials"


class NotAuthenticatedError(AppError):
    """No token, a malformed or forged token, or an expired one."""

    status_code = 401
    code = "not_authenticated"
    # RFC 6750: a 401 for a bearer-protected resource names the scheme.
    headers = {"WWW-Authenticate": "Bearer"}


# ── 404 / 409 ───────────────────────────────────────────────────────────────────
class DocumentNotFoundError(AppError):
    """Also used when the document exists but belongs to someone else, so ids cannot
    be probed (404, not 403)."""

    status_code = 404
    code = "document_not_found"


class DuplicateDocumentError(AppError):
    status_code = 409
    code = "duplicate_document"


class EmailTakenError(AppError):
    status_code = 409
    code = "email_taken"


# ── 413 / 415: size and type limits ─────────────────────────────────────────────
class FileTooLargeError(AppError):
    status_code = 413
    code = "file_too_large"


class DocumentTooLargeError(AppError):
    """Readable, but more pages, slides or rows than we accept."""

    status_code = 413
    code = "document_too_large"


class UnsupportedFileTypeError(AppError):
    status_code = 415
    code = "unsupported_file_type"


# ── 502 / 503: an external service failed ──────────────────────────────────────
class UpstreamRequestError(AppError):
    """An external API rejected our request (a bug on our side, not an outage)."""

    status_code = 502
    code = "upstream_error"


class UpstreamUnavailableError(AppError):
    """An external API (Cohere, Groq, Pinecone, Neon) was down or timed out after retries."""

    status_code = 503
    code = "upstream_unavailable"


def _error_body(
    request: Request, code: str, message: str, details: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the one error shape, including the request id set by the middleware."""
    return {
        "error": {
            "code": code,
            "message": message,
            "request_id": getattr(request.state, "request_id", None),
            "details": details or {},
        }
    }


def register_error_handlers(app: FastAPI) -> None:
    """Attach handlers so every error leaves the API in the same JSON shape."""

    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        # Expected failures are logged at info level: they are not bugs.
        logger.info("app_error", extra={"code": exc.code, "status": exc.status_code})
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(request, exc.code, exc.message, exc.details),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # 422: the request body or parameters do not match the schema. We list the
        # failing fields but never echo the submitted values back.
        fields = [
            {"field": ".".join(str(p) for p in err.get("loc", [])), "problem": err.get("msg")}
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content=_error_body(
                request, "invalid_request", "The request data is invalid.", {"fields": fields}
            ),
        )

    @app.exception_handler(RateLimitExceeded)
    async def _rate_limited(request: Request, exc: RateLimitExceeded) -> JSONResponse:
        return JSONResponse(
            status_code=429,
            content=_error_body(
                request,
                "rate_limited",
                f"Too many requests ({exc.detail}). Please wait a moment and try again.",
            ),
        )

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        # A real bug: log the stack trace server-side, return a generic message.
        logger.exception("unhandled_error")
        return JSONResponse(
            status_code=500,
            content=_error_body(request, "internal_error", "Something went wrong on our side."),
        )
