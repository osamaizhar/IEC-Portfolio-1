"""Shared pytest fixtures: an isolated app with an in-memory database and fake services.

Each test gets a fresh SQLite database (same SQLAlchemy models as Postgres) and fresh
fakes, so tests never touch Neon, Pinecone, Cohere or Groq and never affect each other.

Clients:
    `client` is signed in (a fresh account, its token sent on every request), because
    every data route requires a user. `anon_client` sends no token (for 401 tests), and
    `make_client` signs in further accounts (for owner-isolation tests).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

# The app reads secrets lazily, but set harmless placeholders so importing config never
# fails in a clean environment and tests never use real keys.
for name in ("DATABASE_URL", "PINECONE_API_KEY", "COHERE_API_KEY", "GROQ_API_KEY"):
    os.environ.setdefault(name, "test-placeholder")
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-only-for-the-test-suite-0123456789")

from app.ask import AskServices  # noqa: E402 - must follow the env setup above
from app.config import API_PREFIX  # noqa: E402
from app.db.models import Base  # noqa: E402
from app.ingestion.pipeline import IngestionServices  # noqa: E402
from app.main import create_app, limiter  # noqa: E402
from tests.fakes import (  # noqa: E402
    FakeAnswerModel,
    FakeEmbedder,
    FakeGuard,
    FakeVectorStore,
    FakeVision,
)

# A value the output leak check must block (stands in for a real API key).
WATCHED_SECRET = "sk-test-secret-value-0123456789"
TEST_PASSWORD = "correct horse battery"

MakeClient = Callable[[str], Awaitable[AsyncClient]]


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """A fresh in-memory SQLite database with all tables and foreign keys enforced."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(dbapi_connection: Any, _: Any) -> None:
        # SQLite ignores ON DELETE CASCADE unless this pragma is on.
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
def services() -> IngestionServices:
    """Fresh fakes for every test."""
    return IngestionServices(
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore(),
        vision=FakeVision(),
        guard=FakeGuard(),
    )


@pytest.fixture
def ask_services(services: IngestionServices) -> AskServices:
    """Question-answering fakes sharing the ingestion fakes' embedder, store and guard."""
    return AskServices(
        embedder=services.embedder,
        vector_store=services.vector_store,
        guard=services.guard,
        llm=FakeAnswerModel(),
        watched_secrets=(WATCHED_SECRET,),
    )


@pytest.fixture
def app(engine: AsyncEngine, services: IngestionServices, ask_services: AskServices) -> FastAPI:
    """The real app, wired to the test database and fakes."""
    app = create_app()
    app.state.session_factory = async_sessionmaker(engine, expire_on_commit=False)
    app.state.ingestion_services = services
    app.state.ask_services = ask_services
    limiter.reset()  # rate-limit counters must not leak between tests
    return app


@pytest.fixture
async def make_client(app: FastAPI) -> AsyncIterator[MakeClient]:
    """Factory: sign up an account with this email and return a client that uses it."""
    async with AsyncExitStack() as stack:

        async def make(email: str) -> AsyncClient:
            http = await stack.enter_async_context(
                AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
            )
            response = await http.post(
                f"{API_PREFIX}/auth/signup", json={"email": email, "password": TEST_PASSWORD}
            )
            assert response.status_code == 201, response.text
            http.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
            return http

        yield make


@pytest.fixture
async def client(make_client: MakeClient) -> AsyncClient:
    """A signed-in client (most tests use this)."""
    return await make_client("owner@example.com")


@pytest.fixture
async def anon_client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """A client without a token."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
