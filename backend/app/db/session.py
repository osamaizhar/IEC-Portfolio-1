"""Async database engine and sessions (SQLAlchemy + asyncpg on Neon Postgres).

Neon specifics handled here:
    - Neon gives a URL like `postgresql://...?sslmode=require&channel_binding=require`.
      asyncpg does not understand those query parameters, so they are removed and SSL is
      passed as `ssl="require"` instead.
    - Neon's pooled endpoint runs PgBouncer in transaction mode, where cached prepared
      statements break. Both caches are turned off (asyncpg's `statement_cache_size` and
      SQLAlchemy's `prepared_statement_cache_size`).
    - Neon scales to zero; `pool_pre_ping` re-checks a pooled connection before use so
      the first query after an idle period does not fail.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# Query parameters libpq understands but asyncpg rejects.
_LIBPQ_ONLY_PARAMS = {"sslmode", "channel_binding"}


def to_async_url(url: str) -> tuple[str, dict[str, Any]]:
    """Turn a Neon/libpq URL into an asyncpg URL plus the connect arguments it needs.

    Returns:
        (url for create_async_engine, connect_args dict)
    """
    parts = urlsplit(url)
    scheme = parts.scheme
    if scheme in ("postgres", "postgresql"):
        scheme = "postgresql+asyncpg"
    if not scheme.startswith("postgresql"):
        # Not Postgres (e.g. SQLite in tests): use as is.
        return url, {}

    query = dict(parse_qsl(parts.query))
    needs_ssl = query.get("sslmode", "") in {"require", "verify-ca", "verify-full"}
    for key in _LIBPQ_ONLY_PARAMS:
        query.pop(key, None)
    # Turn off SQLAlchemy's prepared statement cache (PgBouncer transaction mode).
    query["prepared_statement_cache_size"] = "0"

    connect_args: dict[str, Any] = {"statement_cache_size": 0}
    if needs_ssl:
        connect_args["ssl"] = "require"
    return urlunsplit(
        (scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    ), connect_args


def create_engine(url: str) -> AsyncEngine:
    """Create the async engine for the given database URL."""
    async_url, connect_args = to_async_url(url)
    if not async_url.startswith("postgresql"):
        return create_async_engine(async_url)  # SQLite in tests: no pool tuning needed
    return create_async_engine(
        async_url,
        connect_args=connect_args,
        pool_pre_ping=True,  # survive Neon scale-to-zero
        pool_size=5,  # a small pool is plenty for one API process
        max_overflow=5,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory; `expire_on_commit=False` lets us read objects after commit."""
    return async_sessionmaker(engine, expire_on_commit=False)


async def session_scope(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """Yield one session per request and always close it (FastAPI dependency helper)."""
    async with factory() as session:
        yield session
