"""Publisher tests, against a real RabbitMQ (see conftest)."""

import json
import uuid

import pika
import pytest
from opentelemetry import trace

from invoice_extractor.messaging.publisher import (
    QueueUnavailableError,
    RabbitMQPublisher,
)
from invoice_extractor.messaging.topology import (
    RETRY_HEADER,
    Topology,
    message_properties,
)


def test_published_message_is_in_the_queue(rabbitmq_parameters, topology, broker):
    document_id = uuid.uuid4()

    RabbitMQPublisher(rabbitmq_parameters, topology).publish(document_id)

    properties, body = broker.get(topology.queue)
    # Claim check: only the id travels, never the file.
    assert json.loads(body) == {"document_id": str(document_id)}
    assert properties.message_id == str(document_id)
    assert properties.delivery_mode == pika.DeliveryMode.Persistent.value
    assert properties.headers[RETRY_HEADER] == 0


def test_unreachable_broker_raises_queue_unavailable():
    nowhere = pika.URLParameters(
        "amqp://guest:guest@localhost:1/%2F"
    )  # nothing listens

    with pytest.raises(QueueUnavailableError):
        RabbitMQPublisher(nowhere, Topology()).publish(uuid.uuid4())


def test_topology_can_be_declared_again(rabbitmq_parameters, topology):
    """Declaring is idempotent: the API and every worker do it at start."""
    publisher = RabbitMQPublisher(rabbitmq_parameters, topology)

    publisher.publish(uuid.uuid4())
    publisher.publish(uuid.uuid4())  # declares again: no error


def test_without_a_current_span_no_trace_header_is_added():
    """Tracing off, or a call outside any span: plain headers, as before."""
    assert message_properties(uuid.uuid4()).headers == {RETRY_HEADER: 0}


def test_the_message_carries_the_trace_of_the_publish_span(
    rabbitmq_parameters, topology, broker, spans
):
    document_id = uuid.uuid4()
    with trace.get_tracer("test").start_as_current_span("POST /documents"):
        RabbitMQPublisher(rabbitmq_parameters, topology).publish(document_id)

    [publish, request] = spans.get_finished_spans()
    assert publish.name == f"publish {topology.queue}"
    assert publish.kind == trace.SpanKind.PRODUCER
    assert publish.parent.span_id == request.context.span_id
    assert publish.attributes["messaging.message.id"] == str(document_id)
    # W3C traceparent: version-traceid-spanid-flags. The worker's span will
    # be a child of the PUBLISH span, in the same trace as the request.
    properties, _ = broker.get(topology.queue)
    trace_id, span_id = properties.headers["traceparent"].split("-")[1:3]
    assert trace_id == format(publish.context.trace_id, "032x")
    assert span_id == format(publish.context.span_id, "016x")
