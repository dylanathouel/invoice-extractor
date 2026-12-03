# ADR 0011: Idempotency (processing and upload)

## Status
Accepted (2026-12-03)

## Context
RabbitMQ delivers **at least once**: after a worker crash, a retry, a
replay or a lost ack, the same message can arrive twice. Clients also send
the same request twice (timeout, double click). Each duplicate must not cost
a second LLM call nor create a second document.

## Decision 1: idempotent consumer (atomic claim)
`process_document` starts with one statement:

    UPDATE documents SET status = 'processing'
    WHERE id = :id AND status IN ('pending', 'processing')
    RETURNING storage_key

- A finished document (`completed`, `needs_review`, `failed`) is never
  claimed: the duplicate message is acked, no LLM call.
- Check and change happen in one statement with the row locked, so two
  workers cannot both "see pending" (the race of a SELECT then an UPDATE).
- `processing` stays claimable: it means an earlier attempt died or failed
  and the queue gave the message back. A lease (claim with an expiry time)
  was rejected as more moving parts for little gain here.

Limit, accepted: if a worker loses its connection but keeps running, the
broker redelivers to another worker and both may call the LLM once. Both
write the same kind of result; it costs one extra call, rarely.

## Decision 2: idempotent upload (same content = same document)
A tenant uploading a file it already uploaded gets the existing document
back (200 instead of 202), no new message. Detected by the SHA-256 of the
content.

- Protected by a **partial unique index** on `(tenant_id, sha256)
  WHERE status <> 'failed'`: correct even when two identical uploads arrive
  at the same moment (the second INSERT fails, the API returns the first).
- Failed documents are left out of the index, so uploading again is how a
  client retries after a failure.
- Per tenant: two tenants may upload the same file and never see each other.

Other option: an `Idempotency-Key` header (as in the Stripe API) makes any
request safe to repeat, even with different content. More general, but the
client must manage keys; content hashing fits documents and needs nothing
from the client.

## Consequences
Good:
- Duplicates cost a database read, not an LLM call.
- Retrying an upload is always safe for the client.

Trade-offs:
- The same file can never be processed twice on purpose (e.g. with a new
  model). Phase 4 (benchmark) will run models outside this path.
- Migration: the unique index cannot be created if duplicates already
  exist.

## AWS mapping (Developer Associate)
SQS standard queues are also at-least-once, so the same consumer design is
needed. SQS FIFO queues deduplicate (MessageDeduplicationId, 5-minute
window) but only inside that window: the database check stays necessary.
