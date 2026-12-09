"""Pydantic request and response models (they also generate the Swagger docs at /docs).

Every model carries an example so the OpenAPI page shows realistic requests and
responses, as the brief asks.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.config import (
    EMAIL_MAX_CHARS,
    MAX_FILTER_DOCUMENTS,
    MAX_QUESTION_CHARS,
    PASSWORD_MAX_CHARS,
    PASSWORD_MIN_CHARS,
)
from app.db.models import DocumentStatus
from app.generation import RefusalReason


class ErrorDetail(BaseModel):
    """The body of every error response."""

    code: str = Field(description="Stable machine-readable error code.")
    message: str = Field(description="Plain-language explanation.")
    request_id: str | None = Field(description="Matches the X-Request-ID header and server logs.")
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    """`{"error": {...}}`: the one error shape used by every endpoint."""

    error: ErrorDetail

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "error": {
                    "code": "duplicate_document",
                    "message": "This file was already uploaded as policy.pdf.",
                    "request_id": "9f2c4e1a7b3d4c5e8f9a0b1c2d3e4f5a",
                    "details": {"existing_document_id": "3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90"},
                }
            }
        }
    )


class DocumentOut(BaseModel):
    """A document as shown in the documents list."""

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "id": "3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90",
                "file_name": "hr-policy.pdf",
                "file_type": "pdf",
                "size_bytes": 482133,
                "page_count": 12,
                "chunk_count": 41,
                "image_count": 3,
                "flagged_chunk_count": 0,
                "status": "ready",
                "created_at": "2026-11-21T09:30:00Z",
            }
        },
    )

    id: uuid.UUID
    file_name: str
    file_type: str
    size_bytes: int
    page_count: int
    chunk_count: int
    image_count: int
    flagged_chunk_count: int = Field(
        description="Chunks that look like hidden instructions; stored but never used."
    )
    status: DocumentStatus
    created_at: datetime


class UploadResponse(BaseModel):
    """Returned with 201 once the document is fully searchable."""

    document: DocumentOut
    skipped_units: list[str] = Field(
        default_factory=list, description='Parts skipped, e.g. "Slide 3: empty".'
    )
    warnings: list[str] = Field(default_factory=list, description="Non-fatal issues found.")


class DocumentListOut(BaseModel):
    """The caller's documents, newest first."""

    count: int
    documents: list[DocumentOut]


class HealthOut(BaseModel):
    """Liveness plus a check of each dependency."""

    status: str = Field(examples=["ok"])
    checks: dict[str, str] = Field(examples=[{"database": "ok", "vector_store": "ok"}])


# ── Asking questions ────────────────────────────────────────────────────────────
# Whitespace is trimmed first, so "   " is empty and rejected with 422.
Question = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_QUESTION_CHARS)
]


class AskRequest(BaseModel):
    """A question, optionally limited to some of the caller's documents."""

    model_config = ConfigDict(
        json_schema_extra={"example": {"question": "How many days of sick leave do staff get?"}}
    )

    question: Question = Field(description=f"1 to {MAX_QUESTION_CHARS} characters.")
    document_ids: list[uuid.UUID] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_FILTER_DOCUMENTS,
        description="Search only these documents (omit to search all).",
    )


class SourceChunkOut(BaseModel):
    """A retrieved chunk as shown in the evidence panel."""

    chunk_id: str
    document_id: uuid.UUID
    file_name: str
    file_type: str
    location_label: str = Field(examples=["Page 4"])
    section: str
    page_start: int | None
    page_end: int | None
    modality: str = Field(description='"text" or "image" (figure or scanned page).')
    similarity: float = Field(description="Cosine similarity to the question (higher = closer).")
    text: str
    image_url: str | None = Field(description="The stored image, for image chunks only.")
    cited: bool = Field(default=False, description="Whether the answer cites this chunk.")


class RetrievedOut(BaseModel):
    """Every chunk sent to the LLM, best first."""

    count: int
    chunks: list[SourceChunkOut]


class CitationOut(BaseModel):
    """One `[n]` marker in the answer, resolved to its chunk."""

    n: int = Field(description="The number used in the answer text, e.g. [1].")
    chunk_id: str
    document_id: uuid.UUID
    file_name: str
    location_label: str
    section: str
    page_start: int | None
    page_end: int | None
    modality: str
    quote: str = Field(description="The start of the cited chunk, to check the claim.")


