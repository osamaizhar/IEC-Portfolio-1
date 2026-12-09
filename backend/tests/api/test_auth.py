"""API tests for accounts and access control (Bonus A).

What must hold:
    - Signup and login return a working token; /auth/me shows the account.
    - Bad credentials are a 401 with one message whether the email exists or not.
    - Every data route refuses a missing, forged, malformed or expired token (401 with
      `WWW-Authenticate: Bearer`); /health stays public.
    - Users are isolated: one user can never see, delete, search or ask about another
      user's documents, and their vectors live in different Pinecone namespaces.
"""

from __future__ import annotations

import io
import uuid
from typing import Any

import jwt
import pytest
from httpx import AsyncClient

from app.auth import create_access_token
from app.config import API_PREFIX, JWT_ALGORITHM, PASSWORD_MIN_CHARS
from app.ingestion.pipeline import IngestionServices, namespace_for
from tests.conftest import TEST_PASSWORD, MakeClient
from tests.fakes import FakeVectorStore

AUTH = f"{API_PREFIX}/auth"
POLICY_MD = b"""# Leave policy

Employees receive ten days of paid sick leave per calendar year after completing a
six-month probation period. Unused sick leave does not carry over to the next year.
"""


async def _signup(http: AsyncClient, email: str, password: str = TEST_PASSWORD) -> Any:
    return await http.post(f"{AUTH}/signup", json={"email": email, "password": password})


async def _upload(http: AsyncClient) -> dict[str, Any]:
    response = await http.post(
        f"{API_PREFIX}/documents",
        files={"file": ("policy.md", io.BytesIO(POLICY_MD), "text/markdown")},
    )
    assert response.status_code == 201, response.text
    document: dict[str, Any] = response.json()["document"]
    return document


# ── signup, login, me ────────────────────────────────────────────────────────────
async def test_signup_returns_a_token_that_works(anon_client: AsyncClient) -> None:
    response = await _signup(anon_client, "  Ann@Example.COM ")

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] > 0
    assert body["user"]["email"] == "ann@example.com"  # trimmed and lower-cased
    me = await anon_client.get(
        f"{AUTH}/me", headers={"Authorization": f"Bearer {body['access_token']}"}
    )
    assert me.status_code == 200
    # (created_at is compared loosely: SQLite drops the timezone on read, Postgres keeps it)
    assert {k: me.json()[k] for k in ("id", "email")} == {
        k: body["user"][k] for k in ("id", "email")
    }


async def test_login_with_the_right_password(anon_client: AsyncClient) -> None:
    await _signup(anon_client, "ann@example.com")

    response = await anon_client.post(
        f"{AUTH}/login", json={"email": "ANN@example.com", "password": TEST_PASSWORD}
    )

    assert response.status_code == 200
    assert response.json()["user"]["email"] == "ann@example.com"


async def test_same_email_twice_is_409(anon_client: AsyncClient) -> None:
    await _signup(anon_client, "ann@example.com")

    response = await _signup(anon_client, "ANN@example.com")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_taken"


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("ann@example.com", "wrong password"),  # wrong password
        ("nobody@example.com", TEST_PASSWORD),  # unknown email
    ],
    ids=["wrong-password", "unknown-email"],
)
async def test_bad_credentials_are_401_with_one_message(
    anon_client: AsyncClient, email: str, password: str
) -> None:
    await _signup(anon_client, "ann@example.com")

    response = await anon_client.post(f"{AUTH}/login", json={"email": email, "password": password})

    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "invalid_credentials"
    # Identical text for both cases, so the API cannot tell which emails exist.
    assert error["message"] == "Incorrect email or password."


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "not-an-email", "password": TEST_PASSWORD},
        {"email": "ann@example.com", "password": "x" * (PASSWORD_MIN_CHARS - 1)},
        {"email": "ann@example.com"},
    ],
    ids=["bad-email", "short-password", "missing-password"],
)
async def test_invalid_signup_is_422(anon_client: AsyncClient, payload: dict[str, str]) -> None:
    response = await anon_client.post(f"{AUTH}/signup", json=payload)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


