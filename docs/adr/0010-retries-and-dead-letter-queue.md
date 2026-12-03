# ADR 0010: Retries with backoff and a dead-letter queue

## Status
Accepted (2026-12-03)

## Context
An extraction can fail for very different reasons. Retrying is useful for
some, a waste of money for others. And a message that can never succeed
must not block the queue or loop forever.

## Decision 1: permanent vs temporary errors
The job (`process_document`) has one contract with the worker:
**return = done, raise = try again later**.

| Failure | Kind | What happens |
|---|---|---|
| Model refused, output cut by max_tokens, no text | permanent | `failed` at once |
| API 400 (unreadable or too large file) | permanent | `failed` at once |
| JSON does not match the schema (ADR 0001) | temporary | retry |
| 429 rate limit, 5xx, 529 overloaded, network | temporary | retry |
| Anything unknown (database down, bug) | temporary | retry, then DLQ |

`ExtractionError.retryable` carries the distinction; unknown exceptions are
temporary by default: a bug ends up in the DLQ, where someone looks at it.
The Anthropic SDK already retries 429/5xx twice within seconds; the queue
covers longer outages (minutes).

## Decision 2: delayed retries through TTL queues
Options:
- `nack(requeue=True)`: the message comes back at once. No delay: a rate
  limit or an outage is hit again immediately, in a tight loop.
- Delayed-message plugin: one more plugin to install and operate.
- **Retry queues with a TTL (chosen)**: one queue per delay
  (`.retry.10s`, `.retry.60s`, `.retry.300s`), with no consumer. The worker
  publishes the failed message there; when its TTL expires, RabbitMQ
  dead-letters it back into the main queue. Plain RabbitMQ features.

One queue per delay, not one queue with a TTL per message: RabbitMQ only
expires messages at the head of a queue, so a 300 s message would hold a
10 s one behind it.

Growing delays (exponential-like backoff): 10 s, 60 s, 300 s, so 4 attempts
over about 6 minutes. The count travels in the `x-retry-count` header. The
copy is published (with confirm) before the original is acked: a crash in
between gives a duplicate, never a loss.

## Decision 3: dead-letter queue (DLQ)
A message goes to `documents.extract.dlq` when:
- the last retry failed: the worker marks the document `failed`
  ("Extraction failed after 4 attempts") and nacks it;
- the body is unreadable: retrying cannot help;
- the worker crashed while holding it more than 5 times (`x-delivery-limit`
  of the quorum queue): a "poison" message that kills workers (out of
  memory...) is stopped by RabbitMQ itself, since the worker never gets a
  chance to count.

Nothing in the DLQ is processed automatically. Once the cause is fixed,
`invoice-extractor dlq-replay` puts each document back to `pending` and the
message back in the main queue, with a fresh retry count. Documents that do
not need it (finished, or uploaded again since) are skipped.

## Consequences
Good:
- No money spent retrying hopeless documents; outages are absorbed.
- Nothing is lost silently: every failure is either a `failed` document
  with a reason, or a message waiting in the DLQ.

Trade-offs:
- Four retry/DLQ queues to understand (diagram in `messaging/topology.py`).
- A document can wait up to ~6 minutes before failing.
- Quorum queues dead-letter "at most once" by default: if the DLQ were
  unavailable at that moment, the message would be dropped. Acceptable on
  one node; RabbitMQ's at-least-once dead-lettering exists if needed.
- A document dead-lettered by the delivery limit stays `processing` until a
  replay (no worker was alive to mark it).

## AWS mapping (Developer Associate)
SQS: a redrive policy with `maxReceiveCount` moves a message to a DLQ after N
receives (like our delivery limit); `DelaySeconds` / message timers delay a
message; the DLQ redrive (StartMessageMoveTask) is our `dlq-replay`.
