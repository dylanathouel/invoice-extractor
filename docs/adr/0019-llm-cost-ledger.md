# ADR 0019: LLM cost per tenant, in an append-only ledger

## Status
Accepted (2026-12-03)

## Context
LLM calls are the main variable cost of the platform: about $0.02 per
document with Opus 5.5, plus about $0.05 when the review agent runs. To
bill tenants, set quotas, or notice that one tenant costs ten times the
others, we need the cost of each call, attributed to a tenant.

## Decision 1: a `llm_calls` table, one row per billed job
Each extraction and each review run adds one row: tenant, document,
purpose (`extraction` / `review`), the model that answered, the four token
counts, the cost in dollars, success, time. Rows are never updated
(append-only, like an accounting ledger): the report is a `SUM ... GROUP BY`
in Postgres.

Options:
- **Ledger table** (chosen): exact, queryable with SQL, joins with tenants.
- Columns on `documents` (tokens, cost): one value per document, but a
  document can have several calls (retries, review), and failed calls
  would be lost.
- Metrics in the tracing / metrics backend: good for dashboards, not for
  billing (sampling, retention, no joins with tenants).
- Anthropic's Usage and Cost Admin API: the bill of the whole
  organization, not per tenant.

Tokens are the truth; the cost is computed with the price table of the day
(`pricing.py`) and stored: when prices change, past rows keep what was
actually paid. A model missing from the table gets `NULL` (unknown), never
0 (free); reports count those calls as `unpriced_calls`.

## Decision 2: failed calls are recorded too
A model answer that does not match the schema, a refusal, or a review that
hits its turn limit were billed. `ExtractionError` and `ReviewError` carry
the usage and the model when the model did answer; the job records them
with `succeeded=false` before deciding retry or failure. An error before
any answer (network, 5xx) costs nothing and adds no row. Recording a
failure never raises: losing one ledger row must not hide the real error.

A successful extraction is recorded in the same transaction as its result:
both are saved, or neither. Known gap: if the database fails right after
the Claude call, that call is missing from the ledger (the retry is
recorded). The ledger can under-count, never double-count.

## Decision 3: reports per calendar month, UTC
- Tenant: `GET /usage?month=2026-12` (default: this month): per purpose and
  model, calls, documents, tokens, cost. Only its own rows.
- Operator: `invoice-extractor usage --month 2026-12`: every tenant, most
  expensive first.

Months are half-open intervals `[2026-12-01, 2027-01-01)` in UTC, on a
`timestamptz` column: a call at midnight is in exactly one month,
whatever the server's time zone.

## Consequences
- A first real run: one Opus 5.5 extraction, 4,716 input + 184 output
  tokens, $0.022544, visible in `/usage` and on the trace.
- The same numbers can later feed a quota check before accepting an upload
  (not built: no requirement yet).
