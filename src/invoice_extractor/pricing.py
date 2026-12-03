"""Model prices: turn the tokens of one LLM call into dollars (ADR 0014).

Used by the benchmark (cost per document, per model) and by the cost
ledger (ADR 0019). Prices change: they are data with a date, not constants spread
through the code. Update the table and PRICES_AS_OF together.
"""

from dataclasses import dataclass
from decimal import Decimal

from invoice_extractor.extraction.base import Usage

# Anthropic API list prices (first-party API, standard tier).
PRICES_AS_OF = "2026-11"

_PER_TOKEN = Decimal(1_000_000)  # prices are quoted per million tokens


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: Decimal
    output: Decimal  # thinking tokens are billed as output
    cache_read: Decimal  # 0.1 x input
    cache_write: Decimal  # 1.25 x input (5-minute cache)


def _price(input_: str, output: str) -> Price:
    rate = Decimal(input_)
    return Price(
        input=rate,
        output=Decimal(output),
        cache_read=rate * Decimal("0.1"),
        cache_write=rate * Decimal("1.25"),
    )


PRICES: dict[str, Price] = {
    "claude-opus-5-5": _price("4", "20"),
    "claude-sonnet-5-5": _price("2", "10"),
    # Haiku 5.5 has a second rate card for prompts above 100K tokens
    # ($0.50 / $2.50). One document is a few thousand tokens: never reached.
    "claude-haiku-5-5": _price("0.10", "0.50"),
    # Possible targets of a server-side fallback (the model that answered
    # is the one billed).
    "claude-opus-5": _price("5", "25"),
    "claude-sonnet-5": _price("2", "10"),
}


def cost_usd(model: str, usage: Usage) -> Decimal | None:
    """The cost of one call, or None if the model is not in the price table.

    None, not 0: an unknown price must show as "unknown" in a report, never
    as free.
    """
    price = PRICES.get(model)
    if price is None:
        return None
    total = (
        usage.input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_read_input_tokens * price.cache_read
        + usage.cache_creation_input_tokens * price.cache_write
    )
    return total / _PER_TOKEN
