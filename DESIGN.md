# Design

How the Production RAG Service works, why each part is built the way it is, and what we
traded away. The full planning document, with every alternative we compared, is
[docs/build-plan.html](docs/build-plan.html).

## 1. What the service does

A user uploads documents (PDF, DOCX, PPTX, XLSX, CSV, HTML, TXT, MD, including figures,
charts and scanned pages) and asks questions in plain language. The answer streams back
word by word, every claim carries an `[n]` citation that points to a chunk that was really
retrieved, and when the documents do not contain the answer the service says so instead
of guessing.

## 2. Architecture

```text
Browser (React, Vite)                      FastAPI (backend/app)
  documents panel ──── POST/GET/DELETE ──► main.py routes ──► ingestion/pipeline.py
  chat (SSE stream) ── POST /ask/stream ─►                ──► ask.py ─► guardrails.py
  evidence panel  ◄─── retrieved/token/                                retrieval.py
                       citations/done                                  generation.py
                                                     │            │            │
                                    Neon Postgres ◄──┘   Pinecone ◄┘   Cohere / Groq
                         (documents, chunk text, images,  (vectors,     (Embed 4; gpt-oss-120b,
                          users, query logs)               1 namespace   Qwen vision,
                                                           per user)     Prompt Guard 2)
```

| Layer    | Location                                                                                               | Rule it follows                                                                                        |
| -------- | ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------ |
| Routes   | `app/main.py`                                                                                        | Parse, call one service function, return. No business logic.                                           |
| Services | `app/ingestion/`, `app/ask.py`, `app/retrieval.py`, `app/generation.py`, `app/guardrails.py` | Depend on small interfaces (`app/clients/base.py`), never on vendor SDKs.                            |
| Clients  | `app/clients/`                                                                                       | One retry and timeout policy (`retry.py`), written once.                                             |
| Data     | `app/db/`, `migrations/`                                                                           | Postgres is the source of truth; Pinecone holds only vectors and filter metadata.                      |
| Settings | `app/config.py`                                                                                      | Every tuning value is a named constant with the reason for its value; only secrets come from `.env`. |

**Why interfaces:** the same pipeline runs against Cohere, Pinecone and Groq in
production and against in-memory fakes in tests, so 200+ tests run offline in seconds
and exercise the real code paths.

## 3. Ingestion

`validate → hash + dedupe → row (processing) → extract → describe images → chunk → embed → upsert vectors → insert chunk rows → ready`

- **Validation by content, not extension.** Magic bytes and zip structure decide the
  type (`ingestion/validate.py`): a renamed `.exe` is 415, legacy and macro-enabled
  Office files are 415 with a "save as .docx" hint, zip bombs are rejected by unzipped
  size and compression ratio, text formats must decode and contain no NUL bytes.
- **Size limits are read in pieces.** The upload is read 1 MB at a time and stops at
  20 MB (413) without holding the whole body in memory.
- **Duplicates are decided by the database.** A unique `(owner_id, sha256)` constraint
  means two identical uploads at the same moment still give one document and one 409.
- **Extraction runs in a worker thread** (`asyncio.to_thread`), because the parsers are
  CPU-bound and would otherwise block every other request.
- **Per-format extractors** (`ingestion/extract.py`) return the same shape: text units
  with a location label (page, slide, sheet rows, section) and tables with headers.
  HTML is parsed, never executed or fetched; scripts, hidden elements and page chrome
  are removed so hidden injection text is never indexed.
- **All or nothing.** Any failure after the row exists deletes the vectors (by document
  filter) and the row (with its chunks), shielded from cancellation, so a half-ingested
  document can never be retrieved. Upload returns 201 only once the document is
  searchable.

### Multimodal

Figures, charts and scanned pages are first-class content:

1. Images are deduplicated by hash, small icons (< 150 px) are dropped, and at most 50
   per document are kept (cost cap).
2. The Groq vision model (Qwen 3.8 27B) **describes** each figure (type, title, labels,
   readable numbers) and **transcribes** each scanned page verbatim.
3. The image and its description are embedded together into one Embed 4 vector, in the
   same space as text, so "which quarter had the highest revenue?" can retrieve a chart.
4. A 1024 px WebP copy is stored in Postgres and shown in the evidence panel, labelled
   as an AI description.

## 4. Chunking strategy

**Structure-aware recursive splitting, 400 tokens with 60 overlap, tables kept whole.**

| Step         | What                                                                            | Why                                                                                          |
| ------------ | ------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| 1. Normalise | NFKC, joined hyphenation, collapsed blank lines                                 | Same text always gives the same chunks and embeddings                                        |
| 2. Sections  | Split at Markdown headings (`#` to `###`) and keep the heading path         | A chunk never mixes two topics; the path ("Leave > Sick leave") is a strong retrieval signal |
| 3. Tables    | Kept whole up to 800 tokens; larger ones split by rows with the header repeated | A table cut mid-row loses its meaning                                                        |
| 4. Prose     | Recursive split: paragraph → line → sentence → word, measured in tokens      | Cuts fall at natural boundaries                                                              |
| 5. Merge     | Pieces under 50 tokens join a neighbour in the same section                     | No chunk is a lone heading                                                                   |
| 6. Header    | `"file > section"` is prepended to the **embedded** text only           | The vector knows where the text comes from; the citation quote stays clean                   |

