"""The review agent: an LLM with tools, in a loop we own (ADR 0015).

One loop turn = one API call. The model answers with text and/or tool
calls; we run the tools, send the results back, and call again, until it
calls submit_review (or the turn limit stops it).
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import anthropic
from opentelemetry import trace
from pydantic import ValidationError

from invoice_extractor.config import Settings
from invoice_extractor.domain.models import ExtractedDocument
from invoice_extractor.domain.validation import ValidationIssue
from invoice_extractor.extraction.base import Usage
from invoice_extractor.extraction.claude import (
    FALLBACK_MODELS,
    document_block,
    usage_from_api,
)
from invoice_extractor.observability.tracing import record_error
from invoice_extractor.review.models import ReviewAnswer
from invoice_extractor.review.tools import TOOLS, ToolError, run_tool

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

SYSTEM_PROMPT = """\
You review data extracted from an Israeli financial document (the image is \
attached) after business validation found issues. For each issue, decide: \
is it an EXTRACTION mistake (the page says something else than the extracted \
value) or a real PROBLEM of the document (the page itself is wrong or \
incomplete)?

Rules:
- Correct a field only to what is PRINTED on the page. Never to what it \
should be: if the printed VAT amount is wrong, it stays wrong and you report \
it as a problem of the document.
- Every correction quotes the printed text as evidence.
- Use the tools for arithmetic, check digits and tax rules: do not compute \
in your head. Test your corrections with validate_corrections.
- Finish by calling submit_review once. verdict: "corrected" if you found \
extraction mistakes, "confirmed_problem" if the document itself has the \
issues, "unsure" if the image is not clear enough to tell. Findings explain \
each issue in one or two sentences for a human reviewer.
"""

NUDGE = "Call submit_review now to give your answer."


class ReviewError(Exception):
    """The agent did not produce an answer (limit reached, refusal...).

    `usage` holds the tokens of the turns that did run: they were billed,
    and the cost ledger records them (ADR 0019).
    """

    def __init__(
        self, message: str, usage: Usage | None = None, model: str | None = None
    ) -> None:
        super().__init__(message)
        self.usage = usage
        self.model = model


@dataclass(frozen=True)
class ReviewOutcome:
    answer: ReviewAnswer
    model: str  # the model that answered last
    turns: int
    usage: Usage


class Reviewer(Protocol):
    model: str

    def review(
        self,
        path: Path,
        extracted: ExtractedDocument,
        issues: list[ValidationIssue],
    ) -> ReviewOutcome: ...


class ClaudeReviewer:
    def __init__(
        self,
        client: anthropic.Anthropic,
        model: str,
        *,
        effort: str = "high",
        max_turns: int = 8,
    ) -> None:
        self._client = client
        self.model = model
        self.effort = effort
        self.max_turns = max_turns

    def review(
        self,
        path: Path,
        extracted: ExtractedDocument,
        issues: list[ValidationIssue],
    ) -> ReviewOutcome:
        # One span for the whole agent run (OpenTelemetry GenAI conventions):
        # each API call (span made by the Anthropic SDK) and each tool run
        # nests under it, so a trace shows every turn of the loop.
        with tracer.start_as_current_span(
            "invoke_agent review",
            attributes={
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": "review",
                "gen_ai.request.model": self.model,
                "app.review.issue_count": len(issues),
            },
        ) as span:
            outcome = self._loop(path, extracted, issues)
            span.set_attributes(
                {
                    "gen_ai.response.model": outcome.model,
                    "gen_ai.usage.input_tokens": outcome.usage.input_tokens,
                    "gen_ai.usage.output_tokens": outcome.usage.output_tokens,
                    "app.review.turns": outcome.turns,
                    "app.review.verdict": outcome.answer.verdict,
                }
            )
            return outcome

    def _loop(
        self,
        path: Path,
        extracted: ExtractedDocument,
        issues: list[ValidationIssue],
    ) -> ReviewOutcome:
        context = {
            "extracted_data": extracted.model_dump(mode="json"),
            "issues": [issue.model_dump(mode="json") for issue in issues],
        }
        # The conversation only grows (append-only): the cached prefix stays
        # valid, and thinking blocks are sent back unchanged, as the API needs.
        messages: list[dict] = [
            {
                "role": "user",
                "content": [
                    document_block(path),
                    {"type": "text", "text": json.dumps(context, ensure_ascii=False)},
                ],
            }
        ]
        usage = Usage()
        model = self.model

        for turn in range(1, self.max_turns + 1):
            try:
                response = self._create(messages)
            except anthropic.APIError as exc:
                # The SDK already retried. Earlier turns were billed: keep them.
                raise ReviewError(f"API error at turn {turn}", usage, model) from exc
            usage += usage_from_api(response.usage)
            model = response.model
            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "refusal":
                raise ReviewError(
                    "The model refused to review the document", usage, model
                )
            if response.stop_reason == "max_tokens":
                raise ReviewError("The answer was cut by max_tokens", usage, model)

            calls = [block for block in response.content if block.type == "tool_use"]
            if not calls:
                # Ended its turn without the final tool: ask once more.
                messages.append({"role": "user", "content": NUDGE})
                continue

            results = []
            for call in calls:
                if call.name == "submit_review":
                    try:
                        answer = ReviewAnswer.model_validate(call.input)
                    except ValidationError as exc:
                        results.append(_error(call.id, f"Invalid answer: {exc}"))
                        continue
                    logger.info("Review done in %d turn(s): %s", turn, answer.verdict)
                    return ReviewOutcome(answer, response.model, turn, usage)
                results.append(self._run(call, extracted))
            # Every result of one turn in ONE user message (parallel calls).
            messages.append({"role": "user", "content": results})

        raise ReviewError(f"No answer after {self.max_turns} turns", usage, model)

    def _create(self, messages: list[dict]):
        fallback = {}
        if self.model in FALLBACK_MODELS:
            fallback = {
                "betas": ["server-side-fallback-2026-07-01"],
                "fallbacks": "default",
            }
        return self._client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
            output_config={"effort": self.effort},
            # Cache the growing prefix (tools, system, image): from the
            # second turn, the image is read from the cache at 1/10 price.
            cache_control={"type": "ephemeral"},
            **fallback,
        )

    @staticmethod
    def _run(call, extracted: ExtractedDocument) -> dict:
        with tracer.start_as_current_span(
            f"execute_tool {call.name}",
            attributes={
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": call.name,
                "gen_ai.tool.call.id": call.id,
            },
        ) as span:
            try:
                content = run_tool(call.name, call.input, extracted)
            except (ToolError, ValidationError, KeyError) as exc:
                record_error(span, exc)
                return _error(call.id, str(exc))
        return {"type": "tool_result", "tool_use_id": call.id, "content": content}


def _error(tool_use_id: str, message: str) -> dict:
    """A failed tool call is reported to the model, not dropped: it can retry."""
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": message,
        "is_error": True,
    }


def create_claude_reviewer(settings: Settings) -> ClaudeReviewer:
    if settings.anthropic_api_key is None:
        raise ReviewError("ANTHROPIC_API_KEY is not set (see .env.example)")
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value())
    return ClaudeReviewer(client, settings.review_model)
