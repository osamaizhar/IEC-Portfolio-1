"""Cohere Embed 4: text and images into one 1536-dimension vector space.

Why Embed 4:
    Strong retrieval quality, 100+ languages (questions in Urdu or Arabic match English
    chunks), and multimodal input, so a chart image and a text question can be compared.

How:
    - Documents use input_type "search_document", questions "search_query": the model
      encodes the two sides differently, and mixing them up hurts retrieval.
    - Texts go in batches of 96 (the API maximum), up to EMBED_CONCURRENCY at once.
    - An image is sent together with its text description as one input, producing a
      single vector that captures both.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import cohere

from app.clients.base import ImageInput
from app.clients.retry import call_external
from app.config import (
    EMBED_BATCH_SIZE,
    EMBED_CONCURRENCY,
    EMBED_DIMENSION,
    EMBED_IMAGE_BATCH_SIZE,
    EMBED_MODEL,
)


def _float_vectors(response: Any) -> list[list[float]]:
    """Read float vectors from an embed response.

    The SDK names the field `float_` (because `float` is a Python builtin); the JSON
    key is "float". Both are checked so an SDK rename cannot silently break us.
    """
    embeddings = response.embeddings
    vectors = getattr(embeddings, "float_", None) or getattr(embeddings, "float", None)
    if not vectors:
        raise ValueError("Cohere response contained no float embeddings")
    return [list(v) for v in vectors]


class CohereEmbedder:
    """`Embedder` implementation backed by Cohere's async v2 client."""

    def __init__(self, api_key: str) -> None:
        self._client = cohere.AsyncClientV2(api_key=api_key)
        # Shared limit on concurrent embed calls across all requests in this process.
        self._semaphore = asyncio.Semaphore(EMBED_CONCURRENCY)

    async def _embed(self, **kwargs: Any) -> list[list[float]]:
        """One embed call with the shared retry policy and concurrency limit."""
        async with self._semaphore:
            response = await call_external(
                "cohere",
                lambda: self._client.embed(
                    model=EMBED_MODEL,
                    embedding_types=["float"],
                    output_dimension=EMBED_DIMENSION,
                    **kwargs,
                ),
            )
        return _float_vectors(response)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed chunk texts in parallel batches, preserving input order."""
        batches = [texts[i : i + EMBED_BATCH_SIZE] for i in range(0, len(texts), EMBED_BATCH_SIZE)]
        results = await asyncio.gather(
            *(self._embed(texts=batch, input_type="search_document") for batch in batches)
        )
        return [vector for batch in results for vector in batch]

    async def embed_images(self, items: list[tuple[ImageInput, str]]) -> list[list[float]]:
        """Embed each (image, description) pair as one mixed text+image input."""

        def to_input(image: ImageInput, description: str) -> dict[str, Any]:
            data_uri = f"data:{image.mime};base64,{base64.b64encode(image.data).decode()}"
            return {
                "content": [
                    {"type": "text", "text": description},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ]
            }

        inputs = [to_input(image, text) for image, text in items]
        batches = [
            inputs[i : i + EMBED_IMAGE_BATCH_SIZE]
            for i in range(0, len(inputs), EMBED_IMAGE_BATCH_SIZE)
        ]
        results = await asyncio.gather(
            *(self._embed(inputs=batch, input_type="search_document") for batch in batches)
        )
        return [vector for batch in results for vector in batch]

    async def embed_query(self, text: str) -> list[float]:
        """Embed one question for search."""
        vectors = await self._embed(texts=[text], input_type="search_query")
        return vectors[0]
