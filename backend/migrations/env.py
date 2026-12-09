"""Alembic environment: runs migrations against the database in DATABASE_URL (async).

Why Alembic:
    Schema changes are versioned files reviewed like code, and `alembic upgrade head`
    brings any database (Neon dev, Neon prod) to the same schema.
"""

from __future__ import annotations

import asyncio

from alembic import context
from sqlalchemy.engine import Connection

from app.config import get_settings
from app.db.models import Base
from app.db.session import create_engine

target_metadata = Base.metadata


def _run(connection: Connection) -> None:
    """Configure Alembic on a live connection and apply pending migrations."""
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def _run_async() -> None:
    """Open an async engine with the same Neon settings as the app and migrate."""
    engine = create_engine(get_settings().database_url.get_secret_value())
    async with engine.connect() as connection:
        await connection.run_sync(_run)
    await engine.dispose()


if context.is_offline_mode():
    raise SystemExit(
        "Offline (SQL script) mode is not used in this project; run `alembic upgrade head`."
    )
asyncio.run(_run_async())
