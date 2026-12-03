"""Dead-letter replay tests, against a real RabbitMQ, with a fake reset."""

import json
import uuid

from invoice_extractor.messaging.replay import replay_dead_letters
from invoice_extractor.messaging.topology import RETRY_HEADER, encode_message


def test_replayed_message_goes_back_to_the_main_queue(
    rabbitmq_parameters, topology, broker
):
    document_id = uuid.uuid4()
    broker.publish_raw(topology.dead_letter_queue, encode_message(document_id))
    resets = []

    replayed = replay_dead_letters(
        rabbitmq_parameters, topology, reset=lambda d: resets.append(d) or True
    )

    assert replayed == 1
    assert resets == [document_id]  # document put back to pending first
    properties, body = broker.get(topology.queue)
    assert json.loads(body)["document_id"] == str(document_id)
    assert properties.headers[RETRY_HEADER] == 0  # a fresh set of retries
    assert broker.count(topology.dead_letter_queue) == 0


def test_message_for_a_finished_document_is_dropped(
    rabbitmq_parameters, topology, broker
):
    broker.publish_raw(topology.dead_letter_queue, encode_message(uuid.uuid4()))

    replayed = replay_dead_letters(rabbitmq_parameters, topology, reset=lambda _: False)

    assert replayed == 0
    assert broker.count(topology.queue) == 0
    assert broker.count(topology.dead_letter_queue) == 0


def test_unreadable_message_stays_in_the_dead_letter_queue(
    rabbitmq_parameters, topology, broker
):
    broker.publish_raw(topology.dead_letter_queue, b"garbage")
    broker.publish_raw(topology.dead_letter_queue, encode_message(uuid.uuid4()))

    replayed = replay_dead_letters(rabbitmq_parameters, topology, reset=lambda _: True)

    assert replayed == 1  # the good message behind the bad one still went through
    assert broker.count(topology.dead_letter_queue) == 1
