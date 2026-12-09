"""API tests for the document endpoints: success paths and every expected failure.

They run the real FastAPI app, pipeline, extractors and chunker against an in-memory
database and fake external services (see conftest.py).
"""

from __future__ import annotations

import asyncio
import io
import uuid

import pytest
from httpx import AsyncClient

from app.config import API_PREFIX
from app.ingestion.pipeline import IngestionServices

DOCS = f"{API_PREFIX}/documents"

POLICY_MD = b"""# Leave policy

## Sick leave

Employees receive ten days of paid sick leave per calendar year after completing a
six-month probation period. Unused sick leave does not carry over to the next year.

## Annual leave

Employees receive twenty days of annual leave. Requests must be approved by a manager
at least two weeks in advance, except in emergencies.
"""


async def _upload(
    client: AsyncClient, name: str, data: bytes, mime: str = "application/octet-stream"
):
    return await client.post(DOCS, files={"file": (name, io.BytesIO(data), mime)})


async def test_upload_markdown_returns_201_and_stores_chunks(
    client: AsyncClient, services: IngestionServices
) -> None:
    response = await _upload(client, "policy.md", POLICY_MD, "text/markdown")

    assert response.status_code == 201, response.text
    body = response.json()
    document = body["document"]
    assert document["status"] == "ready"
    assert document["file_type"] == "md"
    assert document["chunk_count"] >= 1
    # Every chunk has a vector in the owner's namespace, tagged with the document id.
    assert len(services.vector_store.ids_for(document["id"])) == document["chunk_count"]
    assert response.headers["x-request-id"]


async def test_upload_csv_rows_become_column_value_chunks(
    client: AsyncClient, services: IngestionServices
) -> None:
    csv_bytes = b"Region,Quarter,Revenue\nNorth,Q3,1.2M\nSouth,Q3,0.8M\n"
    response = await _upload(client, "sales.csv", csv_bytes, "text/csv")

    assert response.status_code == 201, response.text
    embedded = services.embedder.document_calls[0][0]
    assert "Region: North; Quarter: Q3; Revenue: 1.2M" in embedded


async def test_duplicate_upload_returns_409_with_existing_id(client: AsyncClient) -> None:
    first = await _upload(client, "policy.md", POLICY_MD)
    second = await _upload(client, "copy-of-policy.md", POLICY_MD)

    assert second.status_code == 409
    error = second.json()["error"]
    assert error["code"] == "duplicate_document"
    assert error["details"]["existing_document_id"] == first.json()["document"]["id"]


async def test_identical_uploads_at_the_same_moment_store_one_document(
    client: AsyncClient,
) -> None:
    """Two requests race; the database's unique constraint decides: one 201, one 409."""
    first, second = await asyncio.gather(
        _upload(client, "policy.md", POLICY_MD), _upload(client, "same.md", POLICY_MD)
    )

    assert sorted([first.status_code, second.status_code]) == [201, 409]
    loser = first if first.status_code == 409 else second
    assert loser.json()["error"]["code"] == "duplicate_document"
    assert (await client.get(DOCS)).json()["count"] == 1


@pytest.mark.parametrize(
    ("name", "data", "status", "code"),
    [
        ("empty.txt", b"", 400, "empty_file"),
        ("program.exe", b"MZ\x90\x00\x03\x00\x00\x00binary", 415, "unsupported_file_type"),
        ("renamed.pdf", b"MZ\x90\x00 not really a pdf", 415, "unsupported_file_type"),
        (
            "legacy.doc",
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64,
            415,
            "unsupported_file_type",
        ),
        ("broken.docx", b"PK\x03\x04 this is not a real zip", 400, "unreadable_file"),
        ("blank.txt", b"   \n\n  ", 400, "no_extractable_text"),
    ],
)
async def test_bad_uploads_are_rejected_with_the_right_status(
    client: AsyncClient, name: str, data: bytes, status: int, code: str
) -> None:
    response = await _upload(client, name, data)

    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


async def test_oversized_upload_returns_413(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_UPLOAD_BYTES", 10)
    response = await _upload(client, "big.txt", b"x" * 100)

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "file_too_large"


async def test_failed_embedding_returns_503_and_leaves_nothing_behind(
    client: AsyncClient, services: IngestionServices
) -> None:
    services.embedder.fail = True  # type: ignore[attr-defined]
    response = await _upload(client, "policy.md", POLICY_MD)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "upstream_unavailable"
    listing = await client.get(DOCS)
    assert listing.json()["count"] == 0  # the half-made document was rolled back
    store = services.vector_store
    assert all(not records for records in store.namespaces.values())  # type: ignore[attr-defined]


async def test_list_and_get_documents(client: AsyncClient) -> None:
    created = (await _upload(client, "policy.md", POLICY_MD)).json()["document"]

    listing = await client.get(DOCS)
    one = await client.get(f"{DOCS}/{created['id']}")

    assert listing.status_code == 200
    assert listing.json()["count"] == 1
    assert one.status_code == 200
    assert one.json()["file_name"] == "policy.md"


async def test_get_unknown_document_returns_404(client: AsyncClient) -> None:
    response = await client.get(f"{DOCS}/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "document_not_found"


async def test_invalid_document_id_returns_422(client: AsyncClient) -> None:
    response = await client.get(f"{DOCS}/not-a-uuid")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


async def test_delete_removes_rows_and_vectors(
    client: AsyncClient, services: IngestionServices
) -> None:
    created = (await _upload(client, "policy.md", POLICY_MD)).json()["document"]

    deleted = await client.delete(f"{DOCS}/{created['id']}")
    again = await client.delete(f"{DOCS}/{created['id']}")

    assert deleted.status_code == 204
    assert services.vector_store.ids_for(created["id"]) == []
    assert (await client.get(f"{DOCS}/{created['id']}")).status_code == 404
    assert again.status_code == 404


async def test_pdf_with_scanned_page_creates_an_image_chunk(
    client: AsyncClient, services: IngestionServices
) -> None:
    fitz = pytest.importorskip("fitz")
    from PIL import Image

    pdf = fitz.open()
    text_page = pdf.new_page()
    text_page.insert_text((72, 72), "Quarterly report. Revenue grew in every region this year.")
    scanned = pdf.new_page()  # a page that is only a picture, like a scan
    picture = io.BytesIO()
    Image.new("RGB", (600, 400), "white").save(picture, format="PNG")
    scanned.insert_image(scanned.rect, stream=picture.getvalue())
    data = pdf.tobytes()

    response = await _upload(client, "report.pdf", data, "application/pdf")

    assert response.status_code == 201, response.text
    document = response.json()["document"]
    assert document["image_count"] == 1
    assert services.vision.calls == 1  # type: ignore[attr-defined]
    image_chunk_id = f"{document['id']}:{document['chunk_count'] - 1:05d}"
    image = await client.get(f"{API_PREFIX}/chunks/{image_chunk_id}/image")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/webp"


async def test_health_reports_database_ok(client: AsyncClient) -> None:
    response = await client.get(f"{API_PREFIX}/health")

    assert response.status_code == 200
    assert response.json()["checks"]["database"] == "ok"
