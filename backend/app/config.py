"""Central configuration: every tuning value lives here as a named constant.

Why one module:
    The brief asks for "settings and constants in one place, secrets in environment
    variables only". Tuning values (sizes, limits, thresholds, model ids) are code, so
    they are reviewed and versioned with the code. Only secrets come from `.env`.

How to use:
    from app.config import settings, CHUNK_SIZE_TOKENS
    `settings` holds secrets (read once at import); constants are plain module names.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# ─────────────────────────────────────────────────────────────────────────────
# Upload limits (checked in ingestion/validate.py and the extractors)
# ─────────────────────────────────────────────────────────────────────────────
# 20 MB keeps a synchronous upload under a few seconds of parsing and embedding,
# which is why upload can return 201 "ingested" instead of a background job.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
# Upload bodies are read in 1 MB pieces so an oversized file is rejected without
# ever holding the whole thing in memory.
UPLOAD_READ_CHUNK_BYTES = 1024 * 1024
# A 500-page / 500-slide cap bounds embedding cost and request time per document.
MAX_PAGES = 500
# 50,000 spreadsheet rows ≈ a few thousand row-group chunks: still seconds to embed.
MAX_SHEET_ROWS = 50_000
# Office files are zip archives; these caps stop "zip bombs" (tiny files that
# expand to gigabytes). 200 MB unzipped and a 100x ratio are far above real documents.
ZIP_MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
ZIP_MAX_COMPRESSION_RATIO = 100
# csv.Sniffer only needs a few hundred lines to guess the delimiter; 64 KB is plenty
# and keeps sniffing fast on a 20 MB file.
CSV_SNIFF_CHARS = 64 * 1024
# A page/slide/section with fewer characters than this counts as empty (or scanned).
MIN_UNIT_TEXT_CHARS = 20

# ─────────────────────────────────────────────────────────────────────────────
# Multimodal (images, charts, scanned pages)
# ─────────────────────────────────────────────────────────────────────────────
# Each image costs one vision call (~$0.003) and one embedding; 50 caps a document at ~$0.15.
MAX_IMAGES_PER_DOCUMENT = 50
# Icons, bullets and tiny logos carry no answerable content; 150 px filters them out.
MIN_IMAGE_SIDE_PX = 150
# Stored copies are shrunk to 1024 px on the long side: sharp enough to read a chart
# in the evidence panel, small enough (~100 KB WebP) to keep in Postgres.
MAX_STORED_IMAGE_SIDE_PX = 1024
# WebP quality 80 is visually lossless for charts and screenshots at a fraction of PNG size.
STORED_IMAGE_WEBP_QUALITY = 80
# Scanned PDF pages are rendered at 150 DPI: enough for the vision model to read body text.
PAGE_RENDER_DPI = 150

# ─────────────────────────────────────────────────────────────────────────────
# Chunking (see "Chunking strategy" in docs/build-plan.html)
# ─────────────────────────────────────────────────────────────────────────────
# ~300 words: one complete idea per chunk; 5 chunks fit easily in the prompt.
CHUNK_SIZE_TOKENS = 400
# 15% overlap: a sentence cut at a boundary still appears whole in one chunk.
CHUNK_OVERLAP_TOKENS = 60
# Tables up to 800 tokens stay whole, because splitting a table mid-row destroys it.
TABLE_MAX_TOKENS = 800
# Pieces smaller than this merge into a neighbour so no chunk is a lone heading.
MIN_CHUNK_TOKENS = 50
# A short standalone line right above a heading ("Tactic 1", "Step 3", "Part B")
# is that heading's label: slide-style PDFs put such badges above the title. Lines
# up to 40 characters move into the heading's section; longer lines are sentences.
SECTION_LABEL_MAX_CHARS = 40
# Local tokenizer used only to measure sizes consistently (not Cohere's exact count).
TOKENIZER_ENCODING = "cl100k_base"
# Markdown heading levels used to split sections and build the "A > B > C" path.
HEADING_LEVELS = (("#", "h1"), ("##", "h2"), ("###", "h3"))

# ─────────────────────────────────────────────────────────────────────────────
# Embeddings (Cohere Embed 4)
# ─────────────────────────────────────────────────────────────────────────────
EMBED_MODEL = "embed-v4.0"
# 1536 is Embed 4's default and best-quality size.
EMBED_DIMENSION = 1536
# 96 texts is the Embed API maximum per call.
EMBED_BATCH_SIZE = 96
# 4 parallel embed calls keep bulk uploads fast while staying under rate limits.
EMBED_CONCURRENCY = 4
# Image inputs are large (base64) and the request payload is capped at 20 MB, so mixed
# image+text inputs go in small batches. Checked on the first live upload (notebook 03).
EMBED_IMAGE_BATCH_SIZE = 8

# ─────────────────────────────────────────────────────────────────────────────
# Groq models
# ─────────────────────────────────────────────────────────────────────────────
# Answer model: fast streaming, 131k context, $0.15 / $0.60 per 1M tokens.
LLM_MODEL = "openai/gpt-oss-120b"
# Low temperature keeps answers close to the sources.
LLM_TEMPERATURE = 0.1
# Answers are a few paragraphs; 1024 tokens leaves headroom without runaway cost.
LLM_MAX_TOKENS = 1024
# Vision model that describes figures and transcribes scanned pages at upload.
VISION_MODEL = "qwen/qwen3.8-27b"
# Descriptions are a paragraph or a page transcription; 1024 tokens covers a dense page.
VISION_MAX_TOKENS = 1024
# 4 parallel vision calls: a 20-image document is described in a few seconds.
VISION_CONCURRENCY = 4
# Prompt-injection / jailbreak classifier.
GUARD_MODEL = "meta-llama/llama-prompt-guard-2-86m"
# Prompt Guard returns the probability that text is an attack; 0.5 is the model's
# natural decision boundary and is re-checked on the golden set's attack questions.
GUARD_THRESHOLD = 0.5
# Prompt Guard 2 reads at most 512 of its own tokens; uploaded chunks (up to 800 tokens
# for whole tables) are scored in 400-token windows with 50 overlap, so an instruction
# hidden anywhere, even across a window edge, is seen whole. The highest score counts.
GUARD_SCAN_WINDOW_TOKENS = 400
GUARD_SCAN_OVERLAP_TOKENS = 50
# Parallel guard calls while scanning an upload: the classifier is tiny and fast, and 8
# keeps a 100-chunk document to about a second without tripping Groq rate limits.
GUARD_SCAN_CONCURRENCY = 8

# ─────────────────────────────────────────────────────────────────────────────
# Pinecone
# ─────────────────────────────────────────────────────────────────────────────
PINECONE_INDEX_NAME = "iec-portfolio-rag"
PINECONE_CLOUD = "aws"
PINECONE_REGION = "us-east-1"
# Cohere vectors are built for cosine similarity.
PINECONE_METRIC = "cosine"
# Pinecone recommends upserts of at most ~100 vectors per request.
PINECONE_UPSERT_BATCH = 100

# ─────────────────────────────────────────────────────────────────────────────
# Retrieval and answering
# ─────────────────────────────────────────────────────────────────────────────
# Fetch 18 so that dropping chunks of non-ready documents still leaves 15.
RETRIEVAL_TOP_K = 18
# Chunks sent to the LLM: 15 short chunks (~6k tokens) give headroom on documents
# with many similar sections, for about $0.0003 more per question.
CONTEXT_CHUNKS = 15
# Below this best similarity we refuse without calling the LLM. 0.25, not 0.30:
# very short questions ("what is tactic 1") score 0.26-0.28 on the right chunk.
# Off-topic questions above 0.25 reach the model, which must refuse them itself
# (EVAL.md gate sweep: the gate alone then stops 2 of 5 unanswerable, not 3).
MIN_SIMILARITY = 0.25
MAX_QUESTION_CHARS = 1000
# A question may be limited to some documents; 50 covers any real selection in the UI
# and keeps the Pinecone `$in` filter small.
MAX_FILTER_DOCUMENTS = 50
# Characters of the chunk shown as the citation quote: a sentence or two, enough to
# check the claim without opening the evidence panel.
QUOTE_MAX_CHARS = 300
# Secrets shorter than this are skipped by the output leak check: a value that short
# would match ordinary words and block good answers (real API keys are 30+ characters).
LEAK_MIN_SECRET_CHARS = 8
# Server-Sent Events keep-alive comment interval; proxies close silent connections
# after 30 to 60 s, and a long answer can pause while the model reasons.
SSE_PING_SECONDS = 15

# ─────────────────────────────────────────────────────────────────────────────
# External calls (timeouts and retries are applied once, in app/clients/)
# ─────────────────────────────────────────────────────────────────────────────
# 30 s covers a large embed batch or a vision call on a dense page.
EXTERNAL_TIMEOUT_SECONDS = 30.0
# 3 attempts with exponential backoff (1 s, 2 s, 4 s + jitter) ride out brief outages.
RETRY_ATTEMPTS = 3
RETRY_MAX_WAIT_SECONDS = 8.0

# ─────────────────────────────────────────────────────────────────────────────
# API behaviour
# ─────────────────────────────────────────────────────────────────────────────
API_PREFIX = "/api/v1"
# Uploads are expensive (embedding, vision); questions are cheap. Limits per client IP.
RATE_LIMIT_UPLOAD = "10/minute"
RATE_LIMIT_ASK = "30/minute"
# Signup and login are limited harder than questions: they are the target of password
# guessing, and Argon2 hashing is deliberately slow (CPU) for each attempt.
RATE_LIMIT_AUTH = "10/minute"
# Set to the deployed frontend's URL (e.g. "https://rag.example.vercel.app") after
# deploying it (Bonus H). None means "no deployed frontend yet".
DEPLOYED_FRONTEND_ORIGIN: str | None = None
# Only the local Vite dev server and the deployed frontend may call the API from a browser.
CORS_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"] + (
    [DEPLOYED_FRONTEND_ORIGIN] if DEPLOYED_FRONTEND_ORIGIN else []
)

# ─────────────────────────────────────────────────────────────────────────────
# Auth (Bonus A)
# ─────────────────────────────────────────────────────────────────────────────
# HS256: one shared secret signs and checks tokens; right for a single API service
# (RS256 key pairs only pay off when other services must verify tokens too).
JWT_ALGORITHM = "HS256"
# 12 hours: a working day without logging in again, short enough that a stolen token
# expires the same day. There are no refresh tokens; the user logs in again.
ACCESS_TOKEN_TTL_SECONDS = 12 * 60 * 60
# NIST SP 800-63B: at least 8 characters; 128 caps the hashing work per attempt.
PASSWORD_MIN_CHARS = 8
PASSWORD_MAX_CHARS = 128
# RFC 5321 limit for an address.
EMAIL_MAX_CHARS = 254

# ─────────────────────────────────────────────────────────────────────────────
# Monitoring and cost (Bonus C)
# ─────────────────────────────────────────────────────────────────────────────
# Groq list prices in USD per 1M tokens (input, output), checked 21 Nov 2026. Output
# tokens include gpt-oss's hidden reasoning tokens, which Groq bills as output.
LLM_PRICES_PER_MILLION: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-120b": (0.15, 0.60),
    "qwen/qwen3.8-27b": (0.80, 4.00),
}
# Cohere Embed 4 text price in USD per 1M tokens. The query's token count is estimated
# with our local tokenizer (Cohere's own count differs slightly); the cost per question
# is a fraction of a cent either way. Prompt Guard calls are not priced (negligible).
EMBED_PRICE_PER_MILLION = 0.12
# The metrics endpoint looks back 1 to 90 days (default a week).
METRICS_DEFAULT_DAYS = 7
METRICS_MAX_DAYS = 90


# ─────────────────────────────────────────────────────────────────────────────
# Tracing (Bonus C, Langfuse; on only when both Langfuse keys are set)
# ─────────────────────────────────────────────────────────────────────────────
# Off: traces carry metadata only (steps, latency, tokens, cost, models, refusal
# reasons, error codes), never question, answer or document text. Langfuse Cloud is a
# third party, and the query_logs table does not store questions either; turn this on
# only for local debugging with documents you are allowed to share.
TRACE_CAPTURE_CONTENT = False


class Settings(BaseSettings):
    """Secrets read once from environment variables or the repo-root `.env` file.

    Nothing here is a tuning value: those are the constants above.
    `SecretStr` keeps keys out of logs and reprs.
    """

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),  # works from repo root or from backend/
        env_file_encoding="utf-8",
        extra="ignore",  # unrelated variables in .env are not an error
        # A validation error (e.g. one empty key) must name the variable, never print
        # the values pydantic received: those include the other secrets.
        hide_input_in_errors=True,
    )

    database_url: SecretStr
    pinecone_api_key: SecretStr
    cohere_api_key: SecretStr
    groq_api_key: SecretStr
    # Signs login tokens (Bonus A); required because every data route needs a user.
    jwt_secret: SecretStr
    # Optional (Bonus C): Langfuse tracing is on only when both keys are set (app/tracing.py).
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    # Langfuse region endpoint (not a secret), e.g. https://us.cloud.langfuse.com.
    langfuse_base_url: str | None = None

    def secret_values(self) -> list[str]:
        """The API keys and signing secrets the output leak check blocks.

        The database URL is left out on purpose: the model never sees it, and at about
        100 characters it would make the leak check hold back the first 100 characters
        of every answer (the hold-back equals the longest watched value).
        """
        values = [
            self.pinecone_api_key,
            self.cohere_api_key,
            self.groq_api_key,
            self.jwt_secret,
            self.langfuse_public_key,
            self.langfuse_secret_key,
        ]
        return [v.get_secret_value() for v in values if v and v.get_secret_value()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load settings once and reuse them (cached so `.env` is read a single time)."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment
