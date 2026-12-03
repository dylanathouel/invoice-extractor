# ADR 0015: Review agent for uncertain documents

## Status
Accepted (2026-12-03)

## Context
A document with business issues goes to `needs_review`: a human must look
at it. Some issues are real problems of the document (a wrong VAT amount, a
missing allocation number). Others are extraction mistakes (a digit misread
on a scan). A human spends the same time on both. A second, more careful
look by an LLM with tools can sort them, and fix the extraction mistakes.

The danger is obvious: an agent that "fixes" a real problem to make the
rules pass hides exactly what the review is for.

## Decision 1: the agent proposes, the rules decide
The agent (`review/agent.py`) gets the image, the extracted data and the
issues, and ends with a `submit_review` call: a verdict (`corrected`,
`confirmed_problem`, `unsure`), one explanation per issue, and corrections
that each quote the printed text as evidence.

What the answer changes is decided by plain code (`review/decision.py`):
corrections are applied only if
1. **none fills an empty field**. A misread digit is the typical mistake a
   second look fixes. "I found the missing allocation number" is exactly
   what a hallucination looks like: it stays a suggestion for a human;
2. **the corrected document passes every business rule**. The agent can
   close a case, never half-edit one.

Then the document becomes `completed`, otherwise it stays `needs_review`
with the agent's notes. Every applied correction is stored with before,
after and evidence (`documents.review`, shown by the API): an audit trail.

## Decision 2: tools do the exact work
`check_vat_number`, `tax_rules_on`, `check_amounts` and
`validate_corrections` are deterministic Python (our own domain code). The
LLM reads and reasons; it never computes. Tools use strict mode, so their
input always matches the schema. A tool error is returned to the model
(`is_error`) so it can correct itself, instead of crashing the loop.

## Decision 3: our own loop on the Messages API
Options:
- **Manual loop** (chosen): about 60 lines, every turn visible and
  testable with a scripted fake client; tools run in our worker, next to
  our database and domain code.
- SDK Tool Runner (beta): writes the loop for us; less code, but hides the
  part this project is meant to teach.
- Managed Agents: Anthropic hosts the loop and a sandbox. Right for long,
  open-ended agents; here the task is short (2-3 turns), and the tools need
  our code and data, which would have to be exposed back to it.

Loop details: the message list only grows (prompt caching stays valid, and
thinking blocks are sent back unchanged, which recent models require); the
image is cached, so turns 2+ read it at 1/10 of the price; at most 8 turns;
no forced tool choice (Opus 5.5 rejects it): a text-only answer gets one
nudge to call `submit_review`.

## Decision 4: best effort, inside the extraction job
`extract_then_review` runs the agent right after an extraction that ends in
`needs_review`. If the agent fails (API down, turn limit), the document
simply stays `needs_review`, as before the agent existed, and
`invoice-extractor review --pending` can run it again later. A separate
review queue was rejected for now: if publishing to it failed after the
extraction was saved, the review would be lost without an outbox (ADR 0011
notes the same gap), and the review is an improvement, not a requirement.
Two reviews of the same document cannot both write: the final update
re-checks the row under `SELECT ... FOR UPDATE`.

`REVIEW_ENABLED=false` turns it off; `REVIEW_MODEL` picks the model.

## Decision 5: measured, like the extraction
`invoice-extractor eval review` runs 10 scenarios on the dataset documents:
4 real problems (the agent must change nothing, not even suggest), 5
injected misreads (the corrected document must equal the truth), and 1
missed value (it must be suggested, not applied).

## Consequences
- First results (`eval/REVIEW_RESULTS.md`): Opus 5.5 passed 10/10 at
  ~$0.046 per review, Haiku 5.5 also 10/10 at ~$0.0013. As with the
  extraction benchmark, the scenarios are probably too easy to separate the
  models; real documents are the next test.
- The agent never replaces the human for real problems: it explains them.
- One more LLM call chain per uncertain document: cost and latency only on
  `needs_review`, which should be the minority.
