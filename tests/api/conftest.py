"""Fixtures shared by the API tests: real routes and database, temporary
storage, fake queue."""

import uuid

import pytest
from fastapi.testclient import TestClient

from invoice_extractor.api.app import create_app
from invoice_extractor.api.dependencies import (
    get_queue,
    get_session_factory,
    get_storage,
)
from invoice_extractor.db import repository
from invoice_extractor.messaging.publisher import QueueUnavailableError


class FakeQueue:
    """Implements DocumentQueue: records published ids, or fails if `down`."""

    def __init__(self) -> None:
        self.published: list[uuid.UUID] = []
        self.down = False

    def publish(self, document_id: uuid.UUID) -> None:
        if self.down:
            raise QueueUnavailableError("broker unreachable")
        self.published.append(document_id)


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
