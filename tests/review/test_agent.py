"""The agent loop, with a scripted fake client: no API call."""

from types import SimpleNamespace

import anthropic
import httpx
import pytest
from opentelemetry.trace import StatusCode

from invoice_extractor.config import Settings
from invoice_extractor.extraction.base import Usage
from invoice_extractor.review.agent import (
    NUDGE,
    ClaudeReviewer,
    ReviewError,
    create_claude_reviewer,
)

SUBMIT = {
    "verdict": "confirmed_problem",
    "summary": "The printed VAT amount is wrong.",
    "findings": [{"issue_code": "vat_amount_mismatch", "explanation": "Printed 665."}],
    "corrections": [],
}


def tool_use(name, arguments, block_id="t1"):
    return SimpleNamespace(type="tool_use", id=block_id, name=name, input=arguments)


def response(*blocks, stop_reason="tool_use", model="claude-opus-5-5"):
    usage = SimpleNamespace(
        input_tokens=5000,
        output_tokens=300,
        cache_read_input_tokens=4000,
        cache_creation_input_tokens=None,
    )
    return SimpleNamespace(
        content=list(blocks), stop_reason=stop_reason, model=model, usage=usage
    )


class ScriptedMessages:
    """Returns the scripted responses in order; records every request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def create(self, **kwargs):
        # Copy the list: the agent appends to the same list after the call.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        next_response = self.responses.pop(0)
        if isinstance(next_response, Exception):
            raise next_response
        return next_response


def reviewer(*responses, model="claude-opus-5-5", max_turns=8):
    messages = ScriptedMessages(responses)
    client = SimpleNamespace(beta=SimpleNamespace(messages=messages))
    return ClaudeReviewer(client, model, max_turns=max_turns), messages


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "invoice.png"
    path.write_bytes(b"png")
    return path


def test_tool_call_then_answer(image, extracted_document):
    agent, api = reviewer(
        response(tool_use("check_vat_number", {"number": "515555555"})),
        response(tool_use("submit_review", SUBMIT, "t2")),
    )

    outcome = agent.review(image, extracted_document, [])

    assert outcome.answer.verdict == "confirmed_problem"
    assert outcome.turns == 2
    assert outcome.usage == Usage(10000, 600, 8000, 0)  # both calls added
    # Second request: the tool result answers the first call.
    tool_turn = api.requests[1]["messages"][-1]
    assert tool_turn["role"] == "user"
    assert tool_turn["content"] == [
        {"type": "tool_result", "tool_use_id": "t1", "content": '{"valid": true}'}
    ]


def test_first_request_carries_the_image_the_data_and_the_tools(
    image, extracted_document
):
    agent, api = reviewer(response(tool_use("submit_review", SUBMIT)))

    agent.review(image, extracted_document, [])

    request = api.requests[0]
    image_block, context = request["messages"][0]["content"]
    assert image_block["type"] == "image"
    assert '"total": "14160.00"' in context["text"]
    assert {tool["name"] for tool in request["tools"]} >= {"submit_review"}
    assert request["cache_control"] == {"type": "ephemeral"}
    assert request["fallbacks"] == "default"


def test_parallel_calls_get_all_their_results_in_one_message(image, extracted_document):
    agent, api = reviewer(
        response(
            tool_use("check_vat_number", {"number": "515555555"}, "a"),
            tool_use("tax_rules_on", {"date": "2026-03-15"}, "b"),
        ),
        response(tool_use("submit_review", SUBMIT, "c")),
    )

    agent.review(image, extracted_document, [])

    results = api.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]


def test_tool_error_is_sent_back_to_the_model(image, extracted_document):
    agent, api = reviewer(
        response(tool_use("tax_rules_on", {"date": "15/03/2026"})),
        response(tool_use("submit_review", SUBMIT, "t2")),
    )

    agent.review(image, extracted_document, [])

    [result] = api.requests[1]["messages"][-1]["content"]
    assert result["is_error"] is True
    assert "YYYY-MM-DD" in result["content"]


def test_invalid_answer_is_refused_and_can_be_fixed(image, extracted_document):
    bad = {**SUBMIT, "verdict": "maybe"}
    agent, api = reviewer(
        response(tool_use("submit_review", bad)),
        response(tool_use("submit_review", SUBMIT, "t2")),
    )

    outcome = agent.review(image, extracted_document, [])

    assert outcome.turns == 2
    [result] = api.requests[1]["messages"][-1]["content"]
    assert result["is_error"] is True


def test_text_only_answer_gets_a_nudge(image, extracted_document):
    text = SimpleNamespace(type="text", text="I think it is fine.")
    agent, api = reviewer(
        response(text, stop_reason="end_turn"),
        response(tool_use("submit_review", SUBMIT)),
    )

    agent.review(image, extracted_document, [])

    assert api.requests[1]["messages"][-1] == {"role": "user", "content": NUDGE}


def test_turn_limit(image, extracted_document):
    loop = [response(tool_use("check_vat_number", {"number": "1"})) for _ in range(3)]
    agent, _ = reviewer(*loop, max_turns=3)

    with pytest.raises(ReviewError, match="No answer after 3 turns"):
        agent.review(image, extracted_document, [])


@pytest.mark.parametrize(
    ("stop_reason", "message"), [("refusal", "refused"), ("max_tokens", "max_tokens")]
)
def test_unusable_stop_reasons(image, extracted_document, stop_reason, message):
    agent, _ = reviewer(response(stop_reason=stop_reason))

    with pytest.raises(ReviewError, match=message):
        agent.review(image, extracted_document, [])


def test_no_fallback_for_haiku(image, extracted_document):
    agent, api = reviewer(
        response(tool_use("submit_review", SUBMIT)), model="claude-haiku-5-5"
    )

    agent.review(image, extracted_document, [])

    assert "fallbacks" not in api.requests[0]


def test_reviewer_needs_an_api_key():
    with pytest.raises(ReviewError, match="ANTHROPIC_API_KEY"):
        create_claude_reviewer(Settings(_env_file=None, anthropic_api_key=None))


def test_reviewer_uses_the_review_model():
    settings = Settings(_env_file=None, anthropic_api_key="k", review_model="m")

    assert create_claude_reviewer(settings).model == "m"


# --- Cost of failures and tracing (ADR 0018, 0019) -----------------------------


def test_errors_carry_the_tokens_already_billed(image, extracted_document):
    agent, _ = reviewer(
        response(tool_use("check_vat_number", {"number": "515555555"})),
        anthropic.APIConnectionError(request=httpx.Request("POST", "https://x")),
    )

    with pytest.raises(ReviewError, match="turn 2") as caught:
        agent.review(image, extracted_document, [])

    assert caught.value.usage == Usage(5000, 300, 4000, 0)  # turn 1 only
    assert caught.value.model == "claude-opus-5-5"


def test_the_turn_limit_error_carries_its_cost(image, extracted_document):
    agent, _ = reviewer(response(SimpleNamespace(type="text", text="Hmm")),
                        max_turns=1)  # fmt: skip

    with pytest.raises(ReviewError) as caught:
        agent.review(image, extracted_document, [])

    assert caught.value.usage == Usage(5000, 300, 4000, 0)


def test_the_agent_run_and_each_tool_are_spans(image, extracted_document, spans):
    agent, _ = reviewer(
        response(
            tool_use("check_vat_number", {"number": "515555555"}, "a"),
            tool_use("no_such_tool", {}, "b"),
        ),
        response(tool_use("submit_review", SUBMIT, "c")),
    )

    agent.review(image, extracted_document, [])

    good, bad, run = spans.get_finished_spans()  # children end first
    assert run.name == "invoke_agent review"
    assert run.attributes["app.review.turns"] == 2
    assert run.attributes["app.review.verdict"] == "confirmed_problem"
    assert run.attributes["gen_ai.usage.input_tokens"] == 10000
    assert good.name == "execute_tool check_vat_number"
    assert good.parent.span_id == run.context.span_id
    assert bad.attributes["gen_ai.tool.call.id"] == "b"
    assert bad.status.status_code == StatusCode.ERROR  # sent back to the model


def test_a_failed_run_is_a_failed_span(image, extracted_document, spans):
    agent, _ = reviewer(response(stop_reason="refusal"))

    with pytest.raises(ReviewError):
        agent.review(image, extracted_document, [])

    [run] = spans.get_finished_spans()
    assert run.status.status_code == StatusCode.ERROR
