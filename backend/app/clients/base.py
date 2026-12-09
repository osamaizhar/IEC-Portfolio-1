"""Interfaces (Protocols) for every external service, plus shared value types.

Why:
    Business code depends on these small interfaces, not on vendor SDKs. Production
    wires in the Cohere / Pinecone / Groq implementations; tests wire in in-memory
    fakes with the same methods, so tests run offline, fast and deterministic.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ImageInput:
    """An image to embed or describe. `data` is image bytes in a format the APIs accept."""

    data: bytes
    mime: str


@dataclass(frozen=True)
class VectorRecord:
    """One vector to store: id, values and the metadata used for filtering and display."""

    id: str
    values: list[float]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class TokenUsage:
    """Tokens one LLM call used, filled in by the model client as the stream ends.

    The caller creates one per request and passes it in, so concurrent requests on a
    shared client never mix their counts.
    """

    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class VectorMatch:
    """One search hit: the chunk id and its cosine similarity (higher = closer)."""

    id: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)


class Embedder(Protocol):
    """Turns text and images into vectors in one shared space (Cohere Embed 4)."""

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed chunk texts for storage (input type `search_document`)."""
        ...

    async def embed_images(self, items: list[tuple[ImageInput, str]]) -> list[list[float]]:
        """Embed each image together with its text description as one vector."""
        ...

    async def embed_query(self, text: str) -> list[float]:
        """Embed a user question (input type `search_query`)."""
        ...


class VectorStore(Protocol):
    """Stores and searches vectors, one namespace per owner (Pinecone)."""

    async def upsert(self, namespace: str, records: list[VectorRecord]) -> None:
        """Insert or overwrite vectors (ids are deterministic, so re-runs never duplicate)."""
        ...

    async def query(
        self, namespace: str, vector: list[float], top_k: int, filter: dict[str, Any] | None = None
    ) -> list[VectorMatch]:
        """Return the `top_k` closest vectors, best first."""
        ...

    async def delete_document(self, namespace: str, document_id: str) -> None:
        """Delete every vector that belongs to one document."""
        ...


class VisionDescriber(Protocol):
    """Describes a figure or transcribes a scanned page (Groq vision model)."""

    async def describe(self, image: ImageInput, *, is_page_render: bool) -> str:
        """Return a plain-text description, or the transcription for a scanned page."""
        ...


class InjectionGuard(Protocol):
    """Scores text for prompt injection / jailbreak attempts (Prompt Guard 2)."""

    async def injection_score(self, text: str) -> float:
        """Probability (0 to 1) that the text is an attack."""
        ...


class AnswerModel(Protocol):
    """Streams the answer text from the LLM (gpt-oss-120b on Groq)."""

    def stream_answer(
        self, system: str, user: str, usage: TokenUsage | None = None
    ) -> AsyncGenerator[str, None]:
        """Yield answer text pieces as the model writes them; fill `usage` at the end.

        A generator (not just an iterator) so callers can close it early, which must
        cancel the upstream request.
        """
        ...
