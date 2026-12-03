# ADR 0012: Test strategy

## Status
Accepted (2026-12-03)

## Context
The project has three kinds of code: pure business rules, code that talks
to infrastructure (Postgres, RabbitMQ, files), and an LLM call. Tests must
be fast enough to run all the time, and still catch the bugs that only show
up with the real infrastructure (SQL constraints, broker behaviour).

## Decision 1: two levels, real services for the second
- **Unit tests** (~130, ~1 s): domain rules, extraction parsing, storage,
  CLI, API validation. No service.
- **Integration tests** (~80, ~8 s): the same code against a real
  PostgreSQL and a real RabbitMQ (Docker locally, service containers in CI).
  Includes end-to-end pipeline tests: API -> RabbitMQ -> worker -> database.

Real services instead of mocks or SQLite: a mock of the database would not
catch a CHECK constraint, a partial unique index, `RETURNING`, JSONB, or a
message really expiring from a TTL queue. Those are exactly the risky parts.

The LLM is the one thing always faked (`FakeExtractor`, fake Anthropic
client): real calls are slow, cost money and are not deterministic.
Measuring the real model's quality is a different job: phase 4 (evaluation).

## Decision 2: isolation without cleanup code
- Database: each test runs inside a transaction rolled back at the end
  (sessions commit to SAVEPOINTs). The schema comes from the real Alembic
  migrations, so migrations are tested too.
- RabbitMQ: each test gets queues with a unique name and 0.1 s retry
  delays, deleted afterwards.
- Files: pytest's `tmp_path`.

## Decision 3: never a silent green
- Integration tests are marked `integration` automatically (any test using
  the database or broker fixtures, directly or not): `pytest -m "not
  integration"` gives the fast loop.
- Locally, a missing service skips those tests (with the reason, `-ra`).
  In CI, `REQUIRE_SERVICES=1` turns the skip into a failure: a green CI
  means everything ran.
- Coverage is measured with branches and must stay above 90 %. It is a
  floor that catches forgotten code, not a goal: 99 % today does not mean
  the tests are good. "Sabotage" checks (break the code on purpose, see a
  test fail) are used for the critical paths.

## Consequences
Good:
- High confidence in the SQL and messaging code, where the bugs would be.
- Fast feedback loop for the domain rules.

Trade-offs:
- Docker is needed to run the whole suite locally.
- Tests that use threads and timing (worker, retries) are slower and could
  be flaky on a very slow machine; they use generous timeouts.
