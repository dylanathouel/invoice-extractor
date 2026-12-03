"""Publisher tests, against a real RabbitMQ (see conftest)."""

import json
import uuid

import pika
import pytest

from invoice_extractor.messaging.publisher import (
    QueueUnavailableError,
    RabbitMQPublisher,
)
from invoice_extractor.messaging.topology import RETRY_HEADER, Topology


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