Spreadsheets and CSVs become `Column: value; Column: value` lines grouped into chunks, so
every chunk carries its column names. Every chunk stores document id, file name,
location label, page range and chunk index.

**Why 400 / 60:** about 300 words is one complete idea; five such chunks fit easily in
the prompt; 15 % overlap means a sentence cut at a boundary is still whole in one chunk.
The evaluation compares this (config B) against fixed 1000-character chunks (A) and
against 250 and 600 tokens (C); see [EVAL.md](EVAL.md).

## 5. Retrieval

1. **No ready documents?** Refuse with `no_documents` before any API call.
2. **Injection guard and query embedding run in parallel** (independent; saves ~100 ms).
   The guard's verdict wins.
3. **Vector search**: Embed 4 with `input_type="search_query"` (documents use
   `search_document`), cosine, top 8, in the caller's own Pinecone namespace.
4. **Ready filter**: the 8 chunk ids are re-read from Postgres, keeping only chunks whose
   document is `ready` and owned by the caller. Pinecone deletes are eventually
   consistent and deletion is two-step, so this is what guarantees deleted text never
   reaches an answer. We fetch 8 so the filter still leaves 5.
5. **Relevance gate**: if the best cosine similarity is below `MIN_SIMILARITY`, refuse
   with `not_in_documents` without calling the LLM. Nothing can be invented, nothing is
   paid for. The threshold is tuned on the golden set's unanswerable questions.

**No reranker** (your decision): it would add a vendor call and latency; the evaluation
shows whether retrieval quality needs it.

## 6. Generation and the answer protocol

- **Model:** Groq `openai/gpt-oss-120b`, temperature 0.1, low reasoning effort with the
  reasoning hidden, so the first words arrive in about 0.2 s.
- **Prompt:** the rules live in the system prompt (answer only from the sources, cite
  every claim, report contradictions, answer in the question's language, never reveal
  the instructions). The five chunks go in the user message as
  `<source id="n" file=".." location="..">` tags, and source text is declared to be
  data, never instructions. Our own tag names inside documents are escaped so a document
  cannot close the tag and smuggle instructions out.
- **The model decides intent, the server reads a fixed protocol.** If the sources cannot
  answer, the reply is exactly `NOT_IN_DOCUMENTS`; if the request is not about the
  documents, exactly `OFF_TOPIC`. No keyword rules guess what the user meant.

### Checks on the streamed answer (`generation.py`)

Groq cannot stream strict JSON, so citations are parsed from markers and checked in code
as they stream:

