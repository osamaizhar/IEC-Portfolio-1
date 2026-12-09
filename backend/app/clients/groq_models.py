"""Groq-hosted models: vision descriptions, the injection guard, and the answer stream.

One async Groq client is shared by three small classes, one per job, each matching an
interface in `clients/base.py` so tests can swap in fakes.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncGenerator

import anyio
from groq import AsyncGroq

from app.clients.base import ImageInput, TokenUsage
from app.clients.retry import call_external, is_transient
from app.config import (
    EXTERNAL_TIMEOUT_SECONDS,
    GUARD_MODEL,
    LLM_MAX_TOKENS,
    LLM_MODEL,
    LLM_TEMPERATURE,
    VISION_MAX_TOKENS,
    VISION_MODEL,
)
from app.errors import UpstreamRequestError, UpstreamUnavailableError

logger = logging.getLogger(__name__)

# Instructions for the vision model. "Only what is visible" keeps it from inventing
# numbers; transcribing scanned pages verbatim keeps citations faithful.
_DESCRIBE_PROMPT = (
    "Describe this image from a document so it can be found by search and quoted in "
    "answers. State its type (chart, table, diagram, photo, screenshot), its title, every "
    "label, axis, legend entry and readable number, and the main takeaway. Describe only "
    "what is visible; never guess values you cannot read. Plain text, no preamble."
)
_TRANSCRIBE_PROMPT = (
    "This is a scanned document page. Transcribe all readable text exactly, in reading "
    "order. Write tables as Markdown tables and headings with #. Do not summarise or add "
    "anything that is not on the page. Plain text, no preamble."
)


def make_groq_client(api_key: str) -> AsyncGroq:
    """One shared client. SDK retries are off because our policy in retry.py applies."""
    return AsyncGroq(api_key=api_key, timeout=EXTERNAL_TIMEOUT_SECONDS, max_retries=0)


class GroqVisionDescriber:
    """`VisionDescriber`: Qwen 3.8 27B describes figures and transcribes scanned pages."""

    def __init__(self, client: AsyncGroq) -> None:
        self._client = client

    async def describe(self, image: ImageInput, *, is_page_render: bool) -> str:
        """Return the description (or transcription) as plain text."""
        data_uri = f"data:{image.mime};base64,{base64.b64encode(image.data).decode()}"
        prompt = _TRANSCRIBE_PROMPT if is_page_render else _DESCRIBE_PROMPT
        response = await call_external(
            "groq",
            lambda: self._client.chat.completions.create(
                model=VISION_MODEL,
                max_tokens=VISION_MAX_TOKENS,
                temperature=0.0,  # descriptions should be repeatable, not creative
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_uri}},
                        ],
                    }
                ],
            ),
        )
        return (response.choices[0].message.content or "").strip()


class GroqInjectionGuard:
    """`InjectionGuard`: Llama Prompt Guard 2 (86M), a classifier for prompt attacks.

    The model's reply is its attack probability as text (e.g. "0.9993"); this is checked
    on the first live run (notebook 04) and the parser fails loudly if it ever changes.
    """

    def __init__(self, client: AsyncGroq) -> None:
        self._client = client

    async def injection_score(self, text: str) -> float:
        """Probability (0 to 1) that `text` is a prompt injection or jailbreak."""
        response = await call_external(
            "groq",
            lambda: self._client.chat.completions.create(
                model=GUARD_MODEL, messages=[{"role": "user", "content": text}]
            ),
        )
        raw = (response.choices[0].message.content or "").strip()
        try:
            return float(raw)
        except ValueError as exc:
            # Never guess a score: an unexpected format is a bug we must see.
            raise RuntimeError(f"Unexpected Prompt Guard output format: {raw[:40]!r}") from exc


class GroqAnswerModel:
    """`AnswerModel`: gpt-oss-120b streaming the answer text.

    Reasoning is turned off in the output (`include_reasoning=False`) and kept short
    (`reasoning_effort="low"`), so the first words reach the user quickly.
    """

    def __init__(self, client: AsyncGroq, model: str = LLM_MODEL) -> None:
        # `model` is gpt-oss-120b in production; the evaluation's config E passes
        # the Qwen model to confirm the LLM choice with numbers.
        self._client = client
        self._model = model

    async def stream_answer(
        self, system: str, user: str, usage: TokenUsage | None = None
    ) -> AsyncGenerator[str, None]:
        """Yield answer text pieces as Groq streams them; record token usage at the end."""
        if usage is not None:
            usage.model = self._model
        stream = await call_external(
            "groq",
            lambda: self._client.chat.completions.create(
                model=self._model,
                temperature=LLM_TEMPERATURE,
                max_tokens=LLM_MAX_TOKENS,
                stream=True,
                include_reasoning=False,
                reasoning_effort="low",
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            ),
        )
        try:
            async for event in stream:
                # Groq sends usage once, on the last chunk (as `usage` and `x_groq.usage`;
                # checked on a live call). Output tokens include hidden reasoning tokens.
                counts = event.usage or (event.x_groq.usage if event.x_groq else None)
                if counts is not None and usage is not None:
                    usage.input_tokens = counts.prompt_tokens
                    usage.output_tokens = counts.completion_tokens
                delta = event.choices[0].delta.content if event.choices else None
                if delta:
                    yield delta
        except Exception as exc:
            # call_external covers opening the stream only; a failure while reading it
            # (connection dropped, error event) is mapped here to the same API errors,
            # so POST /ask answers 503/502 instead of a generic 500.
            if is_transient(exc):
                raise UpstreamUnavailableError(
                    "The groq service stopped responding.", {"service": "groq"}
                ) from exc
            raise UpstreamRequestError(
                "The groq service rejected the request.", {"service": "groq"}
            ) from exc
        finally:
            # Runs when the answer ends, when we stop early (refusal value, leak) and
            # when the client disconnects: closing the stream cancels the Groq request.
            # Shielded because sse-starlette cancels through an anyio cancel scope, which
            # would otherwise cancel this await too and leave the Groq request running.
            with anyio.CancelScope(shield=True):
                await stream.close()
