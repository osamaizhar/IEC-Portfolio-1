<div align="center">

# 📚 Production RAG Service

**Upload your documents. Ask in plain language. Get answers you can check.**

Answers stream back word by word. Each claim cites the exact passage it came from.
When your documents don't contain the answer, the service says so and doesn't guess.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black)
![TypeScript](https://img.shields.io/badge/TypeScript-5.7-3178C6?logo=typescript&logoColor=white)
![Postgres](https://img.shields.io/badge/Neon-Postgres-00E599?logo=postgresql&logoColor=white)
![Pinecone](https://img.shields.io/badge/Pinecone-serverless-000000)
![Cohere](https://img.shields.io/badge/Cohere-Embed%204-39594D)
![Groq](https://img.shields.io/badge/Groq-gpt--oss--120b-F55036)
![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)

[Features](#-features) · [Quick start](#-quick-start) · [How it works](#-how-it-works) · [API](#-api) · [Evaluation](#-evaluation) · [Docs](#-documentation)

</div>

---

## ✨ Features

| | Feature | What it means |
| :-: | --- | --- |
| 📄 | **8 file formats** | PDF, DOCX, PPTX, XLSX, CSV, HTML, TXT and MD, checked by their real content and not just the file extension |
| 🖼️ | **Multimodal** | Charts, figures and scanned pages are read by a vision model and stored as searchable vectors, so you can ask "which quarter had the highest revenue?" |
| ⚡ | **Streaming answers** | Server-Sent Events: the evidence appears first, then the answer word by word |
| 🔗 | **Verified citations** | Every `[n]` points at a chunk that was really retrieved. Invalid markers are removed, and an answer left with no valid citation becomes a refusal |
| 🙅 | **Honest refusals** | `not_in_documents`, `off_topic`, `prompt_injection` and more. A refusal comes back as a normal answer, not an error |
| 🛡️ | **Guardrails** | Prompt Guard 2 checks questions and scans uploaded chunks; a canary and secret-leak check watches the streamed output; zip-bomb and macro files are refused |
| 🌍 | **Multilingual** | Urdu and Arabic questions work, including questions in one language about documents in another; text that reads right to left displays correctly |
| 🔐 | **Per-user isolation** | JWT auth, Argon2 password hashes and one Pinecone namespace per user |
| 📊 | **Monitoring** | Per-question latency (p50/p95), tokens and cost, plus optional Langfuse traces |
| 🧪 | **Evaluated** | 36-question golden set, RAGAS scoring by two independent LLM judges, and HTML reports |

---

## 🚀 Quick start

**You need:** Python 3.12, [uv](https://docs.astral.sh/uv/), Node 20+, and API keys for
Neon, Pinecone, Cohere and Groq.

```powershell
# 1. Install
uv venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
uv pip install -r requirements.txt

# 2. Add your secrets
copy .env.example .env            # then fill in the values

# 3. Create the database tables
cd backend; alembic upgrade head; cd ..

# 4. Start the API  →  http://127.0.0.1:8000/docs
uvicorn app.main:app --app-dir backend --reload

# 5. Start the frontend (second terminal)  →  http://localhost:5173
cd frontend; npm install; npm run dev
```

<details>
<summary><b>🧰 All commands: tests, linting, load test, Docker</b></summary>

```powershell
# Tests (offline: in-memory fakes replace Neon, Pinecone, Cohere and Groq)
pytest

# Live tests (call the real services; needs a filled-in .env)
pytest -m live

# Lint, format check, type check
ruff check .
ruff format --check .
mypy backend/app

# Frontend type check + production build into frontend/dist
cd frontend; npm run build; cd ..

# Load test: 10 users for 2 minutes (API running, real services, costs a little)
locust -f backend/tests/load/locustfile.py --host http://127.0.0.1:8000 `
  --users 10 --spawn-rate 2 --run-time 2m --headless

# Production image (runs `alembic upgrade head`, then the API)
docker build -f backend/Dockerfile -t rag-api .
docker run --env-file .env -p 8000:8000 rag-api
```

</details>

### ⚙️ Configuration

| Where | What goes there |
| --- | --- |
| `.env` *(never committed)* | **Secrets only:** `DATABASE_URL`, `PINECONE_API_KEY`, `COHERE_API_KEY`, `GROQ_API_KEY`, `JWT_SECRET`, and the optional Langfuse keys. See [.env.example](.env.example). |
| [backend/app/config.py](backend/app/config.py) | **Every tuning value** as a named constant, with a comment giving the reason for its value: upload limits, chunk size, models, top-k, similarity threshold, timeouts, rate limits. |

> [!WARNING]
> Do **not** set `ANTHROPIC_API_KEY`. The Opus evaluation judge uses your Claude Code
> login, and setting that key would switch it to pay-per-token billing.

---

## 🧠 How it works

```mermaid
flowchart LR
    subgraph Upload["📥 Upload pipeline"]
        direction TB
        U1[Validate<br/>real type, size, zip bombs] --> U2[Hash + dedupe]
        U2 --> U3[Extract text + images<br/>vision model reads figures]
        U3 --> U4[Structure-aware chunking]
        U4 --> U5[Embed · Cohere Embed 4]
        U5 --> U6[Store · Pinecone + Neon]
        U6 --> U7{OK?}
        U7 -- yes --> U8[✅ ready · 201]
        U7 -- no --> U9[↩️ roll back both]
    end

    subgraph Ask["💬 Ask pipeline"]
        direction TB
        A1[🛡️ Prompt Guard 2] --> A2[Embed question]
        A2 --> A3[Vector search<br/>user's namespace]
        A3 --> A4[Ready filter<br/>drop deleted docs]
        A4 --> A5{🛡️ Similarity gate}
        A5 -- too low --> R[🙅 Refusal, no LLM call]
        A5 -- pass --> A6[Generate · gpt-oss-120b<br/>streamed]
        A6 --> A7[🛡️ Citation + leak checks]
    end
```

<details>
<summary><b>🗺️ Full architecture diagram</b></summary>
<br/>
<p align="center"><img src="docs/images/architecture.png" alt="Full system architecture" width="720"/></p>
</details>

| Layer | Location | Job |
| --- | --- | --- |
| **API** | [main.py](backend/app/main.py) | Routes only: parse the request, call one service function, return |
| **Ingestion** | [ingestion/](backend/app/ingestion/) | Validate → extract → chunk → embed → store, rolling everything back if any step fails |
| **Ask flow** | [ask.py](backend/app/ask.py) | One code path behind both `/ask` and `/ask/stream` |
| **Retrieval** | [retrieval.py](backend/app/retrieval.py) | Embed the question, search Pinecone, keep chunks from ready documents, apply the relevance gate |
| **Generation** | [generation.py](backend/app/generation.py) | Prompt with numbered `<source>` tags; checks the stream for citations and refusals |
| **Guardrails** | [guardrails.py](backend/app/guardrails.py) | Prompt Guard on questions and uploads; canary and secret-leak check on output |
| **Clients** | [clients/](backend/app/clients/) | Cohere, Pinecone and Groq wrappers; one timeout and retry policy for all of them |
| **Data** | [db/](backend/app/db/), [migrations/](backend/migrations/) | Neon Postgres (users, documents, chunks, images, query logs) with Alembic |
| **Observability** | [observability.py](backend/app/observability.py), [monitoring.py](backend/app/monitoring.py), [tracing.py](backend/app/tracing.py) | Request ids, JSON logs, metrics, Langfuse traces |

### 🧩 Tech stack

| Concern | Choice |
| --- | --- |
| API | FastAPI (async), Pydantic, SQLAlchemy + asyncpg, Alembic, slowapi |
| Database | Neon serverless Postgres (source of truth) |
| Vector store | Pinecone serverless, 1536-d, cosine, one namespace per user |
| Embeddings | Cohere `embed-v4.0` (text and images in one vector space) |
| Answer model | Groq `openai/gpt-oss-120b` (streamed) |
| Vision | Groq `qwen/qwen3.8-27b` (figure descriptions, scanned-page text) |
| Safety | Groq `llama-prompt-guard-2-86m` |
| Frontend | Vite, React 18, TypeScript, Tailwind 4, TanStack Query |
| Evaluation | RAGAS with Qwen and Claude Opus as judges, plus custom retrieval metrics |
| Deployment | Docker on Render (API), Vercel (frontend) |

---

## 🔌 API

Interactive docs at **`/docs`** (Swagger UI). Every route except signup, login and health
requires `Authorization: Bearer <token>`. Each user sees only their own data.

| Method | Route | Result |
| :-: | --- | --- |
| `POST` | `/api/v1/auth/signup` | Create an account → 201 + token |
| `POST` | `/api/v1/auth/login` | Log in → 200 + token |
| `GET` | `/api/v1/auth/me` | The signed-in account |
| `POST` | `/api/v1/documents` | Upload and ingest a file → 201 once it is searchable |
| `GET` | `/api/v1/documents` | List your documents |
| `GET` | `/api/v1/documents/{id}` | One document |
| `DELETE` | `/api/v1/documents/{id}` | Delete the document and its vectors → 204 |
| `GET` | `/api/v1/chunks/{id}/image` | The image behind an image chunk |
| `POST` | `/api/v1/ask` | Question → answer with citations, or a refusal |
| `POST` | `/api/v1/ask/stream` | The same, streamed as Server-Sent Events |
| `POST` | `/api/v1/search` | Retrieval only, no LLM (debugging, evaluation) |
| `GET` | `/api/v1/metrics?days=7` | Your counts, refusal rate, p50/p95 latency, tokens, cost |
| `GET` | `/api/v1/health` | Database and vector store checks |

<details>
<summary><b>📡 Stream events, refusals and errors</b></summary>

**Stream events** (`/ask/stream`), in order:

```text
retrieved  →  token … token  →  citations  →  done
                     └── or: refusal   (replaces the last three)
                     └── or: error     (a service failed after the stream started)
```

**Refusals are answers, not errors:** HTTP 200 with `answerable: false` and a
`refusal_reason` of `no_documents`, `not_in_documents`, `off_topic`,
`prompt_injection` or `output_blocked`.

**Errors** always use one shape:

```json
{ "error": { "code": "...", "message": "...", "request_id": "...", "details": {} } }
```

**Documents with hidden instructions:** chunks that Prompt Guard flags at upload are kept
for audit but never used in answers. The upload response lists them in `warnings`.

</details>

<details>
<summary><b>💻 Try it with curl</b></summary>

```powershell
# Sign up once (afterwards use /auth/login) and keep the token
$TOKEN = (Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/v1/auth/signup `
  -ContentType "application/json" `
  -Body '{"email": "ann@example.com", "password": "correct horse"}').access_token

# Ask (JSON response includes input_tokens, output_tokens and cost_usd)
curl.exe -X POST http://127.0.0.1:8000/api/v1/ask -H "Authorization: Bearer $TOKEN" `
  -H "Content-Type: application/json" `
  -d '{\"question\": \"How many days of sick leave do staff get?\"}'

# Ask, streamed (-N prints events as they arrive)
curl.exe -N -X POST http://127.0.0.1:8000/api/v1/ask/stream -H "Authorization: Bearer $TOKEN" `
  -H "Content-Type: application/json" `
  -d '{\"question\": \"How many days of sick leave do staff get?\"}'
```

</details>

<p align="center">
  <img src="docs/images/swagger-overview.png" alt="Swagger UI overview" width="48%"/>
  &nbsp;
  <img src="docs/images/swagger-ask.png" alt="Swagger UI: the ask endpoint" width="48%"/>
</p>

---

## 📈 Evaluation

A fixed golden set of **30 English questions** (20 direct, 5 reworded or multi-part,
5 unanswerable) and **6 Urdu/Arabic questions**, run against a 10-document synthetic
corpus covering every format, through the exact production code path.

**Production config (B), as scored by each judge:**

| Metric | Qwen 3.8 judge | Opus 5.5 judge |
| --- | :-: | :-: |
| hit@5 (right source in the top 5) | **0.96** | **0.96** |
| Faithfulness (nothing invented) | 0.92 | **0.96** |
| Answer correctness | 0.86 | 0.86 |
| Refusal accuracy | **0.97** | **0.97** |
| Citation validity | **1.00** | **1.00** |
| Multilingual hit@5 | **1.00** | **1.00** |
| Latency p50 / p95 | 2.8 s / 3.5 s | 2.7 s / 3.5 s |

💰 About **$0.00015 per question**.

<details>
<summary><b>🔍 Takeaways</b></summary>

- **Retrieval isn't the bottleneck.** All chunking configs tie on this small corpus. Production keeps structure-aware chunking because it carries section context into every chunk, which matters more on long documents.
- **All 5 unanswerable questions are refused.** The similarity gate catches 3 without an LLM call; the model correctly refuses the other 2.
- **The one false refusal is deliberate.** Its answer sits in the same chunk as a planted injection paragraph, which the upload scan excludes. That is the safe default.
- **Every citation in every config is valid.**

</details>

Full results, method and limits: **[EVAL.md](EVAL.md)** · HTML reports:
[Qwen judge](docs/eval-report-qwen.html) · [Opus judge](docs/eval-report-opus.html) ·
How to rerun: [backend/evals/README.md](backend/evals/README.md)

---

## 🗂️ Project structure

```text
.
├── backend/
│   ├── app/
│   │   ├── main.py            # routes only
│   │   ├── ask.py             # one path for /ask and /ask/stream
│   │   ├── retrieval.py       # search, ready filter, relevance gate
│   │   ├── generation.py      # prompt + streamed citation/leak checks
│   │   ├── guardrails.py      # Prompt Guard, canary, secret leak
│   │   ├── ingestion/         # validate → extract → chunk → embed → store
│   │   ├── clients/           # Cohere, Pinecone, Groq + shared retry policy
│   │   ├── db/                # SQLAlchemy models and session
│   │   └── config.py          # every tuning value, with reasons
│   ├── migrations/            # Alembic
│   ├── evals/                 # golden set, corpus, metrics, judges, reports
│   ├── notebooks/             # 01–05: extract, chunk, embed, answer, eval preview
│   ├── tests/                 # unit, api, live, load (Locust)
│   └── Dockerfile
├── frontend/                  # Vite + React + TypeScript workspace
├── docs/                      # build plan, eval reports, images
├── DESIGN.md · EVAL.md · AI_USAGE.md
└── render.yaml                # Render blueprint for the API
```

---

## ☁️ Deployment

| Part | Platform | How |
| --- | --- | --- |
| API | **Render** | Blueprint from [render.yaml](render.yaml): Docker, health check on `/api/v1/health`, secrets set in the dashboard |
| Frontend | **Vercel** | [frontend/vercel.json](frontend/vercel.json); set `VITE_API_BASE_URL` to the API's URL |

After deploying the frontend, set `DEPLOYED_FRONTEND_ORIGIN` in
[config.py](backend/app/config.py) so the browser is allowed to call the API (CORS).

**Live URL:** *to be added.*

---

## 📖 Documentation

| Document | What's inside |
| --- | --- |
| 🏗️ [DESIGN.md](DESIGN.md) | Architecture, chunking, retrieval, guardrails, data model, trade-offs, scaling |
| 📊 [EVAL.md](EVAL.md) | Golden set, configs compared, both judges' results, what the numbers mean |
| 🤖 [AI_USAGE.md](AI_USAGE.md) | AI tools used to build the project, and the models and prompts inside the service |
| 🖥️ [frontend/README.md](frontend/README.md) | Frontend commands, layout and decisions |
| 🧭 [docs/build-plan.html](docs/build-plan.html) | The full plan, with every alternative that was compared |
