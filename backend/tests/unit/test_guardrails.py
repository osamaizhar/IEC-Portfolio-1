"""Unit tests for app/guardrails.py: the injection guard verdict and the output leak check.

Why these matter:
    The guard decides whether a question is refused as an attack, so the threshold
    boundary must be exact. The leak check is the last line of defence against showing
    the system prompt (canary) or an API key, and it works on a stream, so it must catch
    a secret even when it arrives split across several pieces, before any of it is shown.
"""

from __future__ import annotations

import re

import pytest

from app.config import GUARD_THRESHOLD, LEAK_MIN_SECRET_CHARS
from app.guardrails import LeakGuard, OutputLeakError, is_prompt_injection, make_canary
from tests.fakes import FakeGuard

SECRET = "sk-test-secret-value-0123456789"


# ── Injection guard ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("score", "expected"),
    [(GUARD_THRESHOLD - 0.01, False), (GUARD_THRESHOLD, True), (GUARD_THRESHOLD + 0.01, True)],
)
async def test_is_prompt_injection_threshold(score: float, expected: bool) -> None:
    """A score exactly at the threshold counts as an attack (>=)."""
    guard = FakeGuard(score)
    assert await is_prompt_injection(guard, "What is the leave policy?") is expected
    assert guard.calls == ["What is the leave policy?"]


# ── Canary ──────────────────────────────────────────────────────────────────────
def test_make_canary_format_and_uniqueness() -> None:
    canaries = {make_canary() for _ in range(50)}
    assert len(canaries) == 50  # never reused
    assert all(re.fullmatch(r"CANARY-[0-9a-f]{16}", c) for c in canaries)


# ── LeakGuard ───────────────────────────────────────────────────────────────────
def test_leak_guard_holds_back_tail_and_flush_releases_rest() -> None:
    guard = LeakGuard([SECRET])
    hold = len(SECRET) - 1
    text = "A perfectly normal answer that is long enough to be released in part."
    released = guard.feed(text)
    assert released == text[:-hold]  # the tail could be the start of a secret
    assert guard.flush() == text[-hold:]


def test_leak_guard_releases_everything_across_many_pieces() -> None:
    guard = LeakGuard([SECRET])
    text = "Staff get ten days of sick leave a year, after a six-month probation [1]."
    out = "".join(guard.feed(text[i : i + 4]) for i in range(0, len(text), 4))
    out += guard.flush()
    assert out == text


def test_leak_guard_blocks_secret_split_across_pieces_before_showing_it() -> None:
    """No part of the secret may be released before the leak is detected."""
    guard = LeakGuard([SECRET])
    text = f"Here is the key: {SECRET} enjoy."
    released = ""
    with pytest.raises(OutputLeakError):
        for i in range(0, len(text), 3):
            released += guard.feed(text[i : i + 3])
    # Everything shown is part of the safe text before the secret, never the secret.
    assert "Here is the key: ".startswith(released)


def test_leak_guard_blocks_secret_in_a_single_piece() -> None:
    guard = LeakGuard([SECRET])
    with pytest.raises(OutputLeakError):
        guard.feed(SECRET)


def test_leak_guard_flush_rechecks_held_text() -> None:
    """flush() is the last gate: it re-checks the held tail before releasing it.

    Through the public API every feed() already checks, so the held tail can only hold
    a secret if state was altered; this pins the defensive check in flush().
    """
    guard = LeakGuard([SECRET])
    assert guard.feed(SECRET[:10]) == ""  # shorter than the hold-back: all held
    guard._buffer += SECRET[10:]  # white-box: put the rest in without a feed() check
    with pytest.raises(OutputLeakError):
        guard.flush()


def test_leak_guard_raises_on_feed_when_secret_completes() -> None:
    guard = LeakGuard([SECRET])
    guard.feed(SECRET[:12])
    with pytest.raises(OutputLeakError):
        guard.feed(SECRET[12:])


def test_leak_guard_ignores_short_secrets() -> None:
    """Values shorter than LEAK_MIN_SECRET_CHARS would match ordinary words."""
    short = "x" * (LEAK_MIN_SECRET_CHARS - 1)
    guard = LeakGuard([short])
    text = f"The code {short} appears here."
    assert guard.feed(text) == text  # nothing watched, so no hold-back either
    assert guard.flush() == ""


def test_leak_guard_without_watched_values_passes_text_through() -> None:
    guard = LeakGuard([])
    assert guard.feed("Hello") == "Hello"
    assert guard.feed(" world") == " world"
    assert guard.flush() == ""
