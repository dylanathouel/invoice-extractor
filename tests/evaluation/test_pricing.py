from decimal import Decimal

from invoice_extractor.extraction.base import Usage
from invoice_extractor.pricing import PRICES, cost_usd


def test_cost_adds_every_kind_of_token():
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_read_input_tokens=1_000_000,
        cache_creation_input_tokens=1_000_000,
    )

    # Opus 5.5: $4 in, $20 out, cache read 0.1 x 4, cache write 1.25 x 4
    assert cost_usd("claude-opus-5-5", usage) == Decimal(4) + 20 + Decimal("0.4") + 5


def test_a_typical_document_costs_cents():
    usage = Usage(input_tokens=3000, output_tokens=800)

    assert cost_usd("claude-haiku-5-5", usage) == Decimal("0.0007")


def test_unknown_model_has_no_price():
    """Unknown means unknown, never free."""
    assert cost_usd("some-other-model", Usage(input_tokens=10)) is None


def test_the_benchmarked_models_have_a_price():
    assert {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"} <= set(PRICES)
