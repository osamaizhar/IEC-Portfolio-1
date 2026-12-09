"""FastAPI application: routes, middleware and startup. No business logic lives here.

Each route parses the request, calls one service function and returns its result.
Run locally from the repo root:
    uvicorn app.main:app --app-dir backend --reload
Swagger UI: http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import PurePath
from typing import Annotated

from fastapi import APIRouter, FastAPI, File, Query, Request, Response, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select, text
from sse_starlette.sse import EventSourceResponse

from app import ask, auth, monitoring, tracing
from app.config import (
    API_PREFIX,
    CORS_ORIGINS,
    MAX_UPLOAD_BYTES,
    METRICS_DEFAULT_DAYS,
    METRICS_MAX_DAYS,
    RATE_LIMIT_ASK,
    RATE_LIMIT_AUTH,
    RATE_LIMIT_UPLOAD,
    RETRIEVAL_TOP_K,
    SSE_PING_SECONDS,
    UPLOAD_READ_CHUNK_BYTES,
    get_settings,
)
from app.db.models import Chunk, ChunkImage, Document
from app.db.session import create_engine, create_session_factory
from app.deps import AskDep, IngestionDep, OwnerDep, SessionDep
from app.errors import (
    AppError,
    DocumentNotFoundError,
    FileTooLargeError,
    register_error_handlers,
)
from app.ingestion import pipeline
from app.observability import RequestContextMiddleware, configure_logging
from app.retrieval import retrieve
from app.schemas import (
    AskRequest,
    AskResponse,
    DocumentListOut,
    DocumentOut,
    HealthOut,
    LoginRequest,
    MetricsOut,
    SearchRequest,
    SearchResponse,
    SignupRequest,
    TokenOut,
    UploadResponse,
    UserOut,
    error_responses,
)

# Rate limits are per client IP address and set on each costly route with @limiter.limit.
limiter = Limiter(key_func=get_remote_address)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create the real database engine and API clients once, at startup.

    Tests skip this by setting `app.state.session_factory`,
    `app.state.ingestion_services` and `app.state.ask_services` before the app starts.
    """
    if getattr(app.state, "session_factory", None) is None:
        # Imported here so tests never need vendor SDK credentials.
        from app.clients.cohere_embedder import CohereEmbedder
        from app.clients.groq_models import (
            GroqAnswerModel,
            GroqInjectionGuard,
            GroqVisionDescriber,
            make_groq_client,
        )
        from app.clients.pinecone_store import PineconeVectorStore

        settings = get_settings()
        engine = create_engine(settings.database_url.get_secret_value())
        app.state.session_factory = create_session_factory(engine)
        vector_store = PineconeVectorStore(settings.pinecone_api_key.get_secret_value())
        await vector_store.ensure_index()
        groq = make_groq_client(settings.groq_api_key.get_secret_value())
        embedder = CohereEmbedder(settings.cohere_api_key.get_secret_value())
        app.state.ingestion_services = pipeline.IngestionServices(
            embedder=embedder,
            vector_store=vector_store,
            vision=GroqVisionDescriber(groq),
            guard=GroqInjectionGuard(groq),
        )
        app.state.ask_services = ask.AskServices(
            embedder=embedder,
            vector_store=vector_store,
            guard=GroqInjectionGuard(groq),
            llm=GroqAnswerModel(groq),
            watched_secrets=tuple(settings.secret_values()),
        )
        tracing.init_from_settings(settings)  # Langfuse, only when both keys are set
        yield
        tracing.shutdown()  # flush buffered spans before the process exits
        await engine.dispose()
    else:
        yield


async def _read_upload(upload: UploadFile) -> bytes:
    """Read the upload in pieces and stop as soon as it passes the size limit."""
    buffer = bytearray()
    while piece := await upload.read(UPLOAD_READ_CHUNK_BYTES):
        buffer.extend(piece)
        if len(buffer) > MAX_UPLOAD_BYTES:
            raise FileTooLargeError(
                f"The file is larger than the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit."
            )
    return bytes(buffer)


router = APIRouter(prefix=API_PREFIX)


@router.post(
    "/documents",
    status_code=status.HTTP_201_CREATED,
    response_model=UploadResponse,
    responses=error_responses(400, 401, 409, 413, 415, 422, 429, 502, 503),
    tags=["documents"],
    summary="Upload and ingest a document",
    description=(
        "Accepts PDF, DOCX, PPTX, XLSX, CSV, HTML, TXT or MD up to 20 MB. Returns 201 only "
        "when the document is fully searchable (text chunks plus described images)."
    ),
)
@limiter.limit(RATE_LIMIT_UPLOAD)
async def upload_document(
    request: Request,  # required by the rate limiter
    session: SessionDep,
    services: IngestionDep,
    owner_id: OwnerDep,
    file: Annotated[UploadFile, File(description="The document to upload.")],
) -> UploadResponse:
    data = await _read_upload(file)
    # Keep only the base name: never trust a client-supplied path.
    file_name = PurePath(file.filename or "upload").name[:255] or "upload"
    span = tracing.start_trace(
        "ingest",
        request_id=getattr(request.state, "request_id", None),
        user_id=str(owner_id),
        tags=["upload"],
        metadata={"size_bytes": len(data), "file_name": tracing.content(file_name)},
    )
    try:
        outcome = await pipeline.ingest_document(
            session, services, owner_id, file_name, data, span=span
        )
        document = outcome.document
        span.update(
            metadata={
                "document_id": str(document.id),
                "file_type": document.file_type,
                "pages": document.page_count,
                "chunks": document.chunk_count,
                "images": document.image_count,
                "flagged_chunks": document.flagged_chunk_count,
                "warnings": len(outcome.warnings),
            }
        )
    except AppError as exc:
        span.update(error=exc.code)  # the stable error code, never the message
        raise
    finally:
        span.end()
    return UploadResponse(
        document=DocumentOut.model_validate(outcome.document),
        skipped_units=outcome.skipped_units,
        warnings=outcome.warnings,
    )


