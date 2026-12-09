"""Document lifecycle: ingest (upload), list, get and delete.

Ingest flow (returns only when the document is fully searchable):
    validate → hash + dedupe → create row (processing) → extract (worker thread)
    → describe images (vision, parallel) → chunk → embed → upsert vectors
    → insert chunk rows → mark ready.
Every chunk is also scanned for hidden instructions (Bonus F, in parallel with
embedding); flagged chunks are stored for audit but get no vector and are never used.
Any failure after the row exists rolls back both stores (vectors deleted by filter,
row deleted with its chunks), so a half-ingested document can never be retrieved.

Delete flow: mark `deleting` (retrieval ignores it at once) → delete vectors → delete row.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import tracing
from app.clients.base import (
    Embedder,
    ImageInput,
    InjectionGuard,
    VectorRecord,
    VectorStore,
    VisionDescriber,
)
from app.config import MIN_UNIT_TEXT_CHARS, VISION_CONCURRENCY, VISION_MODEL
from app.db.models import Chunk, ChunkImage, Document, DocumentStatus, Modality
from app.errors import (
    AppError,
    DocumentNotFoundError,
    DocumentTooLargeError,
    DuplicateDocumentError,
    NoExtractableTextError,
    UnreadableFileError,
)
from app.guardrails import injection_flags
from app.ingestion.chunking import ChunkDraft, count_tokens
from app.ingestion.chunking import chunk_document as make_chunks
from app.ingestion.extract import extract
from app.ingestion.images import PreparedImage, prepare_images
from app.ingestion.types import ExtractionError, ExtractionLimitError, ExtractionResult, FileType
from app.ingestion.validate import detect_file_type

logger = logging.getLogger(__name__)
_WEBP = "image/webp"


# Turns an extraction result into text chunks: (result, file name) -> drafts.
Chunker = Callable[[ExtractionResult, str], list[ChunkDraft]]


@dataclass
class IngestionServices:
    """External services the pipeline needs (real clients in production, fakes in tests).

    `guard` scans chunk text for hidden instructions at upload (Bonus F).
    `chunker` is the production structure-aware chunker; the evaluation injects other
    strategies (fixed-size, other sizes) to compare them on the same pipeline.
    """

    embedder: Embedder
    vector_store: VectorStore
    vision: VisionDescriber
    guard: InjectionGuard
    chunker: Chunker = make_chunks


@dataclass
class IngestOutcome:
    """What the upload endpoint returns besides the document row."""

    document: Document
    skipped_units: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def chunk_id(document_id: uuid.UUID, index: int) -> str:
    """Deterministic id shared by the Pinecone vector and the Postgres row."""
    return f"{document_id}:{index:05d}"


def namespace_for(owner_id: uuid.UUID) -> str:
    """Each owner's vectors live in their own Pinecone namespace."""
    return str(owner_id)


async def _describe_images(vision: VisionDescriber, images: list[PreparedImage]) -> list[str]:
    """Describe all images in parallel (at most VISION_CONCURRENCY at once), in order."""
    semaphore = asyncio.Semaphore(VISION_CONCURRENCY)

    async def one(image: PreparedImage) -> str:
        async with semaphore:
            return await vision.describe(
                ImageInput(image.webp, _WEBP), is_page_render=image.is_page_render
            )

    return list(await asyncio.gather(*(one(image) for image in images)))


def _image_draft(
    result: ExtractionResult, image: PreparedImage, description: str, n: int
) -> ChunkDraft:
    """A chunk for one image: its description is the text, its unit gives the location."""
    unit = result.text_units[image.unit_index]
    kind = "Scanned page" if image.is_page_render else "Figure"
    label = f"{unit.location_label}, {kind.lower()}" if unit.location_label else f"{kind} {n}"
    return ChunkDraft(
        text=description,
        embed_text=description,  # the image itself carries the visual content
        section="",
        location_label=label,
        page_start=unit.page,
        page_end=unit.page,
        token_count=count_tokens(description),
    )


