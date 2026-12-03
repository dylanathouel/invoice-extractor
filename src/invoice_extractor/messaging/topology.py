"""Queues and message format (ADR 0009, 0010).

    API ──publish──▶ documents.extract ──consume──▶ worker
                        ▲      │                     │ failed, retries left:
          TTL expired:  │      │                     ▼ publish with a delay
          back to main  └── documents.extract.retry.<delay>
                               │
                               │ worker gives up / unreadable message /
                               ▼ too many redeliveries (worker crashes)
                        documents.extract.dlq   (inspected, then replayed)

All queues use the default exchange (""): a message published with routing
key "X" goes straight to the queue named "X". Enough for one message type.
"""

import uuid
from dataclasses import dataclass

import pika
from opentelemetry import propagate
from pika.adapters.blocking_connection import BlockingChannel
from pydantic import BaseModel

# Header counting how many times the worker re-published a message.
RETRY_HEADER = "x-retry-count"


class DocumentMessage(BaseModel):
    """The message body: only the document id, never the file (claim check).

    The worker reads the file from storage and the rest from the database.
    Messages stay tiny (SQS caps them at 256 KB) and never hold client data.
    Unknown fields are ignored, so a newer API can add fields without
    breaking older workers.
    """

    document_id: uuid.UUID


def encode_message(document_id: uuid.UUID) -> bytes:
    return DocumentMessage(document_id=document_id).model_dump_json().encode()


def decode_message(body: bytes) -> uuid.UUID:
    """The document id, or pydantic.ValidationError if the body is unusable."""
    return DocumentMessage.model_validate_json(body).document_id


def message_properties(
    document_id: uuid.UUID, retry_count: int = 0
) -> pika.BasicProperties:
    headers: dict[str, object] = {RETRY_HEADER: retry_count}
    # Distributed tracing (ADR 0018): write the CURRENT trace context in the
    # headers (W3C `traceparent`: trace id + id of the span that publishes).
    # The worker reads it back, so its spans join the same trace as the
    # upload. Without a current span (tracing off), nothing is added.
    propagate.inject(headers)
    return pika.BasicProperties(
        content_type="application/json",
        delivery_mode=pika.DeliveryMode.Persistent,  # written to disk by the broker
        message_id=str(document_id),
        headers=headers,
    )


@dataclass(frozen=True)
class Topology:
    """Names and settings of the queues. Tests use a unique name and short delays."""

    name: str = "documents.extract"
    # Wait before each retry, in seconds. 3 delays = 3 retries = 4 attempts.
    # Growing delays (backoff): a rate limit or an outage needs time to pass.
    retry_delays: tuple[float, ...] = (10, 60, 300)
    # Deliveries without ack or nack (the worker crashed, e.g. out of memory)
    # before RabbitMQ itself dead-letters the message: stops a "poison"
    # message from crashing every worker forever.
    delivery_limit: int = 5

    @property
    def queue(self) -> str:
        return self.name

    @property
    def dead_letter_queue(self) -> str:
        return f"{self.name}.dlq"

    @property
    def max_retries(self) -> int:
        return len(self.retry_delays)

    def retry_queue(self, retry_count: int) -> str:
        """The waiting queue for a message that already had `retry_count` retries."""
        return f"{self.name}.retry.{self.retry_delays[retry_count]:g}s"

    @property
    def all_queues(self) -> list[str]:
        retries = [self.retry_queue(i) for i in range(self.max_retries)]
        return [self.queue, self.dead_letter_queue, *retries]

    def declare(self, channel: BlockingChannel) -> None:
        """Create the queues if needed. Idempotent: safe to call at every start.

        Quorum queues: replicated, durable queues, the recommended type in
        RabbitMQ 4 for data that must not be lost.
        """
        quorum = {"x-queue-type": "quorum"}
        channel.queue_declare(self.dead_letter_queue, durable=True, arguments=quorum)
        channel.queue_declare(
            self.queue,
            durable=True,
            arguments={
                **quorum,
                # Rejected (nack, requeue=False) or over-delivered messages go here.
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": self.dead_letter_queue,
                "x-delivery-limit": self.delivery_limit,
            },
        )
        for retry_count, delay in enumerate(self.retry_delays):
            # A waiting room with no consumer: when the TTL expires, the
            # message is dead-lettered... back into the main queue.
            channel.queue_declare(
                self.retry_queue(retry_count),
                durable=True,
                arguments={
                    **quorum,
                    "x-message-ttl": int(delay * 1000),  # milliseconds
                    "x-dead-letter-exchange": "",
                    "x-dead-letter-routing-key": self.queue,
                },
            )
