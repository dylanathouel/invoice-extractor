"""The whole chain: API -> RabbitMQ -> worker -> database, with a fake LLM.

Needs Postgres and RabbitMQ (docker compose up -d --wait).
"""

import threading
from functools import partial

import pytest
from fastapi.testclient import TestClient

from invoice_extractor.api.app import create_app
from invoice_extractor.api.dependencies import (
    get_queue,
    get_session_factory,
    get_storage,
)
from invoice_extractor.db import repository
from invoice_extractor.messaging.publisher import RabbitMQPublisher
from invoice_extractor.messaging.replay import replay_dead_letters
from invoice_extractor.messaging.worker import Worker
from invoice_extractor.processing import mark_failed, process_document, reset_for_replay


@pytest.fixture
def client(session_factory, storage, rabbitmq_parameters, topology):
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_queue] = lambda: RabbitMQPublisher(
        rabbitmq_parameters, topology
    )
    with TestClient(app) as client:
        yield client


@pytest.fixture
def headers(session_factory):
    with session_factory.begin() as session:
        _, api_key = repository.create_tenant(session, "Acme")
    return {"X-API-Key": api_key}


@pytest.fixture
def worker(rabbitmq_parameters, topology, session_factory, storage, fake_extractor):
    """The real worker, wired exactly like the CLI does, but with a fake LLM."""
    return Worker(
        rabbitmq_parameters,
        topology,
        handle=partial(process_document, session_factory, storage, fake_extractor),
        give_up=partial(mark_failed, session_factory),
    )


def run_worker(worker, max_messages: int) -> None:
    thread = threading.Thread(target=worker.run, args=(max_messages,), daemon=True)
    thread.start()
    thread.join(15)
    if thread.is_alive():
        worker.stop()
        pytest.fail("worker did not finish")


def upload(client, headers) -> str:
    response = client.post(
        "/documents",
        headers=headers,
        files={"file": ("invoice.png", b"png", "image/png")},
    )
    assert response.status_code == 202
    return response.json()["id"]


def test_uploaded_document_is_extracted_by_the_worker(client, headers, worker):
    document_id = upload(client, headers)
    assert (
        client.get(f"/documents/{document_id}", headers=headers).json()["status"]
        == "pending"
    )

    run_worker(worker, max_messages=1)

    document = client.get(f"/documents/{document_id}", headers=headers).json()
    assert document["status"] == "completed"
    assert document["extracted_data"]["total"] == "14160.00"


def test_outage_then_dead_letter_then_replay(
    client,
    headers,
    worker,
    fake_extractor,
    broker,
    topology,
    rabbitmq_parameters,
    session_factory,
):
    """The full failure story: API down -> retries -> DLQ -> fix -> replay -> done."""
    fake_extractor.error = ConnectionError("Anthropic API unreachable")
    document_id = upload(client, headers)

    run_worker(worker, max_messages=topology.max_retries + 1)

    document = client.get(f"/documents/{document_id}", headers=headers).json()
    assert document["status"] == "failed"
    assert document["error_message"] == "Extraction failed after 3 attempts"
    assert broker.count(topology.dead_letter_queue) == 1

    # The outage is over: replay the dead-letter queue.
    fake_extractor.error = None
    replayed = replay_dead_letters(
        rabbitmq_parameters, topology, reset=partial(reset_for_replay, session_factory)
    )
    assert replayed == 1
    run_worker(worker, max_messages=1)

    document = client.get(f"/documents/{document_id}", headers=headers).json()
    assert document["status"] == "completed"
    assert document["error_message"] is None
