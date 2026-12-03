# invoice-extractor

## Context
Dylan: junior software engineer (B.Sc. CS, 2026), targeting backend / software /
AI engineer roles in Israel. This project fills gaps seen in job ads: queues,
distributed services, testing, CI/CD, observability, LLM evaluation, agents/MCP,
AWS, Terraform. **The goal is to LEARN**: Dylan must be able to explain and defend
every line in a technical interview.

## Project
AI extraction platform for Israeli financial documents (חשבונית מס, קבלה,
חשבונית מס קבלה), Hebrew and English. A client uploads a document; the system
extracts structured, validated data with an LLM, asynchronously, with
multi-tenant isolation. Centerpiece: a public benchmark of field-level accuracy
of several LLMs on Hebrew documents.

Stack: Python (uv), FastAPI, Pydantic, PostgreSQL + SQLAlchemy + Alembic, Docker,
RabbitMQ (later SQS), pytest, GitHub Actions, OpenTelemetry, AWS (S3, SQS, Lambda,
ECS, RDS, Secrets Manager, CloudWatch), Terraform.

- Progress and roadmap: `docs/PLAN.md`. **Read it at the start of every session;
  update it at the end of every step.**
- Architecture decisions: `docs/adr/NNNN-title.md`.

## Working rules
- Speak French with Dylan. Everything in the repo (code, comments, docs, ADRs,
  commit messages) is in English.
- Working method (since 2026-12-03): Claude builds a WHOLE phase (code, tests,
  ADRs, docs, commits), then gives Dylan a recap in French: what was built,
  why each choice, how to run it, and interview questions. Dylan reviews,
  asks questions, then says go for the next phase. Do not start the next
  phase without his go.
- The recap must let Dylan explain and defend every part in an interview:
  plain words, the "why" before the "how", trade-offs named.
- When Dylan writes or changes code himself, review it: say what is wrong
  and why before suggesting a fix.
- On errors: don't fix immediately. Teach how to read the error first (which
  line matters, what it means, where to look), then let Dylan find the fix.
- Real design choice: inside a phase, pick the option you recommend, record
  it in a short ADR (options + trade-offs, simple words), and flag it in the
  recap so Dylan can overrule it. Ask first only if the choice changes the
  project's direction (e.g. RabbitMQ vs SQS).
- Be honest: call out bad or over-engineered ideas.
- Unknown domains (e.g. Israeli tax rules): guide directly, don't quiz.
- Never add a dependency without explaining what it is and why.
- Never jump ahead to the next phase.
- Stage files by name before committing (never `git add -A`).
- Flag anything relevant to the AWS Certified Developer – Associate exam
  (Dylan's exam: December 2026).

## Safety
- Never commit real invoices: they live in `data/` (gitignored).
- Never commit secrets: real values in `.env` (gitignored), only variable names
  in `.env.example`.
