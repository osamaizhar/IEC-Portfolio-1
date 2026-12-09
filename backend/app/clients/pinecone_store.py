"""Pinecone serverless index: one dense index, one namespace per owner.

Why the synchronous SDK in a worker thread:
    Pinecone's synchronous client is its most stable, best-documented surface. Each call
    runs in `asyncio.to_thread`, so it never blocks the event loop, and goes through the
    shared retry/timeout policy. This keeps the async API without depending on the
    newer asyncio client's details.

Namespaces:
    Every owner's vectors live in their own namespace, so a query physically cannot
    return another user's chunks (the basis for Bonus A's isolation).
"""

from __future__ import annotations

import asyncio
import logging
import time
from functools import partial
from typing import Any

from pinecone import Pinecone, ServerlessSpec

from app.clients.base import VectorMatch, VectorRecord
from app.clients.retry import call_external
from app.config import (
    EMBED_DIMENSION,
    PINECONE_CLOUD,
    PINECONE_INDEX_NAME,
    PINECONE_METRIC,
    PINECONE_REGION,
    PINECONE_UPSERT_BATCH,
)

logger = logging.getLogger(__name__)
# How long to wait for a newly created index to become ready (first run only).
_INDEX_READY_TIMEOUT_SECONDS = 120


class PineconeVectorStore:
    """`VectorStore` implementation backed by a Pinecone serverless index."""

    def __init__(self, api_key: str, index_name: str = PINECONE_INDEX_NAME) -> None:
        self._pc = Pinecone(api_key=api_key)
        self._index_name = index_name
        self._index: Any = None  # opened lazily by ensure_index()

    def _ensure_index_sync(self) -> None:
        """Create the index on first run (dimension and metric must match Embed 4)."""
        if not self._pc.has_index(self._index_name):
            logger.info("creating_pinecone_index", extra={"index": self._index_name})
            self._pc.create_index(
                name=self._index_name,
                dimension=EMBED_DIMENSION,
                metric=PINECONE_METRIC,
                spec=ServerlessSpec(cloud=PINECONE_CLOUD, region=PINECONE_REGION),
            )
            deadline = time.monotonic() + _INDEX_READY_TIMEOUT_SECONDS
            while not self._pc.describe_index(self._index_name).status["ready"]:
                if time.monotonic() > deadline:
                    raise TimeoutError("Pinecone index did not become ready in time")
                time.sleep(2)
        self._index = self._pc.Index(self._index_name)

    async def ensure_index(self) -> None:
        """Make sure the index exists and is open (called once at startup)."""
        await call_external("pinecone", lambda: asyncio.to_thread(self._ensure_index_sync))

    def _require_index(self) -> Any:
        """Return the open index, failing loudly if startup did not open it."""
        if self._index is None:
            raise RuntimeError("PineconeVectorStore.ensure_index() was not called")
        return self._index

    async def upsert(self, namespace: str, records: list[VectorRecord]) -> None:
        """Upsert in batches of PINECONE_UPSERT_BATCH (Pinecone's recommended size)."""
        index = self._require_index()
        for start in range(0, len(records), PINECONE_UPSERT_BATCH):
            batch = [
                {"id": r.id, "values": r.values, "metadata": r.metadata}
                for r in records[start : start + PINECONE_UPSERT_BATCH]
            ]
            await call_external(
                "pinecone",
                # partial binds this batch and keeps the call typed (mypy cannot infer a lambda)
                partial(asyncio.to_thread, index.upsert, vectors=batch, namespace=namespace),
            )

    async def query(
        self, namespace: str, vector: list[float], top_k: int, filter: dict[str, Any] | None = None
    ) -> list[VectorMatch]:
        """Nearest neighbours by cosine similarity, best first."""
        index = self._require_index()
        response = await call_external(
            "pinecone",
            lambda: asyncio.to_thread(
                index.query,
                vector=vector,
                top_k=top_k,
                namespace=namespace,
                filter=filter,
                include_metadata=True,
            ),
        )
        return [
            VectorMatch(id=m.id, score=float(m.score), metadata=dict(m.metadata or {}))
            for m in response.matches
        ]

    async def delete_document(self, namespace: str, document_id: str) -> None:
        """Delete all of a document's vectors by metadata filter (supported on serverless)."""
        index = self._require_index()
        await call_external(
            "pinecone",
            lambda: asyncio.to_thread(
                index.delete, filter={"document_id": {"$eq": document_id}}, namespace=namespace
            ),
        )

    async def ping(self) -> None:
        """Cheap liveness check for /health."""
        index = self._require_index()
        await call_external("pinecone", lambda: asyncio.to_thread(index.describe_index_stats))
