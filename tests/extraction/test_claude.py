"""Tests for the Claude extractor. No real API call: the client is faked."""

import base64
import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from pydantic import ValidationError

from invoice_extractor.config import Settings
from invoice_extractor.domain.models import DocumentType, ExtractedDocument
from invoice_extractor.extraction.base import (
    ExtractionError,
    InvalidOutputError,
    Usage,
)
from invoice_extractor.extraction.claude import (
    FALLBACK_MODELS,
    OUTPUT_SCHEMA,
    ClaudeExtractor,
    _parse_response,
    create_claude_extractor,
    document_block,
)

# --- Fakes -------------------------------------------------------------------


def fake_response(
    text: str | None, stop_reason: str = "end_turn", model: str = "test-model"
) -> SimpleNamespace:
    """An object shaped like the API response: .stop_reason, .content, .usage."""
    content = [SimpleNamespace(type="thinking", thinking="")]  # ignored block
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    usage = SimpleNamespace(
        input_tokens=1500,
        output_tokens=400,
        cache_read_input_tokens=None,  # the API sends null when unused
        cache_creation_input_tokens=0,
    )
    return SimpleNamespace(
        stop_reason=stop_reason, content=content, model=model, usage=usage
    )


class FakeMessages:
    """Imitates client.beta.messages: records each call, returns a fixed response."""

    def __init__(self, response: SimpleNamespace) -> None:
        self.response = response
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.response, Exception):
            raise self.response  # simulate an API error
        return self.response


def fake_client(response: SimpleNamespace) -> SimpleNamespace:
    """An object shaped like anthropic.Anthropic: client.beta.messages.create(...)."""
    return SimpleNamespace(beta=SimpleNamespace(messages=FakeMessages(response)))


# --- document_block ---------------------------------------------------------
# tmp_path is a pytest fixture: a new empty folder for each test.


def test_pdf_becomes_adocument_block(tmp_path):
    path = tmp_path / "invoice.pdf"
    path.write_bytes(b"%PDF-fake")

    block = document_block(path)

    assert block["type"] == "document"
    assert block["source"]["media_type"] == "application/pdf"
    # The data must decode back to the exact file bytes.
    assert base64.standard_b64decode(block["source"]["data"]) == b"%PDF-fake"


@pytest.mark.parametrize(
    ("filename", "media_type"),
    [
        ("scan.png", "image/png"),
        ("scan.jpg", "image/jpeg"),
        ("scan.jpeg", "image/jpeg"),
        ("scan.webp", "image/webp"),
        ("SCAN.PNG", "image/png"),  # extension case does not matter
    ],
)
def test_image_becomes_an_image_block(tmp_path, filename, media_type):
    path = tmp_path / filename
    path.write_bytes(b"fake image")

    block = document_block(path)

    assert block["type"] == "image"
    assert block["source"]["media_type"] == media_type


@pytest.mark.parametrize("filename", ["notes.docx", "data.csv", "no_extension"])
def test_unsupported_file_is_rejected(tmp_path, filename):
    path = tmp_path / filename
    path.write_bytes(b"x")

    with pytest.raises(ExtractionError):
        document_block(path)


# --- _parse_response ---------------------------------------------------------


def test_valid_json_becomes_a_document(valid_payload):
    doc = _parse_response(fake_response(json.dumps(valid_payload)))

    assert isinstance(doc, ExtractedDocument)
    assert doc.document_type == DocumentType.TAX_INVOICE


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (fake_response(None, stop_reason="refusal"), "refusal"),
        (fake_response('{"document_type": "rec', stop_reason="max_tokens"), "cut"),
        (fake_response(None), "no text block"),
    ],
)
def test_unusable_response_raises_a_permanent_error(response, reason):
    with pytest.raises(ExtractionError) as exc_info:
        _parse_response(response)

    # Same file, same answer: retrying would only cost money (ADR 0010).
    assert not exc_info.value.retryable


def test_schema_mismatch_keeps_the_pydantic_error(valid_payload):
    del valid_payload["total"]

    with pytest.raises(InvalidOutputError) as exc_info:
        _parse_response(fake_response(json.dumps(valid_payload)))

    # `raise ... from exc` stores the original error in __cause__.
    assert isinstance(exc_info.value.__cause__, ValidationError)
    # ADR 0001: a schema failure is a system failure, worth another attempt.
    assert exc_info.value.retryable


