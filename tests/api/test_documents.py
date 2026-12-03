"""API tests: real routes and database, temporary storage, fake queue.

The API only publishes a message; processing is tested in test_processing.py
and the whole chain in test_pipeline.py.
"""

import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from invoice_extractor.api.app import create_app
from invoice_extractor.api.dependencies import (
    get_queue,
    get_session_factory,
    get_settings,
    get_storage,
)
from invoice_extractor.config import Settings
from invoice_extractor.db import repository
from invoice_extractor.messaging.publisher import QueueUnavailableError
from invoice_extractor.processing import extract_then_review


class FakeQueue:
    """Implements DocumentQueue: records published ids, or fails if `down`."""

    def __init__(self) -> None:
        self.published: list[uuid.UUID] = []
        self.down = False

    def publish(self, document_id: uuid.UUID) -> None:
        if self.down:
            raise QueueUnavailableError("broker unreachable")
        self.published.append(document_id)


def png(content: bytes | None = None):
    """A file to upload. Different content by default: no duplicate detection."""
    return ("invoice.png", content or uuid.uuid4().bytes, "image/png")


@pytest.fixture
def queue():
    return FakeQueue()


@pytest.fixture
def app(session_factory, storage, queue):
    app = create_app()
    # Replace the real database, folder and broker with the test ones.
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_queue] = lambda: queue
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


def upload(client, headers, file=None):
    return client.post("/documents", headers=headers, files={"file": file or png()})


# --- Health and authentication -----------------------------------------------


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_missing_api_key_is_rejected(client):
    assert client.get("/documents").status_code == 401


def test_wrong_api_key_is_rejected(client, acme):
    assert client.get("/documents", headers={"X-API-Key": "wrong"}).status_code == 401


# --- Upload ------------------------------------------------------------------


def test_upload_is_accepted_and_queued(client, acme, queue, storage):
    response = upload(client, acme)

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "pending"
    assert response.headers["Location"] == f"/documents/{body['id']}"
    assert body["filename"] == "invoice.png"
    assert body["content_type"] == "image/png"
    assert "storage_key" not in body  # internal columns are not exposed
    assert queue.published == [uuid.UUID(body["id"])]  # one message, after the commit


def test_same_file_twice_is_one_document(client, acme, queue):
    """Idempotent upload (ADR 0011): no second document, no second LLM call."""
    file = png(b"same bytes")
    first = upload(client, acme, file)

    second = upload(client, acme, file)

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert second.headers["Location"] == first.headers["Location"]
    assert len(queue.published) == 1


def test_same_file_in_two_tenants_is_two_documents(client, acme, beta):
    file = png(b"same bytes")

    assert upload(client, acme, file).status_code == 202
    assert upload(client, beta, file).status_code == 202


def test_queue_down_fails_the_document_and_allows_a_new_upload(client, acme, queue):
    file = png(b"same bytes")
    queue.down = True

    response = upload(client, acme, file)

    assert response.status_code == 503
    [failed] = client.get("/documents", headers=acme).json()["items"]
    assert failed["status"] == "failed"  # visible, not stuck in "pending"

    queue.down = False
    retry = upload(client, acme, file)
    assert retry.status_code == 202  # the failed copy does not block it
    assert retry.json()["id"] != failed["id"]


def test_unsupported_file_type_is_rejected(client, acme, queue):
    response = upload(client, acme, ("notes.txt", b"hello", "text/plain"))

    assert response.status_code == 415
    assert queue.published == []


def test_type_is_decided_by_extension_not_client_content_type(client, acme):
    response = upload(client, acme, ("invoice.PDF", b"%PDF", "text/plain"))

    assert response.status_code == 202
    assert response.json()["content_type"] == "application/pdf"


def test_empty_file_is_rejected(client, acme):
    response = client.post(
        "/documents", headers=acme, files={"file": ("a.png", b"", "image/png")}
    )
    assert response.status_code == 400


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


def test_simultaneous_identical_uploads_make_one_document(
    client, acme, queue, monkeypatch, tmp_path
):
    """The race the unique index protects against (ADR 0011).

    Two identical uploads at the same moment both pass the duplicate check
    before either commits. Simulated here: the check is "blind" once.
    """
    file = png(b"same bytes")
    first = upload(client, acme, file).json()
    real_check = repository.find_active_duplicate
    calls = []

    def blind_once(*args):
        calls.append(args)
        return None if len(calls) == 1 else real_check(*args)

    monkeypatch.setattr(repository, "find_active_duplicate", blind_once)

    second = upload(client, acme, file)

    assert second.status_code == 200
    assert second.json()["id"] == first["id"]
    assert len(queue.published) == 1
    # The losing request's file was deleted: one file on disk, not two.
    assert len(list((tmp_path / "storage").rglob("*.png"))) == 1


def test_review_of_the_agent_is_shown(
    client,
    acme,
    session_factory,
    storage,
    fake_extractor,
    fake_reviewer,
    extracted_document,
):
    """A needs_review document, then the review agent: the API shows its verdict."""
    document_id = upload(client, acme).json()["id"]
    fake_extractor.result = extracted_document.model_copy(update={"total": Decimal(1)})
    extract_then_review(
        session_factory, storage, fake_extractor, fake_reviewer, uuid.UUID(document_id)
    )

    body = client.get(f"/documents/{document_id}", headers=acme).json()

    assert body["status"] == "needs_review"
    assert body["review"]["verdict"] == "confirmed_problem"
    assert body["review"]["decision"].startswith("No correction")
    assert body["review"]["issues_before"][0]["code"] == "total_mismatch"
