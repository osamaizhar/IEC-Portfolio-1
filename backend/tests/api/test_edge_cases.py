"""API tests for edge cases in the plan's table not covered elsewhere (Bonus G).

Unit tests already cover extraction limits, encodings, zip bombs and corrupt files one
format at a time; these check that the same cases reach the user as the right HTTP
status through the whole stack.
"""

from __future__ import annotations

import io
from typing import Any

import pytest
from httpx import AsyncClient

from app.ask import AskServices
from app.config import API_PREFIX
from app.ingestion import extract as extract_module
from app.ingestion.pipeline import IngestionServices
from tests.fakes import FakeGuard

DOCS = f"{API_PREFIX}/documents"
POLICY_MD = b"""# Leave policy

## Sick leave

Employees receive ten days of paid sick leave per calendar year after completing a
six-month probation period. Unused sick leave does not carry over to the next year.
"""


async def _upload(client: AsyncClient, name: str, data: bytes) -> Any:
    return await client.post(DOCS, files={"file": (name, io.BytesIO(data), "text/plain")})


async def test_document_over_the_page_limit_is_413(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fitz = pytest.importorskip("fitz")
    monkeypatch.setattr(extract_module, "MAX_PAGES", 2)
    pdf = fitz.open()
    for n in range(3):
        pdf.new_page().insert_text((72, 72), f"Page {n + 1} of a long report about revenue.")

    response = await client.post(
        DOCS, files={"file": ("long.pdf", io.BytesIO(pdf.tobytes()), "application/pdf")}
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "document_too_large"
    assert (await client.get(DOCS)).json()["count"] == 0  # nothing left behind


async def test_password_protected_pdf_is_400(client: AsyncClient) -> None:
    fitz = pytest.importorskip("fitz")
    pdf = fitz.open()
    pdf.new_page().insert_text((72, 72), "Confidential salary bands for 2026.")
    data = pdf.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="secret")

    response = await client.post(
        DOCS, files={"file": ("locked.pdf", io.BytesIO(data), "application/pdf")}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unreadable_file"


async def test_client_supplied_path_is_reduced_to_a_file_name(client: AsyncClient) -> None:
    response = await _upload(client, "../../etc/policy.md", POLICY_MD)

    assert response.status_code == 201
    assert response.json()["document"]["file_name"] == "policy.md"


async def test_non_english_text_and_question_round_trip(client: AsyncClient) -> None:
    """UTF-8 throughout: an Urdu document and question are stored and answered intact."""
    urdu = "# چھٹی کی پالیسی\n\nملازمین کو ہر سال دس دن کی بیماری کی چھٹی ملتی ہے۔ " * 3
    upload = await _upload(client, "policy-ur.md", urdu.encode())
    assert upload.status_code == 201, upload.text

    body = (
        await client.post(
            f"{API_PREFIX}/search", json={"question": "ملازمین کو کتنی بیماری کی چھٹی ملتی ہے"}
        )
    ).json()

    assert body["count"] >= 1
    assert "ملازمین" in body["chunks"][0]["text"]


async def test_guard_outage_when_asking_is_503(
    client: AsyncClient, ask_services: AskServices
) -> None:
    await _upload(client, "policy.md", POLICY_MD)
    guard = ask_services.guard
    assert isinstance(guard, FakeGuard)
    guard.fail = True

    response = await client.post(f"{API_PREFIX}/ask", json={"question": "How much sick leave?"})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "upstream_unavailable"


async def test_vision_outage_during_upload_rolls_back(
    client: AsyncClient, services: IngestionServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    fitz = pytest.importorskip("fitz")
    from PIL import Image

    from app.errors import UpstreamUnavailableError

    async def down(*_: Any, **__: Any) -> str:
        raise UpstreamUnavailableError("The groq service is unavailable right now.")

    monkeypatch.setattr(services.vision, "describe", down)
    pdf = fitz.open()
    pdf.new_page().insert_text((72, 72), "Quarterly report. Revenue grew in every region.")
    picture = io.BytesIO()
    Image.new("RGB", (600, 400), "white").save(picture, format="PNG")
    scanned = pdf.new_page()
    scanned.insert_image(scanned.rect, stream=picture.getvalue())

    response = await client.post(
        DOCS, files={"file": ("report.pdf", io.BytesIO(pdf.tobytes()), "application/pdf")}
    )

    assert response.status_code == 503
    assert (await client.get(DOCS)).json()["count"] == 0
