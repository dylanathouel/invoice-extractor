"""Replay the dead-letter queue, once the cause is fixed (ADR 0010).

Typical story: the Anthropic API was down for an hour, documents went to the
DLQ. When it is back, `invoice-extractor dlq-replay` sends them through again.
"""

import logging
import uuid
from collections.abc import Callable

import pika
from pydantic import ValidationError

from invoice_extractor.messaging.topology import (
    Topology,
    decode_message,
    message_properties,
)

logger = logging.getLogger(__name__)


def replay_dead_letters(
    parameters: pika.ConnectionParameters,
    topology: Topology,
    reset: Callable[[uuid.UUID], bool],
) -> int:
    """Move the messages of the DLQ back to the main queue. Returns how many.

    `reset(document_id)` puts the document back to `pending`. It returns False
    when the document must not run again (finished, superseded, deleted):
    that message is dropped. Unreadable messages stay in the DLQ.
    """
    replayed = 0
    unreadable: list[int] = []
    with pika.BlockingConnection(parameters) as connection:
        channel = connection.channel()
        channel.confirm_delivery()
        topology.declare(channel)
        # Only the messages present now: never loop on what we put back.
        count = channel.queue_declare(
            topology.dead_letter_queue, passive=True
        ).method.message_count

        for _ in range(count):
            method, _properties, body = channel.basic_get(topology.dead_letter_queue)
            if method is None:
                break
            try:
                document_id = decode_message(body)
            except ValidationError:
                # Kept unacked until the end, so basic_get moves on to the
                # next message instead of returning this one again.
                unreadable.append(method.delivery_tag)
                continue

            if reset(document_id):
                channel.basic_publish(
                    exchange="",
                    routing_key=topology.queue,
                    body=body,
                    properties=message_properties(document_id),  # retry count back to 0
                    mandatory=True,
                )
                replayed += 1
            else:
                logger.info(
                    "Document %s does not need a replay, message dropped", document_id
                )
            channel.basic_ack(method.delivery_tag)

        for delivery_tag in unreadable:
            channel.basic_nack(delivery_tag, requeue=True)
        if unreadable:
            logger.warning("%d unreadable message(s) left in the DLQ", len(unreadable))
    return replayed
