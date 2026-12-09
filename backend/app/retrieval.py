"""Retrieval: find the chunks most similar to a question, from ready documents only.

Flow:
    embed the question (input type `search_query`) → search the owner's Pinecone
    namespace for the RETRIEVAL_TOP_K nearest vectors (cosine) → load those chunks
    from Postgres, keeping only chunks whose document is `ready` and owned by the
    caller → keep the best CONTEXT_CHUNKS.

Why the Postgres re-read (the "ready filter"):
    Pinecone is eventually consistent and deletion happens in two steps, so a vector
    can briefly outlive its document. Postgres is the source of truth: a chunk whose
    document is processing, deleting or gone is never returned, so deleted text can
    never reach an answer. We fetch 8 so that dropping such chunks still leaves 5.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.base import Embedder, VectorStore
from app.config import CONTEXT_CHUNKS, RETRIEVAL_TOP_K
from app.db.models import Chunk, Document, DocumentStatus
from app.errors import DocumentNotFoundError
from app.ingestion.pipeline import namespace_for


@dataclass(frozen=True)
class RetrievedChunk:
    """One chunk sent to the LLM, with everything needed to cite and display it."""

    chunk_id: str
    document_id: uuid.UUID
    file_name: str
    file_type: str
    text: str
    section: str
    location_label: str
    page_start: int | None
    page_end: int | None
    modality: str
    similarity: float


async def count_ready_documents(
    session: AsyncSession, owner_id: uuid.UUID, document_ids: list[uuid.UUID] | None = None
) -> int:
    """How many searchable documents the caller has (optionally within `document_ids`).

    Raises:
        DocumentNotFoundError: some requested ids are not the caller's ready documents
            (404, not 403, so other owners' ids cannot be probed).
    """
    query = select(Document.id).where(
        Document.owner_id == owner_id, Document.status == DocumentStatus.READY
    )
    if document_ids is None:
        total = await session.scalar(select(func.count()).select_from(query.subquery()))
        return int(total or 0)
    found = set((await session.scalars(query.where(Document.id.in_(document_ids)))).all())
    missing = [str(i) for i in document_ids if i not in found]
    if missing:
        raise DocumentNotFoundError(
            "Some selected documents were not found.", {"missing_document_ids": missing}
        )
    return len(found)


async def retrieve(
    session: AsyncSession,
    embedder: Embedder,
    vector_store: VectorStore,
    owner_id: uuid.UUID,
    question: str,
    document_ids: list[uuid.UUID] | None = None,
    limit: int = CONTEXT_CHUNKS,
) -> list[RetrievedChunk]:
    """The best `limit` ready chunks for the question, most similar first.

    `limit` is CONTEXT_CHUNKS for answering; POST /search asks for all RETRIEVAL_TOP_K.
    """
    vector = await embedder.embed_query(question)
    pinecone_filter = (
        {"document_id": {"$in": [str(i) for i in document_ids]}} if document_ids else None
    )
    matches = await vector_store.query(
        namespace_for(owner_id), vector, RETRIEVAL_TOP_K, pinecone_filter
    )
    if not matches:
        return []
    scores = {m.id: m.score for m in matches}
    rows = (
        await session.execute(
            select(Chunk, Document)
            .join(Document, Document.id == Chunk.document_id)
            .where(
                Chunk.id.in_(scores),
                Document.owner_id == owner_id,  # defence in depth on top of namespaces
                Document.status == DocumentStatus.READY,  # the ready filter
                Chunk.flagged.is_(False),  # hidden-instruction chunks (Bonus F), defence in depth
            )
        )
    ).all()
    chunks = [
        RetrievedChunk(
            chunk_id=chunk.id,
            document_id=document.id,
            file_name=document.file_name,
            file_type=document.file_type,
            text=chunk.text,
            section=chunk.section,
            location_label=chunk.location_label,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            modality=chunk.modality.value,
            similarity=scores[chunk.id],
        )
        for chunk, document in rows
    ]
    chunks.sort(key=lambda c: c.similarity, reverse=True)
    return chunks[:limit]
