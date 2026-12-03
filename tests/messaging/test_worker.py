"""Worker tests, against a real RabbitMQ, with fake job functions.

The worker runs in a thread; run_worker() waits for it with a timeout, so a
bug makes the test fail instead of hanging forever.
"""

import threading
import time
import uuid

import pytest
from opentelemetry import trace
from opentelemetry.trace import SpanKind, StatusCode

from invoice_extractor.messaging.publisher import RabbitMQPublisher
from invoice_extractor.messaging.worker import Worker
from invoice_extractor.observability.logs import current_context


class FakeJob:
    """Records calls. Raises for the first `failures` calls, then succeeds."""

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.calls: list[uuid.UUID] = []
        self.given_up: list[tuple[uuid.UUID, str]] = []

    def handle(self, document_id: uuid.UUID) -> str:
        self.calls.append(document_id)
        if len(self.calls) <= self.failures:
            raise ConnectionError("API unreachable")
        return "completed"

    def give_up(self, document_id: uuid.UUID, reason: str) -> None:
        self.given_up.append((document_id, reason))


@pytest.fixture
def job():
    return FakeJob()


@pytest.fixture
def worker(rabbitmq_parameters, topology, job):
    return Worker(rabbitmq_parameters, topology, handle=job.handle, give_up=job.give_up)


@pytest.fixture
def publish(rabbitmq_parameters, topology):
    return RabbitMQPublisher(rabbitmq_parameters, topology).publish


def run_worker(worker, max_messages: int, timeout: float = 15) -> None:
    errors: list[Exception] = []

    def target():
        try:
            worker.run(max_messages=max_messages)
        except Exception as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        worker.stop()
        pytest.fail(f"worker did not handle {max_messages} message(s) in {timeout}s")
    if errors:
        raise errors[0]


def test_successful_message_is_acked(worker, job, publish, broker, topology):
    document_id = uuid.uuid4()
    publish(document_id)

    run_worker(worker, max_messages=1)

    assert job.calls == [document_id]
    assert broker.count(topology.queue) == 0
    assert broker.count(topology.dead_letter_queue) == 0


def test_failed_message_is_retried_after_a_delay(
    worker, job, publish, broker, topology
):
    job.failures = 1
    document_id = uuid.uuid4()
    publish(document_id)

    started = time.monotonic()
    run_worker(worker, max_messages=2)

    assert job.calls == [document_id, document_id]  # failed, then succeeded
    assert (
        time.monotonic() - started >= topology.retry_delays[0]
    )  # waited in the retry queue
    assert job.given_up == []
    assert broker.count(topology.dead_letter_queue) == 0


def test_message_goes_to_the_dead_letter_queue_after_the_last_retry(
    worker, job, publish, broker, topology
):
    job.failures = 100  # never succeeds
    document_id = uuid.uuid4()
    publish(document_id)

    attempts = topology.max_retries + 1
    run_worker(worker, max_messages=attempts)

    assert len(job.calls) == attempts
    assert job.given_up == [
        (document_id, f"Extraction failed after {attempts} attempts")
    ]
    assert broker.count(topology.dead_letter_queue) == 1
    assert broker.count(topology.queue) == 0


def test_unreadable_message_goes_straight_to_the_dead_letter_queue(
    worker, job, broker, topology
):
    broker.publish_raw(topology.queue, b"this is not JSON")

    run_worker(worker, max_messages=1)

    assert job.calls == []  # retrying cannot fix a broken message
    assert broker.count(topology.dead_letter_queue) == 1


def test_stop_ends_an_idle_worker(worker):
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    time.sleep(0.5)

    worker.stop()
    thread.join(5)

    assert not thread.is_alive()


def test_message_still_dead_lettered_when_marking_failed_is_impossible(
    worker, job, publish, broker, topology
):
    """Database down too: the message must not be lost, the DLQ keeps it."""
    job.failures = 100

    def broken_give_up(document_id, reason):
        raise ConnectionError("database down")

    job.give_up = broken_give_up
    worker._give_up = broken_give_up
    publish(uuid.uuid4())

    run_worker(worker, max_messages=topology.max_retries + 1)

    assert broker.count(topology.dead_letter_queue) == 1


# --- Tracing and log context (ADR 0017, 0018) --------------------------------


def test_the_job_runs_inside_a_consumer_span_of_the_upload_trace(
    rabbitmq_parameters, topology, publish, spans
):
    seen = {}

    def handle(document_id):
        # Runs in the worker's job thread: the context was carried over.
        seen["span"] = trace.get_current_span().get_span_context()
        seen["log"] = current_context()
        return "completed"

    document_id = uuid.uuid4()
    with trace.get_tracer("test").start_as_current_span("POST /documents"):
        publish(document_id)
    worker = Worker(rabbitmq_parameters, topology, handle, give_up=print)

    run_worker(worker, max_messages=1)

    by_name = {span.name: span for span in spans.get_finished_spans()}
    process = by_name[f"process {topology.queue}"]
    assert process.kind == SpanKind.CONSUMER
    # Same trace as the upload, child of the publish span.
    assert process.context.trace_id == by_name["POST /documents"].context.trace_id
    publish_span = by_name[f"publish {topology.queue}"]
    assert process.parent.span_id == publish_span.context.span_id
    # The job thread saw the consumer span and the document id.
    assert seen["span"].span_id == process.context.span_id
    assert seen["log"] == {"document_id": str(document_id)}


def test_a_retry_continues_the_same_trace(
    rabbitmq_parameters, topology, publish, spans
):
    job = FakeJob(failures=1)
    worker = Worker(rabbitmq_parameters, topology, job.handle, job.give_up)
    publish(uuid.uuid4())

    run_worker(worker, max_messages=2)

    first, second = [
        span
        for span in spans.get_finished_spans()
        if span.name == f"process {topology.queue}"
    ]
    assert first.status.status_code == StatusCode.ERROR
    assert first.events[0].attributes["exception.type"] == "ConnectionError"
    assert second.context.trace_id == first.context.trace_id
    assert second.parent.span_id == first.context.span_id
    assert second.attributes["app.retry_count"] == 1