async def ingest_document(
    session: AsyncSession,
    services: IngestionServices,
    owner_id: uuid.UUID,
    file_name: str,
    data: bytes,
    span: tracing.Span = tracing.NOOP,
) -> IngestOutcome:
    """Validate, process and store one upload. See the module docstring for the flow.

    `span` is the upload's Langfuse trace; each step below becomes a child of it.
    """
    file_type = detect_file_type(data, file_name)
    digest = hashlib.sha256(data).hexdigest()

    existing = await session.scalar(
        select(Document).where(Document.owner_id == owner_id, Document.sha256 == digest)
    )
    if existing is not None:
        raise DuplicateDocumentError(
            f"This file was already uploaded as {existing.file_name}.",
            {"existing_document_id": str(existing.id)},
        )

    document = Document(
        owner_id=owner_id,
        file_name=file_name,
        file_type=file_type.value,
        size_bytes=len(data),
        sha256=digest,
        status=DocumentStatus.PROCESSING,
    )
    session.add(document)
    try:
        await session.commit()
    except IntegrityError as exc:  # an identical upload won the race a moment ago
        await session.rollback()
        raise DuplicateDocumentError("This file was just uploaded by another request.") from exc

    namespace = namespace_for(owner_id)
    document_id = document.id  # read now: attributes expire after a rollback
    try:
        outcome = await _process(session, services, document, data, namespace, span)
    except BaseException:
        # Undo everything for this document, then re-raise the original error.
        # `shield` lets the cleanup finish even if the client disconnected mid-upload.
        await asyncio.shield(_rollback(session, services, document_id, namespace))
        raise
    return outcome


async def _process(
    session: AsyncSession,
    services: IngestionServices,
    document: Document,
    data: bytes,
    namespace: str,
    span: tracing.Span = tracing.NOOP,
) -> IngestOutcome:
    """Steps after the row exists: extract, describe, chunk, embed, store, mark ready."""
    try:
        with span.step("extract", metadata={"file_type": document.file_type}) as step:
            # Parsing is CPU-heavy: a worker thread keeps other requests responsive.
            result = await asyncio.to_thread(
                extract, data, FileType(document.file_type), document.file_name
            )
            step.update(
                metadata={
                    "pages": result.page_count,
                    "text_units": len(result.text_units),
                    "tables": len(result.table_units),
                    "skipped_units": len(result.skipped_units),
                }
            )
    except ExtractionLimitError as exc:
        raise DocumentTooLargeError(exc.message) from exc
    except ExtractionError as exc:
        raise UnreadableFileError(exc.message) from exc

    images, image_warnings = await asyncio.to_thread(prepare_images, result)
    descriptions: list[str] = []
    if images:
        with span.step("vision", metadata={"images": len(images), "model": VISION_MODEL}):
            descriptions = await _describe_images(services.vision, images)

    with span.step("chunk") as step:
        text_drafts = services.chunker(result, document.file_name)
        step.update(metadata={"text_chunks": len(text_drafts)})
    image_drafts = [
        _image_draft(result, image, description, n)
        for n, (image, description) in enumerate(zip(images, descriptions, strict=True), start=1)
        if len(description) >= MIN_UNIT_TEXT_CHARS  # the vision model found nothing readable
    ]
    kept_images = [
        image
        for image, description in zip(images, descriptions, strict=True)
        if len(description) >= MIN_UNIT_TEXT_CHARS
    ]
    if not text_drafts and not image_drafts:
        raise NoExtractableTextError(
            "No text could be found in this file. If it is a scan, the page images could "
            "not be read either."
        )

    drafts = text_drafts + image_drafts
    # Scan for hidden instructions and embed text and image chunks, all in parallel;
    # text and images land in the same vector space.
    flags, text_vectors, image_vectors = await asyncio.gather(
        span.traced(
            "guard_scan",
            injection_flags(services.guard, [d.text for d in drafts]),
            as_type="guardrail",
            chunks=len(drafts),
        ),
        span.traced(
            "embed_text",
            services.embedder.embed_documents([d.embed_text for d in text_drafts]),
            as_type="embedding",
            chunks=len(text_drafts),
        )
        if text_drafts
        else _no_vectors(),
        span.traced(
            "embed_images",
            services.embedder.embed_images(
                [
                    (ImageInput(img.webp, _WEBP), d.text)
                    for img, d in zip(kept_images, image_drafts, strict=True)
                ]
            ),
            as_type="embedding",
            images=len(image_drafts),
        )
        if image_drafts
        else _no_vectors(),
    )

    vectors = text_vectors + image_vectors
    modalities = [Modality.TEXT] * len(text_drafts) + [Modality.IMAGE] * len(image_drafts)
    # Flagged chunks get no vector, so search can never return them.
    records = [
        VectorRecord(
            id=chunk_id(document.id, i),
            values=vector,
            metadata={
                "document_id": str(document.id),
                "file_name": document.file_name,
                "file_type": document.file_type,
                "chunk_index": i,
                "section": draft.section,
                "location_label": draft.location_label,
                "modality": modality.value,
                # Pinecone metadata cannot hold null; -1 means "no page".
                "page_start": draft.page_start if draft.page_start is not None else -1,
                "page_end": draft.page_end if draft.page_end is not None else -1,
            },
        )
        for i, (draft, vector, modality) in enumerate(zip(drafts, vectors, modalities, strict=True))
        if not flags[i]
    ]
    if records:
        with span.step("upsert", metadata={"vectors": len(records)}):
            await services.vector_store.upsert(namespace, records)

    for i, (draft, modality) in enumerate(zip(drafts, modalities, strict=True)):
        chunk = Chunk(
            id=chunk_id(document.id, i),
            document_id=document.id,
            chunk_index=i,
            text=draft.text,
            section=draft.section,
            page_start=draft.page_start,
            page_end=draft.page_end,
            location_label=draft.location_label,
            modality=modality,
            token_count=draft.token_count,
            flagged=flags[i],
        )
        session.add(chunk)
    for offset, image in enumerate(kept_images):
        session.add(
            ChunkImage(
                chunk_id=chunk_id(document.id, len(text_drafts) + offset),
                data=image.webp,
                width=image.width,
                height=image.height,
                sha256=image.sha256,
            )
        )

    flagged_warnings = [
        f"{draft.location_label or f'Chunk {i + 1}'}: looks like hidden instructions; "
        "excluded from answers."
        for i, draft in enumerate(drafts)
        if flags[i]
    ]
    warnings = result.warnings + image_warnings + flagged_warnings
    document.page_count = result.page_count
    document.chunk_count = len(drafts)
    document.image_count = len(image_drafts)
    document.flagged_chunk_count = sum(flags)
    document.notes = {"skipped_units": result.skipped_units, "warnings": warnings}
    document.status = DocumentStatus.READY
    await session.commit()
    logger.info(
        "document_ingested",
        extra={
            "document_id": str(document.id),
            "chunks": len(drafts),
            "images": len(image_drafts),
            "flagged": sum(flags),
        },
    )
    return IngestOutcome(document, result.skipped_units, warnings)