# --- ClaudeExtractor.extract (end to end, fake client) -----------------------


def test_extract_sends_the_document_and_returns_the_result(tmp_path, valid_payload):
    path = tmp_path / "invoice.pdf"
    path.write_bytes(b"%PDF-fake")
    client = fake_client(fake_response(json.dumps(valid_payload)))
    extractor = ClaudeExtractor(client=client, model="test-model")

    extraction = extractor.extract(path)

    assert extraction.document.document_number == "2026-0042"
    assert extraction.model == "test-model"
    assert extraction.usage == Usage(input_tokens=1500, output_tokens=400)
    # What was sent to the API:
    [call] = client.beta.messages.calls  # exactly one call
    assert call["model"] == "test-model"
    assert call["output_config"]["format"]["schema"] == OUTPUT_SCHEMA
    first_block = call["messages"][0]["content"][0]
    assert first_block["type"] == "document"


def test_the_model_that_answered_is_recorded(tmp_path, valid_payload):
    """After a server-side fallback, another model wrote the answer."""
    path = tmp_path / "invoice.png"
    path.write_bytes(b"png")
    response = fake_response(json.dumps(valid_payload), model="claude-opus-5")
    extractor = ClaudeExtractor(client=fake_client(response), model="claude-opus-5-5")

    assert extractor.extract(path).model == "claude-opus-5"


def test_an_unusable_answer_still_reports_what_it_cost(tmp_path):
    """The model answered (and was billed), but not with our JSON: the
    cost ledger needs the tokens anyway (ADR 0019)."""
    path = tmp_path / "invoice.png"
    path.write_bytes(b"png")
    response = fake_response("not json", model="claude-opus-5-5")
    extractor = ClaudeExtractor(client=fake_client(response), model="claude-opus-5-5")

    with pytest.raises(InvalidOutputError) as caught:
        extractor.extract(path)

    assert caught.value.usage == Usage(input_tokens=1500, output_tokens=400)
    assert caught.value.model == "claude-opus-5-5"


@pytest.mark.parametrize(
    ("model", "has_fallback"),
    [
        ("claude-opus-5-5", True),
        ("claude-sonnet-5-5", True),
        ("claude-haiku-5-5", False),
    ],
)
def test_fallback_is_only_sent_to_models_that_accept_it(
    tmp_path, valid_payload, model, has_fallback
):
    path = tmp_path / "invoice.png"
    path.write_bytes(b"png")
    client = fake_client(fake_response(json.dumps(valid_payload)))

    ClaudeExtractor(client=client, model=model).extract(path)

    [call] = client.beta.messages.calls
    assert ("fallbacks" in call) == has_fallback == (model in FALLBACK_MODELS)


def api_error(error_class, status_code: int) -> anthropic.APIStatusError:
    """A real SDK exception, as raised for an HTTP error status."""
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(status_code, request=request)
    return error_class("error", response=response, body=None)


def test_rejected_document_is_a_permanent_error(tmp_path):
    path = tmp_path / "invoice.png"
    path.write_bytes(b"not really a png")
    client = fake_client(api_error(anthropic.BadRequestError, 400))
    extractor = ClaudeExtractor(client=client, model="test-model")

    with pytest.raises(ExtractionError) as exc_info:
        extractor.extract(path)

    assert not exc_info.value.retryable


def test_temporary_api_errors_are_not_hidden(tmp_path):
    """429 / 5xx propagate as they are: the worker retries them later."""
    path = tmp_path / "invoice.png"
    path.write_bytes(b"png")
    client = fake_client(api_error(anthropic.RateLimitError, 429))
    extractor = ClaudeExtractor(client=client, model="test-model")

    with pytest.raises(anthropic.RateLimitError):
        extractor.extract(path)


# --- create_claude_extractor -------------------------------------------------


def test_extractor_needs_an_api_key():
    with pytest.raises(ExtractionError, match="ANTHROPIC_API_KEY"):
        create_claude_extractor(Settings(_env_file=None, anthropic_api_key=None))


def test_extractor_uses_the_configured_model():
    settings = Settings(
        _env_file=None, anthropic_api_key="test-key", extraction_model="m"
    )

    assert create_claude_extractor(settings).model == "m"
