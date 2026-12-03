"""API tests: real routes and database, temporary storage, fake LLM.

TestClient runs background tasks before returning, so right after a POST
the processing is already done: a GET shows the final status.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from invoice_extractor.api.app import create_app
from invoice_extractor.api.dependencies import (
    get_extractor,
    get_session_factory,
    get_settings,
    get_storage,
)
from invoice_extractor.config import Settings
from invoice_extractor.db import repository
from invoice_extractor.extraction.base import ExtractionError

PNG = ("invoice.png", b"fake png bytes", "image/png")


@pytest.fixture
def app(session_factory, storage, fake_extractor):
    app = create_app()
    # Replace the real database, folder and LLM with the test ones.
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_extractor] = lambda: fake_extractor
    return app


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


def new_tenant(session_factory, name: str) -> dict[str, str]:
    """Create a tenant and return the headers to call the API as it."""
    with session_factory.begin() as session:
        _, api_key = repository.create_tenant(session, name)
    return {"X-API-Key": api_key}


@pytest.fixture
def acme(session_factory):
    return new_tenant(session_factory, "Acme")


@pytest.fixture
def beta(session_factory):
    return new_tenant(session_factory, "Beta")


def upload(client, headers, file=PNG):
    return client.post("/documents", headers=headers, files={"file": file})


# --- Health and authentication -----------------------------------------------


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_missing_api_key_is_rejected(client):
    assert client.get("/documents").status_code == 401


def test_wrong_api_key_is_rejected(client, acme):
    assert client.get("/documents", headers={"X-API-Key": "wrong"}).status_code == 401


# --- Upload ------------------------------------------------------------------


def test_upload_is_accepted_and_processed(client, acme, storage):
    response = upload(client, acme)

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "pending"  # the response is sent before processing
    assert response.headers["Location"] == f"/documents/{body['id']}"
    assert body["filename"] == "invoice.png"
    assert body["content_type"] == "image/png"
    assert "storage_key" not in body  # internal columns are not exposed

    document = client.get(f"/documents/{body['id']}", headers=acme).json()
    assert document["status"] == "completed"
    assert document["extracted_data"]["total"] == "14160.00"
    assert document["issues"] == []
    assert document["model"] == "fake-model"


def test_failed_extraction_is_visible_to_the_client(client, acme, fake_extractor):
    fake_extractor.error = ExtractionError("The model refused")

    document_id = upload(client, acme).json()["id"]

    document = client.get(f"/documents/{document_id}", headers=acme).json()
    assert document["status"] == "failed"
    assert document["error_message"] == "The model refused"


def test_unsupported_file_type_is_rejected(client, acme, fake_extractor):
    response = upload(client, acme, ("notes.txt", b"hello", "text/plain"))

    assert response.status_code == 415
    assert fake_extractor.calls == []


def test_type_is_decided_by_extension_not_client_content_type(client, acme):
    response = upload(client, acme, ("invoice.PDF", b"%PDF", "text/plain"))

    assert response.status_code == 202
    assert response.json()["content_type"] == "application/pdf"


def test_empty_file_is_rejected(client, acme):
    assert upload(client, acme, ("invoice.png", b"", "image/png")).status_code == 400


def test_too_large_file_is_rejected(app, client, acme):
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, max_upload_bytes=10
    )

    assert (
        upload(client, acme, ("invoice.png", b"x" * 11, "image/png")).status_code == 413
    )
    assert (
        upload(client, acme, ("invoice.png", b"x" * 10, "image/png")).status_code == 202
    )


def test_upload_without_file_is_rejected(client, acme):
    assert client.post("/documents", headers=acme).status_code == 422


# --- Reading and tenant isolation --------------------------------------------


def test_document_of_another_tenant_is_not_found(client, acme, beta):
    """ADR 0007: 404, not 403, so Beta cannot even learn that the id exists."""
    document_id = upload(client, acme).json()["id"]

    assert client.get(f"/documents/{document_id}", headers=beta).status_code == 404
    assert client.get(f"/documents/{document_id}", headers=acme).status_code == 200


def test_unknown_document_is_not_found(client, acme):
    assert client.get(f"/documents/{uuid.uuid4()}", headers=acme).status_code == 404


def test_invalid_document_id_is_rejected(client, acme):
    assert client.get("/documents/not-a-uuid", headers=acme).status_code == 422


def test_list_shows_only_the_tenant_documents(client, acme, beta):
    mine = {upload(client, acme).json()["id"] for _ in range(2)}
    upload(client, beta)

    body = client.get("/documents", headers=acme).json()

    assert {d["id"] for d in body["items"]} == mine
    assert body["limit"] == 20
    assert body["offset"] == 0


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "offset=-1"])
def test_list_pagination_is_bounded(client, acme, query):
    assert client.get(f"/documents?{query}", headers=acme).status_code == 422
