# ADR 0007: Multi-tenant isolation

## Status
Accepted (2026-12-03)

## Context
Several clients (tenants) use the same platform. A tenant must never see
another tenant's documents: they contain financial data. We need to decide
how tenants are separated in the database and how a request is linked to a
tenant.

## Options for data separation
- A. One database per tenant. Strongest isolation, but one connection pool
  and one migration run per tenant. Heavy for a small SaaS.
- B. One Postgres schema per tenant. Same problems, a bit lighter.
- C. Shared tables with a `tenant_id` column, filtered in every query.
  Simple and cheap; the risk is a forgotten filter.
- D. C + Postgres Row-Level Security (RLS): the database itself adds the
  filter. Safest version of C, but more setup (a session variable per
  request, separate roles).

## Decision
Option C now, with two safeguards:
1. All queries live in `db/repository.py`. Every function a route can call
   takes a `tenant_id` and filters on it. The one function without a filter
   (`get_document_for_processing`) is for the internal job only and says so.
2. A document of another tenant returns "not found" (404), never "forbidden"
   (403): a 403 would confirm that the id exists.

Tests check the isolation explicitly (repository and API).
RLS (option D) is a possible later improvement, noted here.

## Authentication: one API key per tenant
- The key is 32 random bytes (`secrets.token_urlsafe`), shown once at
  creation (`invoice-extractor create-tenant NAME`).
- Only its SHA-256 hash is stored. If the database leaks, the keys cannot be
  used. A plain hash is enough (no bcrypt/argon2): those are slow on purpose
  to protect weak human passwords; a 256-bit random key cannot be guessed.
- The client sends it in the `X-API-Key` header. Missing or unknown key: 401.

Not chosen for now: OAuth2 / JWT. They solve user login, delegation and
expiry; our clients are machines calling an API, and an API key is the
standard tool for that. Amazon Cognito is the AWS option if user accounts
are needed later.

## Consequences
Good:
- One database, one migration run, one connection pool.
- The tenant comes from the key, never from a request parameter: a client
  cannot ask for another tenant's data by changing a URL.

Trade-offs:
- Isolation depends on code discipline (mitigated by the repository and
  tests; RLS would remove the risk).
- No key rotation or expiry yet.
