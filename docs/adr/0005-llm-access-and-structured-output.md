# ADR 0005: LLM access through our own interface, with structured output

## Status
Accepted (2026-11-13)

## Context
Phase 1(b) sends a document (PDF or image) to an LLM and gets back an
`ExtractedDocument`. Phase 4 will compare several LLMs, so more than one
provider must be pluggable. We also need the LLM output to be valid JSON
that matches our schema as often as possible.

## Options
Access:
- A. Each provider's official SDK behind our own `Extractor` interface.
- B. A multi-provider library (LiteLLM...): one API, but a large dependency
  that hides how things work, with uneven support for structured output
  and PDF input.
- C. Raw HTTP calls: no magic, but we would rewrite retries, typing and
  error handling that the SDKs already provide.

Output format:
- A. Ask for JSON in the prompt and parse the text: fragile.
- B. The provider's structured output feature: we send the JSON Schema of
  `ExtractedDocument` and the API constrains the answer to it.
- C. Tool use as a JSON trick: older technique; recent Claude models no
  longer allow forcing a tool call.

## Decision
- Access option A. An `Extractor` protocol (`extract(file) -> ExtractedDocument`)
  with one implementation per provider. The first one uses Claude through
  the official `anthropic` SDK. The model is a configuration value
  (default `claude-opus-5-5`).
- Output option B. The schema comes from the Pydantic model, so there is
  one source of truth.
- Pydantic still validates the answer (defense in depth). A schema error
  can still happen (output cut by `max_tokens`, model refusal), so the
  retry rule of ADR 0001 stays.

## Consequences
Good:
- The rest of the code depends on `Extractor`, not on a provider. Adding a
  provider for the benchmark means adding one class.
- Schema errors become rare.

Trade-offs:
- One adapter to write per provider.
- Structured output supports only part of JSON Schema; some types (such as
  `Decimal`) may need care when the schema is generated.
- Real documents leave our machine when sent to the API: development uses
  fictitious documents only.