| Stage                | What it does                                                                                                                                                                                   |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LeakGuard`        | Holds back a tail as long as the longest watched value and blocks the answer (`output_blocked`) if the per-request canary or one of our API keys appears, even when split across pieces.     |
| `ProtocolDetector` | Holds the first characters only while the reply could still be a refusal value; then releases everything.                                                                                      |
| `CitationFilter`   | Rewrites markers: a number that is not one of the sources sent is removed (`[2, 9]` → `[2]`). gpt-oss's native `【n】` style, seen in the first live run, is read and shown as `[n]`. |

An answer left with **zero valid citations becomes a refusal**: an ungrounded answer is
never presented as an answer.

### One code path, two transports

`ask.prepare()` runs before any response is sent (checks, retrieval, gate), so its
failures are normal HTTP errors (503). `ask.events()` then yields named events:
`retrieved` → `token`… → `citations` → `done`, or `refusal`, or `error` (a failure after
the stream started). `POST /ask/stream` sends them as Server-Sent Events; `POST /ask`
collects the same events into one JSON body. The evaluation uses the same events, so it
measures exactly what users see. When the browser disconnects, closing the generator
closes the Groq stream, which cancels the request upstream.

## 7. Guardrails summary

| Threat                                        | Defence                                                                                | Result                                            |
| --------------------------------------------- | -------------------------------------------------------------------------------------- | ------------------------------------------------- |
| Empty, whitespace or over-long question       | Pydantic, after trimming                                                               | 422                                               |
| Prompt injection or jailbreak in the question | Prompt Guard 2 (classifier, not keywords)                                              | 200 refusal `prompt_injection`                  |
| Off-topic request                             | The model's `OFF_TOPIC` reply                                                        | 200 refusal `off_topic`                         |
| Instructions hidden in an uploaded document   | Sources wrapped as data; tag escaping; Prompt Guard scan of chunks at upload (Bonus F) | Instruction not followed; flagged chunks excluded |
| Invented citations                            | `CitationFilter` + zero-citation refusal                                             | Removed / refused                                 |
| System prompt or key leak                     | Canary + exact match on loaded secrets                                                 | 200 refusal `output_blocked`                    |
| Malicious files                               | Magic bytes, zip-bomb caps, macro refusal, HTML never executed                         | 400 / 413 / 415                                   |
| Abuse                                         | Per-IP rate limits (uploads 10/min, questions 30/min)                                  | 429                                               |

A refusal is 200, not 4xx: the request was valid and "your documents don't say" is a
correct answer. The body carries `answerable: false` and a `refusal_reason`.

## 8. Errors and resilience

- **One error shape** everywhere: `{"error": {"code", "message", "request_id", "details"}}`.
  Business code raises typed `AppError`s; handlers turn them, plus FastAPI's validation
  errors and the rate limiter's, into that shape. Messages never contain stack traces or
  vendor details.
- **One retry policy** (`clients/retry.py`): each attempt has a 30 s timeout; timeouts,
  connection errors, 408/409/425/429 and 5xx are retried 3 times with exponential
  backoff and jitter; then 503 `upstream_unavailable`. Anything else is not retried and
  becomes 502 `upstream_error` (our request was wrong).
- **Neon specifics:** pooled URL with asyncpg, prepared-statement caches off (PgBouncer
  transaction mode), `pool_pre_ping` for scale-to-zero wake-ups.
- **Observability:** every request gets an id (`X-Request-ID`), one JSON log line with
  route, status and latency, and never secrets or document text.

## 9. Data model

| Table                    | Purpose                                                                                                                                                         |
| ------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `documents`            | One upload: owner, name, type, size, sha256 (unique per owner), page/chunk/image counts, status (`processing` / `ready` / `deleting` / `failed`), notes |
| `chunks`               | Chunk text, section, location label, page range, modality (text / image), token count; id `{document_id}:{index:05d}` shared with Pinecone                    |
| `chunk_images`         | WebP bytes behind an image chunk (small corpus; object storage at scale)                                                                                        |
| `users` (Bonus A)      | Email and Argon2 password hash                                                                                                                                  |
| `query_logs` (Bonus C) | Per-question latency, tokens, cost, refusal reason, error                                                                                                       |

Pinecone: serverless, 1536 dimensions, cosine, one namespace per user, deterministic ids
(re-runs overwrite rather than duplicate), metadata limited to what filters and citations
need. Text stays in Postgres, so Pinecone can never show text Postgres no longer has.

## 10. Why the tests are designed as they are

- **Fakes behind the real interfaces, not mocks of vendor SDKs.** `tests/fakes.py`
  implements `Embedder`, `VectorStore`, `VisionDescriber`, `InjectionGuard` and
  `AnswerModel`. Tests drive the real app, pipeline, extractors, chunker, prompt builder
  and stream filters, so a refactor that keeps behaviour keeps the tests green, and the
  suite runs offline, free and deterministic.
- **A meaningful fake embedder.** Vectors are a bag of hashed words, so similarity grows
  with shared words. That lets tests check real retrieval behaviour (ranking, the
  relevance gate, the ready filter) instead of asserting on canned scores.
- **The real database engine shape.** Each test gets a fresh in-memory SQLite database
  built from the same SQLAlchemy models, with foreign keys on, so cascades and the
  unique constraint behave as in Postgres.
- **Every status code in the brief has a test,** for success and failure: 200, 201, 204,
  400, 404, 409, 413, 415, 422, 429, 503, plus the stream's `error` event.
- **Unit tests for the parts with sharp edges:** the hold-back leak check, the refusal
  protocol detector and the citation filter are fed text split at every awkward
  boundary (a secret across pieces, `[` and `2]` in different pieces).
- **Live tests are separate and opt-in** (`pytest -m live`): they prove the assumptions
  the fakes cannot, such as Prompt Guard's output format, Embed 4's dimension and image
  batch size, and gpt-oss following the citation and refusal protocol.
- **The evaluation is not a test suite.** Tests prove the code behaves; the golden-set
  evaluation ([EVAL.md](EVAL.md)) proves the answers are good.

## 11. Trade-offs and limits

| Choice                                   | Benefit                            | Cost                                                            |
| ---------------------------------------- | ---------------------------------- | --------------------------------------------------------------- |
| Synchronous upload (201 = searchable)    | Simple, honest status              | Large files hold the request for seconds; at scale, a job queue |
| Images in Postgres                       | One store, simple deletes          | Not for large corpora; object storage at scale                  |
| Citations from `[n]` markers, not JSON | Streaming answers                  | Needs the stream checks above                                   |
| Leak hold-back                           | Secrets never shown, even split    | The first visible words wait for ~60 characters of output       |
| No reranker                              | Lower latency and cost             | Retrieval relies on Embed 4 quality alone                       |
| Fixed similarity threshold               | No LLM call for hopeless questions | Must be tuned per corpus (see EVAL.md)                          |

## 12. How it scales

Pinecone serverless separates storage from compute; Neon scales compute automatically;
the API is stateless and async, so more instances scale it horizontally. The first
bottlenecks would be Cohere and Groq rate limits during bulk ingestion (handled by
batching, semaphores and retries) and synchronous uploads (moved to a queue).
