"""Publishing "extract this document" messages (ADR 0009)."""

import uuid
from typing import Protocol

import pika
import pika.exceptions
from opentelemetry import trace
from opentelemetry.trace import SpanKind

from invoice_extractor.messaging.topology import (
    Topology,
    encode_message,
    message_properties,
)

tracer = trace.get_tracer(__name__)


class QueueUnavailableError(Exception):
    """The message could not be handed to the broker."""


class DocumentQueue(Protocol):
    """Anything that can schedule a document for extraction.

    The API depends on this, not on RabbitMQ: tests use a fake, and phase 7
    can add an SQS implementation.
    """

    def publish(self, document_id: uuid.UUID) -> None: ...


class RabbitMQPublisher:
    def __init__(
        self, parameters: pika.ConnectionParameters, topology: Topology
    ) -> None:
        self._parameters = parameters
        self._topology = topology

    def publish(self, document_id: uuid.UUID) -> None:
        """Publish and wait until the broker confirms it stored the message.

        One connection per message: a pika connection must not be shared
        between threads, and FastAPI runs our routes in a thread pool. Opening
        a connection costs a few milliseconds: fine at our scale (ADR 0009).
        """
        queue = self._topology.queue
        # A PRODUCER span: the message properties are built inside it, so
        # the traceparent header names this span as the parent of the
        # worker's span. Span name and attributes follow the OpenTelemetry
        # conventions for messaging: backends know how to display them.
        with tracer.start_as_current_span(
            f"publish {queue}",
            kind=SpanKind.PRODUCER,
            attributes={
                "messaging.system": "rabbitmq",
                "messaging.operation.type": "send",
                "messaging.destination.name": queue,
                "messaging.message.id": str(document_id),
            },
        ):
            self._publish(document_id)

    def _publish(self, document_id: uuid.UUID) -> None:
        try:
            with pika.BlockingConnection(self._parameters) as connection:
                channel = connection.channel()
                # Publisher confirms: basic_publish now waits for the broker's
                # "stored" answer, and raises if the message was refused.
                channel.confirm_delivery()
                self._topology.declare(channel)
                channel.basic_publish(
                    exchange="",
                    routing_key=self._topology.queue,
                    body=encode_message(document_id),
                    properties=message_properties(document_id),
                    mandatory=True,  # error if no queue receives it
                )
        except pika.exceptions.AMQPError as exc:
            raise QueueUnavailableError(
                f"Could not publish document {document_id}"
            ) from exc
