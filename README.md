# Production RAG Service

Upload your documents (PDF, DOCX, PPTX, XLSX, CSV, HTML, TXT, MD, including figures and
scanned pages) and ask questions in plain language. Answers stream back with citations
that point to the exact retrieved chunks, or the service clearly says the documents do
not contain the answer.

## Commands

Run everything from the repo root (Windows PowerShell shown; on macOS/Linux use
`source .venv/bin/activate`).

```powershell
# 1. Create the virtual environment and install all dependencies
uv venv
.venv\Scripts\activate
uv pip install -r requirements.txt

# 2. Configure secrets (then fill in the values)
copy .env.example .env

# 3. Create the database tables on Neon (run from backend/)
cd backend
alembic upgrade head
cd ..

# 4. Start the API (Swagger UI: http://127.0.0.1:8000/docs)
uvicorn app.main:app --app-dir backend --reload

# 5. Run the tests (offline: fakes replace Neon, Pinecone, Cohere and Groq)
pytest

# 6. Run the live tests (calls the real services; needs a filled .env)
pytest -m live

# 7. Lint, format check and type check
ruff check .
ruff format --check .
mypy backend/app

# 8. Frontend (second terminal; the API from step 4 must be running)
cd frontend
npm install
npm run dev        # http://localhost:5173
npm run build      # type check + production build into frontend/dist
cd ..

# 9. Load test (API running, real services; costs a little): 10 users for 2 minutes
locust -f backend/tests/load/locustfile.py --host http://127.0.0.1:8000 --users 10 --spawn-rate 2 --run-time 2m --headless

# 10. Production image (Bonus H): build from the repo root, run with your .env
docker build -f backend/Dockerfile -t rag-api .
docker run --env-file .env -p 8000:8000 rag-api   # runs `alembic upgrade head`, then the API
```

Coming in later phases (commands will be added here when they exist): the evaluation (`python -m evals.run --all --judge qwen`
and `--judge opus`) and the notebooks in `backend/notebooks/`.

## Configuration

| Where | What |
| --- | --- |
| `.env` (never committed) | Secrets only: `DATABASE_URL`, `PINECONE_API_KEY`, `COHERE_API_KEY`, `GROQ_API_KEY`, `JWT_SECRET` (signs login tokens; any long random string). See `.env.example`. |
| `backend/app/config.py` | Every tuning value as a named constant with the reason for its value: upload limits, chunk size and overlap, models, top-k, similarity threshold, timeouts, rate limits. |

Do not set `ANTHROPIC_API_KEY`: the Opus evaluation judge uses your Claude Code login,
and a set key switches it to pay-per-token billing.

## Architecture

| Layer | Location | Job |
| --- | --- | --- |
| API | `backend/app/main.py` | Routes only: parse, call one service function, return |
| Ingestion | `backend/app/ingestion/` | Validate → extract (8 formats + images) → chunk → embed → store, with rollback on failure |
| Ask flow | `backend/app/ask.py` | One code path for `/ask` and `/ask/stream`: checks before the stream, then named events |
| Retrieval | `backend/app/retrieval.py` | Embed the question → Pinecone top 8 → keep chunks of `ready` documents only → best 5 |
| Generation | `backend/app/generation.py` | Prompt with numbered `<source>` tags; stream checks for refusal values and `[n]` citations |
| Guardrails | `backend/app/guardrails.py` | Prompt Guard on the question; canary and secret leak check on the streamed answer |
| Clients | `backend/app/clients/` | Cohere, Pinecone and Groq wrappers; timeouts and retries written once |
| Data | `backend/app/db/`, `backend/migrations/` | Neon Postgres tables (documents, chunks, chunk images) and Alembic migrations |
| Errors and logs | `backend/app/errors.py`, `backend/app/observability.py` | One JSON error shape; request id, latency and JSON logs |
| Tests | `backend/tests/` | Unit and API tests with in-memory fakes |

The full design, with every decision and its alternatives, is in
[docs/build-plan.html](docs/build-plan.html). DESIGN.md and EVAL.md will follow.

## API (so far)

Every route except `/auth/signup`, `/auth/login` and `/health` needs
`Authorization: Bearer <access_token>` (from signup or login) and answers 401 without it.
Each user sees only their own documents, vectors, answers and metrics.

| Method | Route | Result |
| --- | --- | --- |
| POST | `/api/v1/auth/signup` | Create an account → 201 with a token / 409 / 422 / 429 |
| POST | `/api/v1/auth/login` | Log in → 200 with a token / 401 / 429 |
| GET | `/api/v1/auth/me` | The signed-in account → 200 / 401 |
| POST | `/api/v1/documents` | Upload and ingest a file → 201 |
| GET | `/api/v1/documents` | List your documents → 200 |
| GET | `/api/v1/documents/{id}` | One document → 200 / 404 |
| DELETE | `/api/v1/documents/{id}` | Delete the document and its vectors → 204 / 404 |
| GET | `/api/v1/chunks/{id}/image` | The image behind an image chunk → 200 / 404 |
| POST | `/api/v1/ask` | Question → answer with citations and retrieved chunks, or a refusal → 200 / 404 / 422 / 429 / 503 |
| POST | `/api/v1/ask/stream` | Same, streamed as Server-Sent Events → 200 / 404 / 422 / 429 / 503 |
| POST | `/api/v1/search` | Retrieval only, no LLM (debugging, evaluation) → 200 / 404 / 422 / 503 |
| GET | `/api/v1/metrics?days=7` | My questions: counts, refusal rate, p50/p95 latency, tokens, cost → 200 / 422 |
| GET | `/api/v1/health` | Database and vector store checks → 200 / 503 |

Errors always use one shape: `{"error": {"code", "message", "request_id", "details"}}`.

**Refusals are answers, not errors** (HTTP 200, `answerable: false`). `refusal_reason` is one
of `no_documents`, `not_in_documents`, `off_topic`, `prompt_injection`, `output_blocked`.

**Stream events** (`/ask/stream`), in order: `retrieved` (chunks and scores), `token` (many),
`citations`, `done`; or `refusal` in place of the last three; or `error` if a service fails
after the stream started. Failures before the stream starts are normal JSON errors (e.g. 503).

```powershell
# Sign up once (then use /auth/login), keep the token
$TOKEN = (Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/v1/auth/signup `
  -ContentType "application/json" `
  -Body '{"email": "ann@example.com", "password": "correct horse"}').access_token

# Ask (JSON); the answer includes input_tokens, output_tokens and cost_usd
curl.exe -X POST http://127.0.0.1:8000/api/v1/ask -H "Authorization: Bearer $TOKEN" `
  -H "Content-Type: application/json" `
  -d '{\"question\": \"How many days of sick leave do staff get?\"}'

# Ask (streamed; -N shows events as they arrive)
curl.exe -N -X POST http://127.0.0.1:8000/api/v1/ask/stream -H "Authorization: Bearer $TOKEN" `
  -H "Content-Type: application/json" `
  -d '{\"question\": \"How many days of sick leave do staff get?\"}'
```

**Uploaded documents are scanned for hidden instructions** (Bonus F): chunks that Prompt
Guard scores as an attack are kept for audit but never used in answers; the upload
response lists them in `warnings` and the document shows `flagged_chunk_count`.

## Deployed URL

To be added when the service is deployed (Bonus H). The API deploys to Render from
`render.yaml` (Docker, health check `/api/v1/health`, secrets entered in the dashboard);
after deploying the frontend, set `DEPLOYED_FRONTEND_ORIGIN` in `backend/app/config.py`
so the browser is allowed to call the API (CORS).
