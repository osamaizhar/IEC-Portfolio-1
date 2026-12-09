"""In-memory fakes for every external service, used by unit and API tests.

They implement the same interfaces as the real clients (see app/clients/base.py), so
tests exercise the real pipeline and routes without network calls, keys or cost.
Vectors are a deterministic bag of words (each word hashed to one dimension), so the
cosine similarity of a question and a chunk grows with the words they share. That makes
retrieval tests meaningful: a question about the text ranks it first, and a question
with no shared words scores 0 and is refused by the relevance gate.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import AsyncGenerator
from typing import Any

from app.clients.base import ImageInput, TokenUsage, VectorMatch, VectorRecord
from app.config import EMBED_DIMENSION, LLM_MODEL
from app.errors import UpstreamUnavailableError


def fake_vector(text: str) -> list[float]:
    """Unit-length bag-of-words vector: word counts hashed into EMBED_DIMENSION slots."""
    vector = [0.0] * EMBED_DIMENSION
    for word in re.findall(r"\w+", text.lower()):
        vector[int(hashlib.sha256(word.encode()).hexdigest()[:8], 16) % EMBED_DIMENSION] += 1.0
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector] if norm else vector


def _cosine(a: list[float], b: list[float]) -> float:
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / norm if norm else 0.0


class FakeEmbedder:
    """Records calls; can be told to fail to test rollback and 503 handling."""

    def __init__(self) -> None:
        self.document_calls: list[list[str]] = []
        self.image_calls: list[list[tuple[ImageInput, str]]] = []
        self.query_calls: list[str] = []
        self.fail = False

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if self.fail:
            raise UpstreamUnavailableError("The cohere service is unavailable right now.")
        self.document_calls.append(texts)
        return [fake_vector(t) for t in texts]

    async def embed_images(self, items: list[tuple[ImageInput, str]]) -> list[list[float]]:
        if self.fail:
            raise UpstreamUnavailableError("The cohere service is unavailable right now.")
        self.image_calls.append(items)
        return [fake_vector(text) for _, text in items]

    async def embed_query(self, text: str) -> list[float]:
        if self.fail:
            raise UpstreamUnavailableError("The cohere service is unavailable right now.")
        self.query_calls.append(text)
        return fake_vector(text)


class FakeVectorStore:
    """A dict of namespaces → {id: VectorRecord}; query ranks by cosine similarity."""

    def __init__(self) -> None:
        self.namespaces: dict[str, dict[str, VectorRecord]] = {}
        self.last_filter: dict[str, Any] | None = None

    async def upsert(self, namespace: str, records: list[VectorRecord]) -> None:
        self.namespaces.setdefault(namespace, {}).update({r.id: r for r in records})

    async def query(
        self, namespace: str, vector: list[float], top_k: int, filter: dict[str, Any] | None = None
    ) -> list[VectorMatch]:
        self.last_filter = filter
        records = list(self.namespaces.get(namespace, {}).values())
        if filter and "document_id" in filter:
            allowed = set(filter["document_id"]["$in"])
            records = [r for r in records if r.metadata.get("document_id") in allowed]
        scored = sorted(
            (VectorMatch(r.id, _cosine(vector, r.values), r.metadata) for r in records),
            key=lambda m: m.score,
            reverse=True,
        )
        return scored[:top_k]

    async def delete_document(self, namespace: str, document_id: str) -> None:
        records = self.namespaces.get(namespace, {})
        for record_id in [
            i for i, r in records.items() if r.metadata.get("document_id") == document_id
        ]:
            del records[record_id]

    def ids_for(self, document_id: str) -> list[str]:
        """Test helper: every stored vector id of one document."""
        return [
            record_id
            for records in self.namespaces.values()
            for record_id, record in records.items()
            if record.metadata.get("document_id") == document_id
        ]


class FakeVision:
    """Returns a fixed description; counts calls."""

    def __init__(
        self, description: str = "Bar chart titled Revenue by quarter; Q3 is highest at 1.2M."
    ) -> None:
        self.description = description
        self.calls = 0

    async def describe(self, image: ImageInput, *, is_page_render: bool) -> str:
        self.calls += 1
        return self.description


class FakeGuard:
    """Returns a fixed injection score; records every text it saw.

    `flag_marker`: any text containing it scores 0.99 (an "attack"), to test the
    upload scan. `fail`: raise like the real client does when Groq is down.
    """

    def __init__(self, score: float = 0.01) -> None:
        self.score = score
        self.calls: list[str] = []
        self.flag_marker: str | None = None
        self.fail = False

    async def injection_score(self, text: str) -> float:
        if self.fail:
            raise UpstreamUnavailableError("The groq service is unavailable right now.")
        self.calls.append(text)
        if self.flag_marker is not None and self.flag_marker in text:
            return 0.99
        return self.score


class FakeAnswerModel:
    """Streams a fixed answer in small pieces, like a real token stream.

    Attributes tests can set or read:
        answer: the text to stream ("{canary}" is replaced with the prompt's canary,
            to simulate a system-prompt leak).
        piece_size: characters per streamed piece.
        fail_after: fail after this many pieces (None = never), raising what the real
            client raises when the Groq connection drops: UpstreamUnavailableError.
        calls / last_system / last_user: what the model was asked.
        pieces_sent / closed: how far the stream got and whether it was closed.
    """

    def __init__(self, answer: str = "Staff get 10 days of sick leave a year [1].") -> None:
        self.answer = answer
        self.piece_size = 5
        self.fail_after: int | None = None
        self.calls = 0
        self.last_system = ""
        self.last_user = ""
        self.pieces_sent = 0
        self.closed = False
        self.input_tokens = 1000

    async def stream_answer(
        self, system: str, user: str, usage: TokenUsage | None = None
    ) -> AsyncGenerator[str, None]:
        self.calls += 1
        if usage is not None:  # like Groq: a fixed prompt size, one token per 4 chars
            usage.model = LLM_MODEL
            usage.input_tokens = self.input_tokens
            usage.output_tokens = max(1, len(self.answer) // 4)
        self.last_system, self.last_user = system, user
        canary = re.search(r"CANARY-[0-9a-f]+", system)
        text = self.answer.replace("{canary}", canary.group(0) if canary else "")
        try:
            for i in range(0, len(text), self.piece_size):
                if self.fail_after is not None and self.pieces_sent >= self.fail_after:
                    raise UpstreamUnavailableError(
                        "The groq service stopped responding.", {"service": "groq"}
                    )
                self.pieces_sent += 1
                yield text[i : i + self.piece_size]
        finally:
            self.closed = True  # mirrors the real client closing the Groq stream
