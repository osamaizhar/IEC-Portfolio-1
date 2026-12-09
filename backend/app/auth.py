"""Accounts and login tokens (Bonus A): signup, login and the current-user check.

How it works:
    - Passwords are hashed with Argon2id (pwdlib), the current OWASP recommendation:
      slow and memory-hard, so a stolen hash is expensive to crack. The password
      itself is never stored or logged.
    - Login returns a JWT (signed with JWT_SECRET, HS256) whose `sub` is the user id.
      Every protected route reads `Authorization: Bearer <token>`; the user id in it
      becomes the `owner_id` that scopes documents, vectors (the Pinecone namespace)
      and metrics. Tokens are stateless: no session table, no lookup per request.
    - Unknown email and wrong password give the same 401 and take about the same
      time (a dummy hash is verified), so the API cannot be used to find accounts.
"""

from __future__ import annotations

import time
import uuid
from functools import lru_cache

import jwt
from pwdlib import PasswordHash
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import ACCESS_TOKEN_TTL_SECONDS, JWT_ALGORITHM, get_settings
from app.db.models import User
from app.errors import EmailTakenError, InvalidCredentialsError, NotAuthenticatedError

# Argon2id with pwdlib's recommended parameters.
_hasher = PasswordHash.recommended()


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    """A hash to verify against when the email is unknown (equal timing, see above)."""
    return _hasher.hash("not-a-real-password-just-for-timing")


def normalise_email(email: str) -> str:
    """One spelling per address: trimmed and lower-cased."""
    return email.strip().lower()


def create_access_token(
    user_id: uuid.UUID, ttl_seconds: int = ACCESS_TOKEN_TTL_SECONDS
) -> tuple[str, int]:
    """A signed token for this user. Returns (token, lifetime in seconds)."""
    now = int(time.time())
    claims = {"sub": str(user_id), "iat": now, "exp": now + ttl_seconds}
    secret = get_settings().jwt_secret.get_secret_value()
    return jwt.encode(claims, secret, algorithm=JWT_ALGORITHM), ttl_seconds


def user_id_from_token(token: str) -> uuid.UUID:
    """Verify signature and expiry, then return the user id.

    Raises:
        NotAuthenticatedError: forged, malformed or expired token.
    """
    secret = get_settings().jwt_secret.get_secret_value()
    try:
        # `algorithms` is a fixed list: a token cannot pick its own (e.g. "none").
        claims = jwt.decode(
            token, secret, algorithms=[JWT_ALGORITHM], options={"require": ["exp", "sub"]}
        )
        return uuid.UUID(claims["sub"])
    except jwt.ExpiredSignatureError as exc:
        raise NotAuthenticatedError("Your session has expired. Please log in again.") from exc
    except (jwt.InvalidTokenError, ValueError) as exc:
        raise NotAuthenticatedError("Please log in to continue.") from exc


async def signup(session: AsyncSession, email: str, password: str) -> User:
    """Create an account. Raises EmailTakenError (409) if the email is registered."""
    email = normalise_email(email)
    if await session.scalar(select(User.id).where(User.email == email)) is not None:
        raise EmailTakenError("An account with this email already exists.")
    user = User(email=email, password_hash=_hasher.hash(password))
    session.add(user)
    try:
        await session.commit()
    except IntegrityError as exc:  # two signups for one email at the same moment
        await session.rollback()
        raise EmailTakenError("An account with this email already exists.") from exc
    return user


async def login(session: AsyncSession, email: str, password: str) -> User:
    """Check the password. Raises InvalidCredentialsError (401) on any mismatch."""
    user = await session.scalar(select(User).where(User.email == normalise_email(email)))
    if user is None:
        _hasher.verify(password, _dummy_hash())  # same work as a real check
        raise InvalidCredentialsError("Incorrect email or password.")
    if not _hasher.verify(password, user.password_hash):
        raise InvalidCredentialsError("Incorrect email or password.")
    return user


async def get_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    """The account behind a valid token (401 if it no longer exists)."""
    user = await session.get(User, user_id)
    if user is None:
        raise NotAuthenticatedError("Please log in to continue.")
    return user
