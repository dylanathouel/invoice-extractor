# ADR 0006: Database schema for documents

## Status
Accepted (2026-12-03)

## Context
Phase 1(d) adds an API: a client uploads a file and later asks for the
result. We need to store who uploaded what, the processing status and the
extraction result. Tools: PostgreSQL 17 (Docker), SQLAlchemy 2, Alembic.

Four questions:
1. Where does the extraction result go?
2. How is the status stored?
3. What kind of primary key?
4. How is the schema created and changed?

## Options and decisions

### 1. Extraction result: JSONB column (chosen) vs one column per field
- One column per field (`subtotal NUMERIC`, `issue_date DATE`...): strong
  types and easy SQL queries, but every schema change in `ExtractedDocument`
  needs a migration, and phase 4 will compare models that may produce
  different versions of the schema.
- JSONB: the validated Pydantic output is stored as is (`model_dump(mode="json")`).
  The shape is already guaranteed by Pydantic before the write (ADR 0001).
  Postgres can still query and index inside JSONB if needed.

Decision: `documents.extracted_data JSONB` and `documents.issues JSONB`.
Amounts are stored as JSON strings ("14160.00"), so no float rounding.

### 2. Status: VARCHAR + CHECK (chosen) vs native Postgres ENUM
- Native ENUM: compact, but adding a value needs `ALTER TYPE`, which
  Alembic does not autogenerate and which is awkward inside transactions.
- VARCHAR(20) + CHECK constraint: same protection (the database rejects
  `'lost'`), and a new status is a simple constraint change.

The Python side uses the `DocumentStatus` enum, so code never writes a raw
string.

### 3. Primary key: UUID (chosen) vs auto-increment integer
- Integer ids are guessable (`/documents/41`, `/documents/42`...) and leak
  volume ("this client has 42 documents").
- UUIDs can be created by the API before the INSERT: the same id names the
  file in storage and, in phase 2, the message in the queue.

Cost: 16 bytes instead of 8, random order in the index. Fine at our scale.

### 4. Schema changes: Alembic migrations (chosen) vs `create_all()`
`create_all()` only creates missing tables; it never changes an existing
one. Alembic keeps versioned migration scripts in git, generated from the
models (`alembic revision --autogenerate`) and reviewed by hand. The test
suite runs the real migrations on a test database, so they are tested too.

## Other details
- All timestamps are `TIMESTAMP WITH TIME ZONE`.
- A naming convention gives every constraint and index a stable name, so
  later migrations can drop or alter them.
- Index `(tenant_id, created_at)` serves the "list my documents" query;
  `(tenant_id, sha256)` will serve duplicate detection (phase 2, idempotency).
- The file itself is NOT in the database: only its `storage_key` (ADR 0008).

## Consequences
Good:
- Schema changes in `ExtractedDocument` do not need a database migration.
- Database-level protection of the status values.

Trade-offs:
- Reporting queries on extracted fields use JSONB operators (`->>`), less
  readable than plain columns.
- Two sources of truth for the status list (Python enum, CHECK constraint):
  adding a status needs a migration. `alembic check` detects the drift.
