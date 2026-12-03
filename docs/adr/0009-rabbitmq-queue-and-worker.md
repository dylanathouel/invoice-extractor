# ADR 0009: RabbitMQ queue between the API and a worker

## Status
Accepted (2026-12-03). Replaces decision 2 of ADR 0008 (BackgroundTasks).

## Context
In phase 1 the extraction ran inside the API process (FastAPI
BackgroundTasks). A restart lost the work in progress, there were no
retries, and the API and the LLM calls could not scale separately.

The broker was chosen with Dylan: RabbitMQ (a task queue), not Kafka (an
event log, made for replaying streams, heavier to run) and not SQS yet
(phase 7, cloud only).

## Decision 1: two processes
- The API stores the file and the row, publishes a message and answers 202.
- `invoice-extractor worker` consumes the queue and runs `process_document`.
- Only the worker has the Anthropic key; only the API listens on HTTP.
- Each side scales on its own: more workers when the queue grows.

## Decision 2: client library pika, used directly
- Celery: retries, scheduling and monitoring built in, but it hides the
  broker (acks, prefetch, dead-lettering) behind its own model. The goal of
  this project is to understand and explain those mechanisms.
- aio-pika: asyncio. Our code (SQLAlchemy, the Anthropic client) is
  synchronous; async would bring complexity without benefit.
- pika: the client from the RabbitMQ tutorials, synchronous, small. Chosen.

pika 1.5 marks `BlockingConnection` as deprecated in favour of a new
thread-safe `pika.Connection`. We keep `BlockingConnection` for now:
- With the new API, publisher confirms become callbacks with delivery-tag
  bookkeeping, and the worker needs a second channel to publish retries
  (a confirm waited for inside a delivery callback would deadlock: both run
  on the same channel thread).
- Its main gain, heartbeats during long jobs, is already handled: the
  worker runs the job in a thread and keeps serving the connection.
- `pika<2` is pinned, so the removal cannot surprise us. Migrating is a
  contained change (only `messaging/` imports pika).

## Decision 3: message and queue design
- **Claim check**: the message is `{"document_id": "..."}`. The file stays
  in storage, the data in Postgres. Tiny messages (SQS limit: 256 KB), no
  client data in the broker.
- **Quorum queues**: replicated and durable, the recommended type in
  RabbitMQ 4. Messages are persistent.
- **Default exchange**: routing key = queue name. One message type does not
  need routing rules.
- **Prefetch 1**: a worker holds one unacked message at a time, so long jobs
  are shared fairly between workers.
- **Manual ack, after the job**: if the worker dies mid-job, RabbitMQ gives
  the message to another worker (at-least-once delivery, see ADR 0011).

## Decision 4: publishing from the API
- **Publisher confirms**: `publish()` returns only when the broker has stored
  the message; `mandatory=True` turns "no queue" into an error.
- **Publish after the commit**: the worker must find the row. If publishing
  fails, the document is marked `failed` ("upload it again") and the API
  answers 503. It is never left `pending` forever.
- **One connection per publish**: a pika connection must not be shared
  between threads, and FastAPI runs routes in a thread pool. Costs a few
  milliseconds per upload; a pool of connections would be the next step.

Not done: the **transactional outbox** (write the message in a table in the
same transaction as the document, a relay publishes it). It guarantees that
a committed document is always published, even if the API crashes between
commit and publish. Today that crash leaves one document `pending`: rare,
visible, and the client can upload again. Worth it when losing one upload is
not acceptable.

## Decision 5: graceful shutdown
SIGTERM (sent by `docker stop` and by ECS before SIGKILL) sets a flag: the
worker finishes the current document, acks it, then exits. If it is killed
anyway, the unacked message goes back to the queue.

## Consequences
Good:
- A restart loses nothing; API and workers scale and fail independently.
- The API contract (202 + polling) did not change.

Trade-offs:
- One more service to run and monitor (RabbitMQ).
- API and worker share the `storage/` folder: fine on one machine, S3 in
  phase 7.
- `BlockingConnection` is deprecated (see decision 2).

## AWS mapping (Developer Associate)
SQS has the same ideas with other names: ack = DeleteMessage, unacked
message going back = visibility timeout, prefetch ~ MaxNumberOfMessages,
consuming = long polling (ReceiveMessage WaitTimeSeconds up to 20 s).
