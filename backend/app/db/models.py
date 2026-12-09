"""Database tables (SQLAlchemy 2.0 ORM).

Why Postgres holds the text:
    Neon Postgres is the source of truth for documents and chunk text; Pinecone holds
    only vectors and filter metadata. Retrieval always re-reads chunks from here and
    keeps only those whose document is `ready`, so a deleted document can never reach
    an answer even if Pinecone still returns its vector for a moment.

Types are portable (Uuid, LargeBinary, JSON) so the same models run on SQLite in tests.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _now() -> datetime:
    """Timezone-aware UTC timestamp for created_at columns."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Base class for all tables."""


class DocumentStatus(StrEnum):
    """Lifecycle of a document. Only `ready` documents are ever searched."""

    PROCESSING = "processing"
    READY = "ready"
    DELETING = "deleting"
    FAILED = "failed"


class Modality(StrEnum):
    """Whether a chunk came from text or from an image (figure, chart, scanned page)."""

    TEXT = "text"
    IMAGE = "image"


class Document(Base):
    """One uploaded file."""

    __tablename__ = "documents"
    # The database itself rejects a second copy of the same bytes for the same owner,
    # so two identical uploads arriving at the same moment still produce one row.
    __table_args__ = (UniqueConstraint("owner_id", "sha256", name="uq_documents_owner_sha256"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    file_name: Mapped[str] = mapped_column(String(255))
    file_type: Mapped[str] = mapped_column(String(8))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    image_count: Mapped[int] = mapped_column(Integer, default=0)
    # Chunks that look like hidden instructions (Bonus F); kept for audit, never retrieved.
    flagged_chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[DocumentStatus] = mapped_column(
        Enum(DocumentStatus, native_enum=False, length=16), default=DocumentStatus.PROCESSING
    )
    # Notes shown to the user: skipped pages/slides/sheets and non-fatal warnings.
    notes: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    chunks: Mapped[list[Chunk]] = relationship(
        back_populates="document", cascade="all, delete-orphan", passive_deletes=True
    )


class Chunk(Base):
    """One retrievable piece of a document (text or an image description)."""

    __tablename__ = "chunks"

    # Same id as the Pinecone vector: "<document_id>:<chunk_index padded to 5 digits>".
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    section: Mapped[str] = mapped_column(String(512), default="")
    page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    location_label: Mapped[str] = mapped_column(String(255), default="")
    modality: Mapped[Modality] = mapped_column(
        Enum(Modality, native_enum=False, length=8), default=Modality.TEXT
    )
    token_count: Mapped[int] = mapped_column(Integer)
    # True when Prompt Guard scored the text as an injection attempt at upload (Bonus F).
    # Flagged chunks have no vector and retrieval also filters them out in Postgres.
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)

    document: Mapped[Document] = relationship(back_populates="chunks")
    image: Mapped[ChunkImage | None] = relationship(
        back_populates="chunk", cascade="all, delete-orphan", passive_deletes=True
    )


class ChunkImage(Base):
    """The stored image (WebP, max 1024 px) behind an image chunk, for the evidence panel.

    Kept in Postgres because the corpus is small; at scale it would move to object storage.
    """

    __tablename__ = "chunk_images"

    chunk_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("chunks.id", ondelete="CASCADE"), primary_key=True
    )
    data: Mapped[bytes] = mapped_column(LargeBinary)
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))

    chunk: Mapped[Chunk] = relationship(back_populates="image")


class User(Base):
    """An account (Bonus A). The user's id is the `owner_id` of their documents."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # Stored trimmed and lower-cased, so "Ann@X.com" and "ann@x.com" are one account.
    email: Mapped[str] = mapped_column(String(254), unique=True)
    # Argon2id hash (pwdlib); the password itself is never stored or logged.
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class QueryLog(Base):
    """One row per question asked (Bonus C), for latency, cost and refusal metrics.

    The question text is deliberately not stored: metrics need numbers, not content.
    """

    __tablename__ = "query_logs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    request_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    endpoint: Mapped[str] = mapped_column(String(16))  # "ask" or "ask_stream"
    # "answered", "refused", "error" or "cancelled" (the client went away mid-stream).
    outcome: Mapped[str] = mapped_column(String(16))
    refusal_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer)
    guard_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retrieval_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    generation_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chunks_retrieved: Mapped[int] = mapped_column(Integer, default=0)
    citations: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