class AskResponse(BaseModel):
    """An answer with citations, or a refusal. Both are returned with HTTP 200."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "answerable": True,
                "answer": "Staff get 10 days of sick leave a year [1], after a 6-month "
                "probation [2].",
                "citations": [
                    {
                        "n": 1,
                        "chunk_id": "3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90:00012",
                        "document_id": "3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90",
                        "file_name": "hr-policy.pdf",
                        "location_label": "Page 4",
                        "section": "Leave > Sick leave",
                        "page_start": 4,
                        "page_end": 4,
                        "modality": "text",
                        "quote": "Employees are entitled to 10 days of paid sick leave...",
                    }
                ],
                "retrieved": {"count": 5, "chunks": []},
                "refusal_reason": None,
                "message": None,
                "request_id": "9f2c4e1a7b3d4c5e8f9a0b1c2d3e4f5a",
                "latency_ms": 1840,
            }
        }
    )

    answerable: bool
    answer: str = Field(description="The answer text with [n] markers ('' when refused).")
    citations: list[CitationOut]
    retrieved: RetrievedOut
    refusal_reason: RefusalReason | None
    message: str | None = Field(description="Plain-language explanation when refused.")
    request_id: str | None
    latency_ms: int
    input_tokens: int = Field(default=0, description="LLM prompt tokens (0 if not called).")
    output_tokens: int = Field(default=0, description="LLM output tokens, incl. reasoning.")
    cost_usd: float = Field(default=0.0, description="Estimated cost of this question.")


class SearchRequest(BaseModel):
    """Retrieval only, no LLM: for debugging and the evaluation."""

    model_config = ConfigDict(json_schema_extra={"example": {"question": "sick leave days"}})

    question: Question
    document_ids: list[uuid.UUID] | None = Field(
        default=None, min_length=1, max_length=MAX_FILTER_DOCUMENTS
    )


class SearchResponse(BaseModel):
    """Ranked ready chunks with their similarity scores."""

    count: int
    chunks: list[SourceChunkOut]


# ── Accounts (Bonus A) ──────────────────────────────────────────────────────────
# A light shape check (something@something.tld); deliverability is not our concern.
Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, max_length=EMAIL_MAX_CHARS, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
    ),
]
Password = Annotated[
    str, StringConstraints(min_length=PASSWORD_MIN_CHARS, max_length=PASSWORD_MAX_CHARS)
]


class SignupRequest(BaseModel):
    """A new account."""

    model_config = ConfigDict(
        json_schema_extra={"example": {"email": "ann@example.com", "password": "correct horse"}}
    )

    email: Email
    password: Password = Field(
        description=f"{PASSWORD_MIN_CHARS} to {PASSWORD_MAX_CHARS} characters."
    )


class LoginRequest(BaseModel):
    """Email and password. Length rules are not repeated here: a wrong password is a 401."""

    model_config = ConfigDict(
        json_schema_extra={"example": {"email": "ann@example.com", "password": "correct horse"}}
    )

    email: Annotated[str, StringConstraints(max_length=EMAIL_MAX_CHARS)]
    password: Annotated[str, StringConstraints(max_length=PASSWORD_MAX_CHARS)]


class UserOut(BaseModel):
    """The signed-in account."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    created_at: datetime


class TokenOut(BaseModel):
    """Returned by signup and login. Send `access_token` as `Authorization: Bearer ...`."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
                "token_type": "bearer",
                "expires_in": 43200,
                "user": {
                    "id": "7c1e2d3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f",
                    "email": "ann@example.com",
                    "created_at": "2026-11-23T09:30:00Z",
                },
            }
        }
    )

    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Seconds until the token expires.")
    user: UserOut


# ── Monitoring (Bonus C) ────────────────────────────────────────────────────────
class LatencyOut(BaseModel):
    """End-to-end latency percentiles in milliseconds (null when there is no data)."""

    p50: float | None
    p95: float | None


class TokensOut(BaseModel):
    input: int
    output: int


class CostOut(BaseModel):
    total: float = Field(description="USD over the period.")
    per_question: float = Field(description="USD per question asked.")


class MetricsOut(BaseModel):
    """The caller's question statistics over the last `days` days."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "days": 7,
                "questions": 42,
                "answered": 35,
                "refused": 6,
                "errors": 1,
                "refusal_rate": 0.1429,
                "refusals_by_reason": {"not_in_documents": 5, "off_topic": 1},
                "latency_ms": {"p50": 1240.0, "p95": 2310.5},
                "tokens": {"input": 126000, "output": 12400},
                "cost_usd": {"total": 0.0264, "per_question": 0.00063},
            }
        }
    )

    days: int
    questions: int
    answered: int
    refused: int
    errors: int
    refusal_rate: float
    refusals_by_reason: dict[str, int]
    latency_ms: LatencyOut
    tokens: TokensOut
    cost_usd: CostOut


def error_responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses=` entries so Swagger documents each error status."""
    descriptions = {
        400: "Empty file, unreadable file, or no extractable text",
        401: "Not signed in, or the token is invalid or expired",
        404: "Not found (or not yours)",
        409: "Duplicate document, or email already registered",
        413: "File or document too large",
        415: "Unsupported file type",
        422: "Invalid request data",
        429: "Rate limit exceeded",
        502: "An external service rejected the request",
        503: "An external service is unavailable",
    }
    return {code: {"model": ErrorResponse, "description": descriptions[code]} for code in codes}