async def test_login_is_rate_limited(anon_client: AsyncClient) -> None:
    """Password guessing is slowed down: 10 attempts a minute per client."""
    statuses = [
        (
            await anon_client.post(
                f"{AUTH}/login", json={"email": "a@example.com", "password": "guess"}
            )
        ).status_code
        for _ in range(11)
    ]

    assert statuses[:10] == [401] * 10
    assert statuses[10] == 429


# ── protected routes ─────────────────────────────────────────────────────────────
_PROTECTED: list[tuple[str, str]] = [
    ("GET", "/documents"),
    ("POST", "/documents"),
    ("GET", f"/documents/{uuid.uuid4()}"),
    ("DELETE", f"/documents/{uuid.uuid4()}"),
    ("GET", "/chunks/x:00000/image"),
    ("POST", "/ask"),
    ("POST", "/ask/stream"),
    ("POST", "/search"),
    ("GET", "/metrics"),
    ("GET", "/auth/me"),
]


def _forged_token() -> str:
    """Correct shape, wrong signing key."""
    return jwt.encode({"sub": str(uuid.uuid4()), "exp": 9_999_999_999}, "x" * 40, JWT_ALGORITHM)


@pytest.mark.parametrize(("method", "path"), _PROTECTED)
@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "Bearer not-a-jwt",
        "Basic dXNlcjpwYXNz",
        "forged",
        "expired",
    ],
    ids=["missing", "malformed", "wrong-scheme", "forged", "expired"],
)
async def test_protected_routes_need_a_valid_token(
    anon_client: AsyncClient, method: str, path: str, authorization: str | None
) -> None:
    if authorization == "forged":
        authorization = f"Bearer {_forged_token()}"
    elif authorization == "expired":
        authorization = f"Bearer {create_access_token(uuid.uuid4(), ttl_seconds=-10)[0]}"
    headers = {"Authorization": authorization} if authorization else {}

    response = await anon_client.request(method, f"{API_PREFIX}{path}", headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "not_authenticated"
    assert response.headers["www-authenticate"] == "Bearer"


async def test_expired_token_says_so(anon_client: AsyncClient) -> None:
    token = create_access_token(uuid.uuid4(), ttl_seconds=-10)[0]

    response = await anon_client.get(
        f"{API_PREFIX}/documents", headers={"Authorization": f"Bearer {token}"}
    )

    assert "expired" in response.json()["error"]["message"]


async def test_health_is_public(anon_client: AsyncClient) -> None:
    assert (await anon_client.get(f"{API_PREFIX}/health")).status_code == 200


# ── isolation between users ──────────────────────────────────────────────────────
async def test_users_cannot_reach_each_others_documents(
    make_client: MakeClient, services: IngestionServices
) -> None:
    alice = await make_client("alice@example.com")
    bob = await make_client("bob@example.com")
    document = await _upload(alice)
    doc_url = f"{API_PREFIX}/documents/{document['id']}"

    assert (await bob.get(f"{API_PREFIX}/documents")).json()["count"] == 0
    assert (await bob.get(doc_url)).status_code == 404  # 404, not 403: ids can't be probed
    assert (await bob.delete(doc_url)).status_code == 404
    asked = await bob.post(f"{API_PREFIX}/ask", json={"question": "How much sick leave?"})
    assert asked.json()["refusal_reason"] == "no_documents"
    filtered = await bob.post(
        f"{API_PREFIX}/ask",
        json={"question": "How much sick leave?", "document_ids": [document["id"]]},
    )
    assert filtered.status_code == 404
    searched = await bob.post(f"{API_PREFIX}/search", json={"question": "sick leave"})
    assert searched.json()["count"] == 0
    # Alice still has her document, and her vectors live in her own namespace.
    assert (await alice.get(doc_url)).status_code == 200
    alice_id = uuid.UUID((await alice.get(f"{AUTH}/me")).json()["id"])
    bob_id = uuid.UUID((await bob.get(f"{AUTH}/me")).json()["id"])
    store = services.vector_store
    assert isinstance(store, FakeVectorStore)
    assert store.namespaces[namespace_for(alice_id)]
    assert namespace_for(bob_id) not in store.namespaces