async def _no_vectors() -> list[list[float]]:
    """Placeholder coroutine when there is nothing to embed."""
    return []


async def _rollback(
    session: AsyncSession, services: IngestionServices, document_id: uuid.UUID, namespace: str
) -> None:
    """Remove every trace of a failed upload from both stores (best effort, logged)."""
    await session.rollback()
    try:
        await services.vector_store.delete_document(namespace, str(document_id))
    except AppError:
        logger.warning("rollback_vector_delete_failed", extra={"document_id": str(document_id)})
    row = await session.get(Document, document_id)
    if row is not None:
        await session.delete(row)
        await session.commit()


# ── Read and delete ────────────────────────────────────────────────────────────
async def list_documents(session: AsyncSession, owner_id: uuid.UUID) -> list[Document]:
    """The owner's documents, newest first (all statuses, so the UI can show progress)."""
    rows = await session.scalars(
        select(Document).where(Document.owner_id == owner_id).order_by(Document.created_at.desc())
    )
    return list(rows)


async def get_document(
    session: AsyncSession, owner_id: uuid.UUID, document_id: uuid.UUID
) -> Document:
    """One document, or 404 when it does not exist or belongs to someone else."""
    document = await session.get(Document, document_id)
    if document is None or document.owner_id != owner_id:
        raise DocumentNotFoundError("Document not found.")
    return document


async def delete_document(
    session: AsyncSession, services: IngestionServices, owner_id: uuid.UUID, document_id: uuid.UUID
) -> None:
    """Delete a document's vectors and rows. Retrieval ignores it from the first step."""
    document = await get_document(session, owner_id, document_id)
    document.status = DocumentStatus.DELETING
    await session.commit()
    await services.vector_store.delete_document(namespace_for(owner_id), str(document_id))
    await session.delete(document)
    await session.commit()
