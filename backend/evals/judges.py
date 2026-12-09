"""The two LLM judges behind the RAGAS metrics, plus an on-disk cache of their verdicts.

What is judged (RAGAS 0.4 "collections" metrics):
    faithfulness        the judge splits the answer into claims and checks each claim
                        against the retrieved chunks: share of supported claims (0-1).
    answer_correctness  the judge compares the answer's claims with the reference
                        answer (true/false positives and negatives): an F1 score (0-1).
                        We use the factual part only (weights [1.0, 0.0]); the optional
                        embedding-similarity part would add a third model to the mix.

Judges:
    qwen   Groq qwen/qwen3.8-27b through LangChain's ChatGroq (run 1).
    opus   Claude Opus 5.5 through the Claude Agent SDK on the user's Claude Code
           subscription (run 2): tools off, no settings, CLAUDE.md, skills or memory
           loaded. It refuses to start if ANTHROPIC_API_KEY is set, because that would
           switch to pay-per-token billing. This judge is a local developer tool only;
           it is never part of the deployed service.

Both are adapters to RAGAS's `InstructorBaseRagasLLM` interface: RAGAS builds a prompt
that already contains the JSON schema, the adapter returns a validated Pydantic object.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from ragas.llms.base import InstructorBaseRagasLLM
from ragas.metrics.collections import AnswerCorrectness, Faithfulness

from app.config import VISION_MODEL, get_settings

logger = logging.getLogger(__name__)
ResponseT = TypeVar("ResponseT", bound=BaseModel)

QWEN_JUDGE_MODEL = VISION_MODEL  # "qwen/qwen3.8-27b", the plan's run-1 judge
OPUS_JUDGE_MODEL = "claude-opus-5-5"
# 4 judge calls at a time: fast enough, and well inside Groq and subscription limits.
JUDGE_CONCURRENCY = 4
# One extra attempt when a reply is not valid JSON for the schema (rare, but it happens).
_PARSE_ATTEMPTS = 2
CACHE_DIR = Path(__file__).parent / "cache"
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def _parse(text: str, model: type[ResponseT]) -> ResponseT:
    """Validate a JSON reply against the schema RAGAS expects (code fences tolerated)."""
    cleaned = _FENCE.sub("", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    return model.model_validate_json(cleaned[start : end + 1] if start != -1 else cleaned)


class _JsonJudge(InstructorBaseRagasLLM):
    """Shared adapter: send the RAGAS prompt, parse and validate the JSON reply."""

    name = "judge"

    async def _complete(self, prompt: str, schema: dict[str, Any]) -> str:
        raise NotImplementedError

    async def agenerate(self, prompt: str, response_model: type[ResponseT]) -> ResponseT:
        schema = response_model.model_json_schema()
        message = prompt
        for attempt in range(_PARSE_ATTEMPTS):
            reply = await self._complete(message, schema)
            try:
                return _parse(reply, response_model)
            except (ValidationError, ValueError) as exc:
                if attempt + 1 == _PARSE_ATTEMPTS:
                    raise
                message = (
                    f"{prompt}\n\nYour previous reply was not valid JSON for the schema "
                    f"({str(exc)[:200]}). Reply with only the JSON object."
                )
        raise AssertionError("unreachable")

    def generate(self, prompt: str, response_model: type[ResponseT]) -> ResponseT:
        """Synchronous form required by the interface (RAGAS's async metrics never use it)."""
        return asyncio.run(self.agenerate(prompt, response_model))


class QwenJudge(_JsonJudge):
    """Run 1: qwen3.8-27b on Groq via ChatGroq, JSON mode, temperature 0."""

    name = "qwen"

    def __init__(self) -> None:
        from langchain_groq import ChatGroq

        self._chat = ChatGroq(
            model=QWEN_JUDGE_MODEL,
            api_key=get_settings().groq_api_key,
            temperature=0.0,  # verdicts should be repeatable
            reasoning_format="hidden",  # keep the model's thinking out of the JSON
            max_retries=3,
            model_kwargs={"response_format": {"type": "json_object"}},
        )

    async def _complete(self, prompt: str, schema: dict[str, Any]) -> str:
        reply = await self._chat.ainvoke(prompt)
        return str(reply.content)


def ensure_subscription_auth() -> None:
    """The Opus judge must use the Claude Code login, never per-token API billing."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit(
            "ANTHROPIC_API_KEY is set. Unset it before running the Opus judge: the judge "
            "must use your Claude Code subscription, and a set key switches to "
            "pay-per-token billing."
        )


class OpusJudge(_JsonJudge):
    """Run 2: Claude Opus 5.5 via the Claude Agent SDK, with structured JSON output."""

    name = "opus"

    def __init__(self) -> None:
        ensure_subscription_auth()
        # An empty working directory, so no project files or CLAUDE.md are visible.
        self._cwd = tempfile.mkdtemp(prefix="rag-judge-")

    async def _complete(self, prompt: str, schema: dict[str, Any]) -> str:
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

        options = ClaudeAgentOptions(
            model=OPUS_JUDGE_MODEL,
            tools=[],  # no built-in tools: the judge only reads and answers
            setting_sources=[],  # no user/project settings, CLAUDE.md, hooks or memory
            mcp_servers={},
            strict_mcp_config=True,
            system_prompt=(
                "You are a strict, impartial evaluation judge for a retrieval-augmented "
                "question answering system. Follow the instructions exactly and reply "
                "with JSON that matches the schema."
            ),
            output_format={"type": "json_schema", "schema": schema},
            max_turns=3,
            cwd=self._cwd,
        )
        result: ResultMessage | None = None
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, ResultMessage):
                result = message
        if result is None or result.is_error:
            raise RuntimeError(f"Opus judge call failed: {getattr(result, 'errors', None)}")
        if result.structured_output is not None:
            return json.dumps(result.structured_output)
        return result.result or ""


def make_judge(name: str) -> _JsonJudge:
    """The judge for --judge qwen / opus."""
    if name == "qwen":
        return QwenJudge()
    if name == "opus":
        return OpusJudge()
    raise ValueError(f"Unknown judge: {name}")


class JudgeRunner:
    """Scores answers with one judge: RAGAS metrics, concurrency limit and disk cache.

    Cache key: sha256 of (judge, metric, question, answer, contexts or reference), so a
    rerun only judges answers that changed, and a stopped run resumes where it ended.
    """

    def __init__(self, judge: _JsonJudge, cache_dir: Path = CACHE_DIR) -> None:
        self.judge = judge
        self.cache_dir = cache_dir / judge.name
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._semaphore = asyncio.Semaphore(JUDGE_CONCURRENCY)
        self._faithfulness = Faithfulness(llm=judge)
        self._correctness = AnswerCorrectness(llm=judge, weights=[1.0, 0.0])

    def _key(self, metric: str, *parts: Any) -> Path:
        raw = json.dumps([self.judge.name, metric, *parts], ensure_ascii=False, sort_keys=True)
        return self.cache_dir / f"{hashlib.sha256(raw.encode()).hexdigest()}.json"

    async def _cached(self, metric: str, parts: list[Any], compute: Any) -> float | None:
        path = self._key(metric, *parts)
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))["value"]
        async with self._semaphore:
            try:
                value = float((await compute()).value)
            except Exception as exc:  # one bad judgment must not stop the run
                logger.warning("judge_failed", extra={"metric": metric, "error": repr(exc)})
                return None
        value_or_none = None if value != value else value  # NaN (no claims) -> None
        path.write_text(json.dumps({"value": value_or_none}), encoding="utf-8")
        return value_or_none

    async def score(
        self, question: str, answer: str, contexts: list[str], reference: str
    ) -> dict[str, float | None]:
        """Faithfulness (vs the retrieved chunks) and correctness (vs the reference).

        Correctness is skipped (None) when there is no reference answer, i.e. for an
        unanswerable question that was wrongly answered: faithfulness still shows
        whether the invented answer at least stayed within the chunks.
        """

        async def correctness() -> float | None:
            if not reference:
                return None
            return await self._cached(
                "answer_correctness",
                [question, answer, reference],
                lambda: self._correctness.ascore(
                    user_input=question, response=answer, reference=reference
                ),
            )

        faithfulness, correct = await asyncio.gather(
            self._cached(
                "faithfulness",
                [question, answer, contexts],
                lambda: self._faithfulness.ascore(
                    user_input=question, response=answer, retrieved_contexts=contexts
                ),
            ),
            correctness(),
        )
        return {"faithfulness": faithfulness, "answer_correctness": correct}
