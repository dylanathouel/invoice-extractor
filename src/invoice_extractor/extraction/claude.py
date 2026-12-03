"""Extractor implementation for Claude, with structured output (ADR 0005)."""

import base64
from pathlib import Path

import anthropic
from pydantic import ValidationError

from invoice_extractor.config import Settings
from invoice_extractor.domain.models import ExtractedDocument
from invoice_extractor.extraction.base import (
    MEDIA_TYPES,
    Extraction,
    ExtractionError,
    InvalidOutputError,
    Usage,
)
from invoice_extractor.extraction.prompt import SYSTEM_PROMPT, USER_INSTRUCTION

# The JSON Schema of our model, adapted to what the API accepts.
# Computed once, when the module is imported.
OUTPUT_SCHEMA = anthropic.transform_schema(ExtractedDocument)

# Models that accept server-side refusal fallbacks (ADR 0005). Haiku 5.5 has
# none: the parameter would be rejected, so it is only sent to these models.
FALLBACK_MODELS = frozenset(
    {
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-sonnet-5-5",
    }
)


class ClaudeExtractor:
    """Implements the Extractor protocol with the Anthropic SDK."""

    def __init__(self, client: anthropic.Anthropic, model: str) -> None:
        # The client is passed in (dependency injection), not created here:
        # tests can pass a fake client and never call the real API.
        self._client = client
        self.model = model

    def extract(self, path: Path) -> Extraction:
        try:
            response = self._create(path)
        except anthropic.BadRequestError as exc:
            # 400: the API rejects THIS request (unreadable or too large file).
            # Sending it again cannot work: permanent failure. Other API
            # errors (429 rate limit, 5xx, network) are temporary: they are
            # retried by the SDK, then by the queue worker (ADR 0010).
            raise ExtractionError("The model API rejected the document") from exc
        usage = usage_from_api(response.usage)
        try:
            document = _parse_response(response)
        except ExtractionError as exc:
            # Refusal, cut or invalid JSON: the tokens were billed anyway.
            exc.usage, exc.model = usage, response.model
            raise
        return Extraction(document=document, model=response.model, usage=usage)

    def _create(self, path: Path):
        fallback = {}
        if self.model in FALLBACK_MODELS:
            # If Claude declines the request, the API retries it on another
            # model inside the same call.
            fallback = {
                "betas": ["server-side-fallback-2026-07-01"],
                "fallbacks": "default",
            }
        return self._client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": [
                        document_block(path),
                        {"type": "text", "text": USER_INSTRUCTION},
                    ],
                }
            ],
            output_config={
                "effort": "medium",
                "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
            },
            **fallback,
        )


def document_block(path: Path) -> dict:
    """Read the file and build the content block the API expects.

    PDF:   {"type": "document", "source": {"type": "base64",
                "media_type": "application/pdf", "data": <base64 str>}}
    Image: {"type": "image", "source": {"type": "base64",
                "media_type": "image/png", "data": <base64 str>}}
    """
    # 1. The media type, from the extension
    extension = path.suffix.lower()  # ".PDF" -> ".pdf"
    media_type = MEDIA_TYPES.get(extension)  # None if unknown
    if media_type is None:
        raise ExtractionError(f"Unsupported file type: {path.name}")

    # 2. The file bytes, encoded as base64 text
    data = base64.standard_b64encode(path.read_bytes()).decode()

    # 3. The block: "document" for a PDF, "image" for everything else
    block_type = "document" if media_type == "application/pdf" else "image"
    return {
        "type": block_type,
        "source": {"type": "base64", "media_type": media_type, "data": data},
    }


def _parse_response(response) -> ExtractedDocument:
    """Turn the API response into an ExtractedDocument, or raise ExtractionError.

    Check in this order, because the reason matters for debugging:
    1. response.stop_reason == "refusal": the model declined
       (even after fallback). The text is not our JSON.
    2. response.stop_reason == "max_tokens": the JSON was cut, it is invalid.
    3. Find the first block with block.type == "text" (thinking blocks may
       come before it). No text block -> ExtractionError.
    4. ExtractedDocument.model_validate_json(text). Pydantic ValidationError
       -> InvalidOutputError (ADR 0001: schema failure = system failure,
       retried by the worker).
       Hint: `raise ExtractionError(...) from exc` keeps the original error.
    """
    # 1 and 2: the model refused, or the output was cut
    if response.stop_reason == "refusal":
        raise ExtractionError("The model refused to process the document")
    if response.stop_reason == "max_tokens":
        raise ExtractionError(
            "The output was cut by max_tokens: the JSON is incomplete"
        )

    # 3: the first text block (thinking blocks may come before it)
    text = None
    for block in response.content:
        if block.type == "text":
            text = block.text
            break
    if text is None:
        raise ExtractionError("The response has no text block")

    # 4: the JSON must match our schema (ADR 0001, level 1)
    try:
        return ExtractedDocument.model_validate_json(text)
    except ValidationError as exc:
        raise InvalidOutputError("The JSON does not match the schema") from exc


def usage_from_api(usage) -> Usage:
    """Copy the token counts of the response (the cache fields may be None)."""
    return Usage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_input_tokens=usage.cache_read_input_tokens or 0,
        cache_creation_input_tokens=usage.cache_creation_input_tokens or 0,
    )


def create_claude_extractor(settings: Settings) -> ClaudeExtractor:
    """Build a ClaudeExtractor from the application settings."""
    if settings.anthropic_api_key is None:
        raise ExtractionError("ANTHROPIC_API_KEY is not set (see .env.example)")
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value())
    return ClaudeExtractor(client=client, model=settings.extraction_model)
