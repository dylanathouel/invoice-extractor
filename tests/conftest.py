"""Shared pytest fixtures.

pytest loads this file automatically before the tests of this folder and
its sub-folders. A test gets a fixture by naming it as a parameter.

Test strategy (ADR 0012):
- unit tests: pure Python, no service, milliseconds;
- integration tests: real Postgres and/or RabbitMQ. They are marked
  `integration` automatically (see pytest_collection_modifyitems), so
  `pytest -m "not integration"` runs only the fast ones.
Without the services, integration tests are SKIPPED locally, but FAIL when
REQUIRE_SERVICES=1 (set in CI): a green CI must mean "everything ran".
"""

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pika
import pika.exceptions
import pytest
from alembic import command
from alembic.config import Config
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from invoice_extractor.domain.models import ExtractedDocument
from invoice_extractor.extraction.base import Extraction, Usage
from invoice_extractor.messaging.topology import Topology
from invoice_extractor.review.agent import ReviewOutcome
from invoice_extractor.review.models import ReviewAnswer
from invoice_extractor.storage import LocalFileStorage

# Tests never export spans, even if the developer's .env turns tracing on:
# environment variables win over the .env file. Tests that check spans use
# the in-memory `spans` fixture below.
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = ""

ROOT = Path(__file__).resolve().parent.parent
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://invoice:invoice@localhost:5434/invoice_test",
)
TEST_RABBITMQ_URL = os.environ.get(
    "TEST_RABBITMQ_URL", "amqp://invoice:invoice@localhost:5672/%2F"
)
REQUIRE_SERVICES = os.environ.get("REQUIRE_SERVICES") == "1"

