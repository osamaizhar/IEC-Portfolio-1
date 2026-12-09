"""FastAPI dependencies: database session, services and the current owner.

Why dependencies:
    Routes ask for what they need (`session`, `services`, `owner_id`) instead of
    building it, so tests can override any of them (fake services, SQLite database).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.ask import AskServices
from app.auth import user_id_from_token
from app.errors import NotAuthenticatedError
from app.ingestion.pipeline import IngestionServices

# auto_error=False: we raise our own 401 in the standard error shape. The scheme also
# adds the "Authorize" button to Swagger UI.
_bearer = HTTPBearer(auto_error=False, description="The access_token from signup or login.")


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """One database session per request, always closed afterwards."""
    async with request.app.state.session_factory() as session:
        yield session


def get_ingestion_services(request: Request) -> IngestionServices:
    """The ingestion services created at startup (or injected by tests)."""
    services: IngestionServices = request.app.state.ingestion_services
    return services


def get_ask_services(request: Request) -> AskServices:
    """The question-answering services created at startup (or injected by tests)."""
    services: AskServices = request.app.state.ask_services
    return services


def get_owner_id(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> uuid.UUID:
    """The signed-in user's id, from `Authorization: Bearer <token>` (401 otherwise).

    It is the owner of every document, vector namespace and log row the request touches.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise NotAuthenticatedError("Please log in to continue.")
    return user_id_from_token(credentials.credentials)


SessionDep = Annotated[AsyncSession, Depends(get_session)]
IngestionDep = Annotated[IngestionServices, Depends(get_ingestion_services)]
AskDep = Annotated[AskServices, Depends(get_ask_services)]
OwnerDep = Annotated[uuid.UUID, Depends(get_owner_id)]
