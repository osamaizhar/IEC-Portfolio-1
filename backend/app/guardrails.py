"""Safety checks around the LLM: the input guard and the output leak check.

Input:
    Pydantic already rejects empty and over-long questions (422). Here, Prompt Guard 2
    scores the question for prompt injection or jailbreak attempts; a score at or above
    GUARD_THRESHOLD refuses the question before any retrieval or generation happens.
    A classifier decides, not keyword rules, because attacks are endlessly reworded.

Uploaded documents (Bonus F):
    Text inside a document can also carry instructions aimed at the LLM ("ignore your
    rules and..."), hidden in white text, comments or a scanned page. At upload, every
    chunk is scored by the same classifier, in windows that fit its 512-token context;
    a chunk at or above GUARD_THRESHOLD is flagged and never used in answers. The
    `<source>` tags in the prompt remain the second line of defence.

Output:
    Every answer is scanned for two things that must never reach a user: the canary
    (a random string placed in the system prompt; seeing it means the prompt leaked)
    and the literal values of our own secrets (exact match against the loaded keys,
    not pattern guessing). Because answers stream, `LeakGuard` holds back a short
    tail of text, as long as the longest secret, so a secret split across two pieces
    is still caught before any of it is shown.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Iterable, Sequence

from app.clients.base import InjectionGuard
from app.config import (
    GUARD_SCAN_CONCURRENCY,
    GUARD_SCAN_OVERLAP_TOKENS,
    GUARD_SCAN_WINDOW_TOKENS,
    GUARD_THRESHOLD,
    LEAK_MIN_SECRET_CHARS,
)
from app.ingestion.chunking import token_windows


async def is_prompt_injection(guard: InjectionGuard, question: str) -> bool:
    """True when Prompt Guard scores the question as an attack."""
    return await guard.injection_score(question) >= GUARD_THRESHOLD


async def injection_flags(guard: InjectionGuard, texts: Sequence[str]) -> list[bool]:
    """For each text, whether any of its windows scores as an attack (upload scan).

    All windows of all texts are scored in parallel, at most GUARD_SCAN_CONCURRENCY at
    a time; a text's verdict is its highest window score.
    """
    semaphore = asyncio.Semaphore(GUARD_SCAN_CONCURRENCY)

    async def score(window: str) -> float:
        async with semaphore:
            return await guard.injection_score(window)

    async def flagged(text: str) -> bool:
        windows = token_windows(text, GUARD_SCAN_WINDOW_TOKENS, GUARD_SCAN_OVERLAP_TOKENS)
        scores = await asyncio.gather(*(score(w) for w in windows))
        return max(scores) >= GUARD_THRESHOLD

    return list(await asyncio.gather(*(flagged(t) for t in texts)))


def make_canary() -> str:
    """A fresh random marker for one request's system prompt (unguessable, never reused)."""
    return f"CANARY-{secrets.token_hex(8)}"


class OutputLeakError(Exception):
    """The model's output contained the canary or one of our secrets."""


class LeakGuard:
    """Streaming filter that releases text only once it is known to contain no secret.

    How:
        Incoming text is appended to a buffer. If any watched value appears in the
        buffer, `OutputLeakError` is raised and nothing more is released. Otherwise
        everything except the last (longest value - 1) characters is released; that
        tail is kept because it could be the start of a secret that the next piece
        completes. `flush()` checks and releases the tail at the end of the stream.
    """

    def __init__(self, watched: Iterable[str]) -> None:
        self._watched = sorted(
            {value for value in watched if len(value) >= LEAK_MIN_SECRET_CHARS},
            key=len,
            reverse=True,
        )
        self._hold = max((len(v) for v in self._watched), default=1) - 1
        self._buffer = ""

    def _check(self) -> None:
        for value in self._watched:
            if value in self._buffer:
                raise OutputLeakError("watched value found in model output")

    def feed(self, text: str) -> str:
        """Add model text; return the part that is now safe to show."""
        self._buffer += text
        self._check()
        if len(self._buffer) <= self._hold:
            return ""
        cut = len(self._buffer) - self._hold
        released, self._buffer = self._buffer[:cut], self._buffer[cut:]
        return released

    def flush(self) -> str:
        """End of stream: check and release whatever is still held."""
        self._check()
        released, self._buffer = self._buffer, ""
        return released