# A test that uses one of these fixtures (even indirectly) needs a service.
SERVICE_FIXTURES = {"db_engine", "rabbitmq_parameters"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test that needs Postgres or RabbitMQ as `integration`."""
    for item in items:
        # fixturenames lists ALL fixtures the test needs, direct or not:
        # db_session -> session_factory -> db_connection -> db_engine.
        if SERVICE_FIXTURES & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.integration)


def service_unavailable(message: str) -> None:
    """Skip the test locally; fail it in CI, where services must be there."""
    if REQUIRE_SERVICES:
        pytest.fail(f"{message} (REQUIRE_SERVICES=1)")
    pytest.skip(message)


@pytest.fixture
def valid_payload() -> dict:
    """A complete, valid LLM output for a tax invoice, as a plain dict.

    Values are strings, like parsed JSON. The document is clean: it must
    pass both schema validation and business validation with no issue.
    A new dict is built for each test, so a test can modify it freely.
    """
    return {
        "document_type": "tax_invoice",
        "document_number": "2026-0042",
        "issue_date": "2026-03-15",
        "issuer_name": "Acme Software Ltd",
        "issuer_vat_number": "515555555",  # valid check digit
        "customer_name": "Beta Consulting Ltd",
        "customer_vat_number": "514321983",  # valid check digit
        "subtotal": "12000.00",  # above the 10,000 ILS threshold of March 2026
        "vat_rate": "0.18",
        "vat_amount": "2160.00",
        "total": "14160.00",
        "currency": "ILS",
        "allocation_number": "123456789",  # required: subtotal above threshold
        "payment_method": "bank_transfer",
    }


@pytest.fixture
def extracted_document(valid_payload) -> ExtractedDocument:
    return ExtractedDocument.model_validate(valid_payload)


class FakeExtractor:
    """Implements the Extractor protocol without calling any LLM.

    Returns `result`, or raises `error` if set. Records the paths it was given.
    """

    model = "fake-model"

    def __init__(self, result: ExtractedDocument) -> None:
        self.result = result
        self.error: Exception | None = None
        self.usage = Usage()
        self.calls: list[Path] = []

    def extract(self, path: Path) -> Extraction:
        self.calls.append(path)
        if self.error is not None:
            raise self.error
        return Extraction(document=self.result, model=self.model, usage=self.usage)


@pytest.fixture
def fake_extractor(extracted_document) -> FakeExtractor:
    return FakeExtractor(extracted_document)


class FakeReviewer:
    """Implements the Reviewer protocol without an LLM: returns `answer`."""

    model = "fake-reviewer"

    def __init__(self) -> None:
        self.answer = ReviewAnswer(
            verdict="confirmed_problem",
            summary="The document itself has the issue.",
            findings=[],
            corrections=[],
        )
        self.error: Exception | None = None
        self.usage = Usage()
        self.calls: list[tuple] = []

    def review(self, path, extracted, issues) -> ReviewOutcome:
        self.calls.append((path, extracted, issues))
        if self.error is not None:
            raise self.error
        return ReviewOutcome(self.answer, self.model, turns=2, usage=self.usage)


@pytest.fixture
def fake_reviewer() -> FakeReviewer:
    return FakeReviewer()


@pytest.fixture
def storage(tmp_path) -> LocalFileStorage:
    """File storage in a temporary folder, deleted by pytest after the test."""
    return LocalFileStorage(tmp_path / "storage")


# --- Tracing -------------------------------------------------------------------


@pytest.fixture(scope="session")
def _span_exporter() -> InMemorySpanExporter:
    """A global tracer provider that keeps spans in memory.

    OpenTelemetry allows ONE global provider per process: it is installed
    once, the first time a test asks for spans, and stays for the session.
    SimpleSpanProcessor exports each span as soon as it ends (no batching):
    a test can read it right away.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter


@pytest.fixture
def spans(_span_exporter) -> InMemorySpanExporter:
    """The spans finished during this test: spans.get_finished_spans()."""
    _span_exporter.clear()
    return _span_exporter


# --- Database fixtures -------------------------------------------------------
# Tests that use them need Postgres: `docker compose up -d db`. Without it they
# are skipped, so the unit tests still run anywhere.


@pytest.fixture(scope="session")
def db_engine() -> Iterator[Engine]:
    """The test database, migrated to the latest schema once per test run.

    Running the real Alembic migrations (not create_all) also tests them.
    """
    engine = create_engine(TEST_DATABASE_URL)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except OperationalError:
        service_unavailable("Postgres is not running: docker compose up -d db")

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.downgrade(config, "base")  # start clean even after a crashed run
    command.upgrade(config, "head")
    yield engine
    command.downgrade(config, "base")
    engine.dispose()


@pytest.fixture
def db_connection(db_engine: Engine) -> Iterator[Connection]:
    """One connection per test, inside a transaction rolled back at the end.

    Whatever a test writes disappears afterwards: tests stay independent and
    the database never needs cleaning.
    """
    with db_engine.connect() as connection:
        transaction = connection.begin()
        yield connection
        transaction.rollback()


@pytest.fixture
def session_factory(db_connection: Connection) -> sessionmaker[Session]:
    """Sessions bound to the test connection.

    create_savepoint: a session's commit() only releases a SAVEPOINT, so the
    outer transaction can still be rolled back by db_connection.
    """
    return sessionmaker(
        bind=db_connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )


@pytest.fixture
def db_session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as session:
        yield session


# --- RabbitMQ fixtures -------------------------------------------------------
# Tests that use them need RabbitMQ: `docker compose up -d rabbitmq`.


@pytest.fixture(scope="session")
def rabbitmq_parameters() -> pika.URLParameters:
    parameters = pika.URLParameters(TEST_RABBITMQ_URL)
    try:
        pika.BlockingConnection(parameters).close()
    except pika.exceptions.AMQPError:
        service_unavailable("RabbitMQ is not running: docker compose up -d rabbitmq")
    return parameters


@pytest.fixture
def topology(rabbitmq_parameters) -> Iterator[Topology]:
    """Queues with a unique name for this test and short retry delays.

    Unique names: tests never see each other's messages, nor the messages
    of a worker running on the dev queues. Deleted after the test.
    """
    topology = Topology(name=f"test.{uuid.uuid4().hex[:8]}", retry_delays=(0.1, 0.2))
    yield topology
    with pika.BlockingConnection(rabbitmq_parameters) as connection:
        channel = connection.channel()
        for queue in topology.all_queues:
            channel.queue_delete(queue)


class Broker:
    """Small helpers to look inside queues from a test."""

    def __init__(self, parameters: pika.URLParameters, topology: Topology) -> None:
        self._parameters = parameters
        self._topology = topology

    def count(self, queue: str) -> int:
        with pika.BlockingConnection(self._parameters) as connection:
            channel = connection.channel()
            return channel.queue_declare(queue, passive=True).method.message_count

    def get(self, queue: str) -> tuple[pika.BasicProperties, bytes] | None:
        """Take one message out of the queue (acked), or None if empty."""
        with pika.BlockingConnection(self._parameters) as connection:
            channel = connection.channel()
            method, properties, body = channel.basic_get(queue, auto_ack=True)
            return None if method is None else (properties, body)

    def publish_raw(self, queue: str, body: bytes) -> None:
        with pika.BlockingConnection(self._parameters) as connection:
            channel = connection.channel()
            self._topology.declare(channel)
            channel.basic_publish("", queue, body)


@pytest.fixture
def broker(rabbitmq_parameters, topology) -> Broker:
    return Broker(rabbitmq_parameters, topology)
