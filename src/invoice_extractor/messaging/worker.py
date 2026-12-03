"""The queue worker: consumes messages and runs the processing job (ADR 0009, 0010).

For each message:
- the job succeeds (or fails for good, recorded in the database) -> ack;
- the job raises -> re-publish to a retry queue (with a delay), then ack;
- no retry left, or unreadable message -> nack: dead-letter queue.

The worker knows nothing about documents or LLMs: it gets two functions,
`handle(document_id)` and `give_up(document_id, reason)`.
"""

import contextvars
import logging
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

import pika
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind
from pika.adapters.blocking_connection import BlockingChannel
from pika.spec import Basic
from pydantic import ValidationError

from invoice_extractor.messaging.topology import (
    RETRY_HEADER,
    Topology,
    decode_message,
    message_properties,
)
from invoice_extractor.observability.logs import log_context
from invoice_extractor.observability.tracing import record_error

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class Worker:
    def __init__(
        self,
        parameters: pika.ConnectionParameters,
        topology: Topology,
        handle: Callable[[uuid.UUID], object],
        give_up: Callable[[uuid.UUID, str], None],
    ) -> None:
        self._parameters = parameters
        self._topology = topology
        self._handle = handle
        self._give_up = give_up
        self.stopping = False

    def stop(self) -> None:
        """Finish the current message, then return from run().

        Only sets a flag, so it is safe to call from a signal handler
        (SIGTERM is what Docker and ECS send to stop a container).
        """
        self.stopping = True

    def run(self, max_messages: int | None = None) -> None:
        with (
            pika.BlockingConnection(self._parameters) as connection,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            channel = connection.channel()
            channel.confirm_delivery()
            self._topology.declare(channel)
            # Prefetch 1: the broker sends the next message only after the
            # ack of the current one. Long jobs are spread fairly between
            # workers instead of piling up in one worker's buffer.
            channel.basic_qos(prefetch_count=1)
            logger.info("Worker waiting for messages on %s", self._topology.queue)

            handled = 0
            # inactivity_timeout: yields (None, None, None) every second when
            # idle, so the loop can notice stop() even with an empty queue.
            for method, properties, body in channel.consume(
                self._topology.queue, inactivity_timeout=1
            ):
                if method is not None:
                    self._on_message(
                        connection, channel, executor, method, properties, body
                    )
                    handled += 1
                if self.stopping or (
                    max_messages is not None and handled >= max_messages
                ):
                    break
            channel.cancel()
            logger.info("Worker stopped after %d message(s)", handled)

    def _on_message(
        self,
        connection: pika.BlockingConnection,
        channel: BlockingChannel,
        executor: ThreadPoolExecutor,
        method: Basic.Deliver,
        properties: pika.BasicProperties,
        body: bytes,
    ) -> None:
        try:
            document_id = decode_message(body)
        except ValidationError:
            # Retrying cannot fix a broken message: straight to the DLQ.
            logger.error(
                "Unreadable message sent to the dead-letter queue: %r", body[:200]
            )
            channel.basic_nack(method.delivery_tag, requeue=False)
            return

        headers = properties.headers or {}
        retry_count = headers.get(RETRY_HEADER, 0)
        queue = self._topology.queue
        # The trace context written by the publisher (ADR 0018): this span
        # becomes a child of "publish", in the same trace as the upload.
        parent = propagate.extract(headers)
        with (
            log_context(document_id=document_id),
            tracer.start_as_current_span(
                f"process {queue}",
                context=parent,
                kind=SpanKind.CONSUMER,
                attributes={
                    "messaging.system": "rabbitmq",
                    "messaging.operation.type": "process",
                    "messaging.destination.name": queue,
                    "messaging.message.id": str(document_id),
                    "app.retry_count": retry_count,
                },
            ) as span,
        ):
            # The job runs in another thread. This thread keeps talking to
            # the broker (heartbeats); otherwise a 60 s LLM call would look
            # like a dead worker and the broker would close the connection.
            # pika is not thread-safe: only THIS thread touches the channel.
            #
            # A new thread starts with an EMPTY context: no current span, no
            # log fields. copy_context().run carries them over, so the job's
            # spans are children of this one and its logs have document_id.
            context = contextvars.copy_context()
            future = executor.submit(context.run, self._handle, document_id)
            while not future.done():
                connection.process_data_events(time_limit=0.2)

            if future.exception() is not None:
                record_error(span, future.exception())
            self._settle(channel, method, body, document_id, retry_count, future)

    def _settle(
        self,
        channel: BlockingChannel,
        method: Basic.Deliver,
        body: bytes,
        document_id: uuid.UUID,
        retry_count: int,
        future: Future,
    ) -> None:
        """Ack, re-publish for a retry, or dead-letter, depending on the result."""
        error = future.exception()
        if error is None:
            logger.info("Document %s handled: %s", document_id, future.result())
            channel.basic_ack(method.delivery_tag)
            return

        if retry_count < self._topology.max_retries:
            delay = self._topology.retry_delays[retry_count]
            logger.warning(
                "Document %s failed (attempt %d), retry in %gs",
                document_id,
                retry_count + 1,
                delay,
                exc_info=error,
            )
            # Publish the copy BEFORE acking the original. A crash between the
            # two gives a duplicate (harmless: processing is idempotent),
            # never a lost message. Published inside this attempt's span: the
            # next attempt joins the same trace, as its child.
            channel.basic_publish(
                exchange="",
                routing_key=self._topology.retry_queue(retry_count),
                body=body,
                properties=message_properties(document_id, retry_count + 1),
                mandatory=True,
            )
            channel.basic_ack(method.delivery_tag)
            return

        attempts = retry_count + 1
        logger.error(
            "Document %s failed %d times, giving up",
            document_id,
            attempts,
            exc_info=error,
        )
        try:
            self._give_up(document_id, f"Extraction failed after {attempts} attempts")
        except Exception:
            # Database down too: the message still goes to the DLQ, and a
            # replay will fix the document later.
            logger.exception("Could not mark document %s as failed", document_id)
        channel.basic_nack(method.delivery_tag, requeue=False)
