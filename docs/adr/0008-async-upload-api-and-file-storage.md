# ADR 0008: Asynchronous upload API and file storage

## Status
Accepted (2026-12-03). Decision 2 (BackgroundTasks) replaced by
[ADR 0009](0009-rabbitmq-queue-and-worker.md) in phase 2.

## Context
An extraction takes 5 to 30 seconds (LLM call). An HTTP request that waits
that long ties up a connection, hits proxy timeouts (API Gateway: 29 s) and
fails as a whole if the client disconnects. The uploaded file must also be
kept somewhere so it can be processed (and re-processed) later.

## Decision 1: 202 Accepted + polling
- `POST /documents` stores the file, creates the row with status `pending`,
  and answers at once with `202 Accepted`, the document and a `Location`
  header (`/documents/{id}`).
- The client polls `GET /documents/{id}` until the status is `completed`,
  `needs_review` or `failed`.

Other options:
- Synchronous (200 with the result): simplest, but has all the problems
  above. Fine for the CLI, not for the API.
- Webhooks (we call the client back): no polling, but the client needs a
  public URL, and we need retries and signatures. Can be added later on
  top of the same status machine.

## Decision 2: FastAPI BackgroundTasks for phase 1 only
The processing runs in the API process, after the response is sent.

This is a temporary step, and it has known limits:
- If the API process restarts, documents in progress stay `pending` or
  `processing` forever: the work is lost.
- No retries, no limit on how many extractions run at once.
- Extraction uses the API's CPU and threads.

Phase 2 replaces it with RabbitMQ: the API publishes a message with the
document id; a separate worker consumes it. `process_document` was written
so that it does not depend on FastAPI: the worker will call the same
function. It already skips documents that are not `pending`, a first step
towards idempotency.

## Decision 3: files on disk behind a `FileStorage` protocol
- The database stores only a `storage_key` (`{tenant_id}/{document_id}.pdf`).
  Large binary data in Postgres makes backups and the connection pool heavy.
- `LocalFileStorage` writes under `storage/` (gitignored). In phase 7 an
  `S3FileStorage` implements the same protocol; nothing else changes.
- `local_path(key)` is a context manager, so the S3 version can download
  to a temporary file and clean it up.
- The key is built from our ids, never from the client's filename (which
  could contain `../`). The storage also refuses keys that leave its root.

## Other API rules
- The file type comes from the extension, checked against `MEDIA_TYPES`
  (415 otherwise). The client's `Content-Type` is not trusted.
- Max size from the settings (10 MB): we read at most `max + 1` bytes, so
  a huge upload is not loaded into memory (413 if too large, 400 if empty).
- Routes are plain `def`: SQLAlchemy is synchronous, so FastAPI runs them
  in a thread pool instead of blocking the event loop.
- Unexpected errors during processing mark the document `failed` with a
  generic message; details go to the logs only.

## Consequences
Good:
- Fast responses, a clear status machine, and a contract (202 + polling)
  that stays the same when the queue arrives in phase 2.
- Storage can move to S3 without touching the API.

Trade-offs:
- Polling costs requests; webhooks may be added later.
- Phase 1 can lose work on restart (fixed by phase 2).
- The file content is not inspected (magic bytes): a `.png` that is not
  an image fails at extraction time, not at upload.