@router.get(
    "/documents",
    response_model=DocumentListOut,
    responses=error_responses(401, 429),
    tags=["documents"],
    summary="List my documents",
)
async def list_documents(session: SessionDep, owner_id: OwnerDep) -> DocumentListOut:
    documents = await pipeline.list_documents(session, owner_id)
    return DocumentListOut(
        count=len(documents), documents=[DocumentOut.model_validate(d) for d in documents]
    )


@router.get(
    "/documents/{document_id}",
    response_model=DocumentOut,
    responses=error_responses(401, 404, 422),
    tags=["documents"],
    summary="Get one document",
)
async def get_document(
    document_id: uuid.UUID, session: SessionDep, owner_id: OwnerDep
) -> DocumentOut:
    return DocumentOut.model_validate(await pipeline.get_document(session, owner_id, document_id))


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(401, 404, 422, 503),
    tags=["documents"],
    summary="Delete a document and all its vectors",
)
async def delete_document(
    document_id: uuid.UUID, session: SessionDep, services: IngestionDep, owner_id: OwnerDep
) -> Response:
    await pipeline.delete_document(session, services, owner_id, document_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/chunks/{chunk_id}/image",
    responses={200: {"content": {"image/webp": {}}}, **error_responses(401, 404)},
    tags=["documents"],
    summary="The image behind an image chunk (for the evidence panel)",
)
async def get_chunk_image(chunk_id: str, session: SessionDep, owner_id: OwnerDep) -> Response:
    image = await session.scalar(
        select(ChunkImage)
        .join(Chunk, Chunk.id == ChunkImage.chunk_id)
        .join(Document, Document.id == Chunk.document_id)
        .where(ChunkImage.chunk_id == chunk_id, Document.owner_id == owner_id)
    )
    if image is None:
        raise DocumentNotFoundError("Image not found.")
    return Response(
        content=image.data,
        media_type="image/webp",
        headers={"Cache-Control": "private, max-age=3600"},  # images never change
    )


_ASK_DESCRIPTION = (
    "Answers only from your ready documents, citing every claim as [n]. A refusal "
    "(no documents, not in your documents, off-topic, prompt injection, blocked output) "
    "is a correct result and also returns 200, with `answerable: false` and a "
    "`refusal_reason`."
)


@router.post(
    "/ask",
    response_model=AskResponse,
    responses=error_responses(401, 404, 422, 429, 502, 503),
    tags=["ask"],
    summary="Ask a question (JSON answer with citations)",
    description=_ASK_DESCRIPTION,
)
@limiter.limit(RATE_LIMIT_ASK)
async def ask_question(
    request: Request, body: AskRequest, session: SessionDep, services: AskDep, owner_id: OwnerDep
) -> AskResponse:
    request_id = getattr(request.state, "request_id", None)
    trace = monitoring.QueryTrace.begin(owner_id, "ask", request_id)
    try:
        prepared = await ask.prepare(
            session, services, owner_id, body.question, body.document_ids, trace
        )
        # Same event stream as /ask/stream, collected into one response.
        return await ask.collect(ask.events(services, prepared, request_id, trace.started, trace))
    except AppError as exc:
        trace.failed(exc.code)
        raise
    except Exception:
        trace.failed("internal_error")
        raise
    finally:
        await monitoring.record(request.app.state.session_factory, trace)


@router.post(
    "/ask/stream",
    response_class=EventSourceResponse,
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "Server-Sent Events"},
        **error_responses(401, 404, 422, 429, 502, 503),
    },
    tags=["ask"],
    summary="Ask a question (answer streamed as Server-Sent Events)",
    description=_ASK_DESCRIPTION
    + " Events in order: `retrieved`, `token` (many), `citations`, `done`; or `refusal` "
    "in place of the last three; or `error` if a service fails after the stream started. "
    "Errors before the stream starts are normal JSON error responses.",
)
@limiter.limit(RATE_LIMIT_ASK)
async def ask_question_stream(
    request: Request, body: AskRequest, session: SessionDep, services: AskDep, owner_id: OwnerDep
) -> EventSourceResponse:
    request_id = getattr(request.state, "request_id", None)
    trace = monitoring.QueryTrace.begin(owner_id, "ask_stream", request_id)
    factory = request.app.state.session_factory
    # Guard, retrieval and the relevance gate run here, before the stream opens, so
    # their failures still get a real HTTP status (e.g. 503) instead of an error event.
    try:
        prepared = await ask.prepare(
            session, services, owner_id, body.question, body.document_ids, trace
        )
    except AppError as exc:
        trace.failed(exc.code)
        await monitoring.record(factory, trace)
        raise

    async def log_when_finished(finished: monitoring.QueryTrace) -> None:
        await monitoring.record(factory, finished)

    return EventSourceResponse(
        ask.sse_events(
            ask.events(services, prepared, request_id, trace.started, trace),
            request_id,
            trace,
            log_when_finished,
        ),
        ping=SSE_PING_SECONDS,
    )


@router.post(
    "/search",
    response_model=SearchResponse,
    responses=error_responses(401, 404, 422, 429, 502, 503),
    tags=["ask"],
    summary="Retrieval only, no LLM (debugging and evaluation)",
)
@limiter.limit(RATE_LIMIT_ASK)
async def search(
    request: Request,
    body: SearchRequest,
    session: SessionDep,
    services: AskDep,
    owner_id: OwnerDep,
) -> SearchResponse:
    chunks = await retrieve(
        session,
        services.embedder,
        services.vector_store,
        owner_id,
        body.question,
        body.document_ids,
        limit=RETRIEVAL_TOP_K,  # all candidates, so the eval can score hit@8
    )
    return SearchResponse(count=len(chunks), chunks=[ask.source_chunk_out(c) for c in chunks])


# ── Accounts (Bonus A) ──────────────────────────────────────────────────────────
def _token_out(user_id: uuid.UUID, user: UserOut) -> TokenOut:
    token, expires_in = auth.create_access_token(user_id)
    return TokenOut(access_token=token, expires_in=expires_in, user=user)


@router.post(
    "/auth/signup",
    status_code=status.HTTP_201_CREATED,
    response_model=TokenOut,
    responses=error_responses(409, 422, 429),
    tags=["auth"],
    summary="Create an account (returns a login token)",
)
@limiter.limit(RATE_LIMIT_AUTH)
async def signup(request: Request, body: SignupRequest, session: SessionDep) -> TokenOut:
    user = await auth.signup(session, body.email, body.password)
    return _token_out(user.id, UserOut.model_validate(user))


@router.post(
    "/auth/login",
    response_model=TokenOut,
    responses=error_responses(401, 422, 429),
    tags=["auth"],
    summary="Log in (returns a login token)",
)
@limiter.limit(RATE_LIMIT_AUTH)
async def login(request: Request, body: LoginRequest, session: SessionDep) -> TokenOut:
    user = await auth.login(session, body.email, body.password)
    return _token_out(user.id, UserOut.model_validate(user))


@router.get(
    "/auth/me",
    response_model=UserOut,
    responses=error_responses(401),
    tags=["auth"],
    summary="The signed-in account",
)
async def me(session: SessionDep, owner_id: OwnerDep) -> UserOut:
    return UserOut.model_validate(await auth.get_user(session, owner_id))


# ── Monitoring (Bonus C) ────────────────────────────────────────────────────────
@router.get(
    "/metrics",
    response_model=MetricsOut,
    responses=error_responses(401, 422),
    tags=["monitoring"],
    summary="My question statistics: volume, refusals, latency, tokens and cost",
)
async def get_metrics(
    session: SessionDep,
    owner_id: OwnerDep,
    days: Annotated[int, Query(ge=1, le=METRICS_MAX_DAYS)] = METRICS_DEFAULT_DAYS,
) -> MetricsOut:
    return await monitoring.metrics(session, owner_id, days)


@router.get(
    "/health", response_model=HealthOut, tags=["health"], summary="Liveness and dependency checks"
)
async def health(request: Request, session: SessionDep) -> JSONResponse:
    checks: dict[str, str] = {}
    try:
        await session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:  # report, don't crash: this endpoint exists to show failures
        checks["database"] = "unavailable"
    store = request.app.state.ingestion_services.vector_store
    if hasattr(store, "ping"):
        try:
            await store.ping()
            checks["vector_store"] = "ok"
        except Exception:
            checks["vector_store"] = "unavailable"
    healthy = all(value == "ok" for value in checks.values())
    body = HealthOut(status="ok" if healthy else "degraded", checks=checks)
    return JSONResponse(status_code=200 if healthy else 503, content=body.model_dump())


def create_app() -> FastAPI:
    """Build the FastAPI app (a factory, so tests can create isolated instances)."""
    configure_logging()
    app = FastAPI(
        title="Production RAG Service",
        version="0.1.0",
        description="Upload documents (8 formats, with images) and ask questions answered "
        "with citations from your own documents.",
        lifespan=_lifespan,
    )
    app.state.limiter = limiter
    app.state.session_factory = None
    register_error_handlers(app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )
    app.add_middleware(RequestContextMiddleware)  # outermost: wraps every request
    app.include_router(router)
    return app


app = create_app()
