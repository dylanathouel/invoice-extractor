# Error analysis

Benchmark of 2026-12-03, 30 synthetic documents, prompt `a049e1ce7bda`.
Numbers: [RESULTS.md](RESULTS.md).

## What the numbers say

| | Opus 5.5 | Sonnet 5.5 | Haiku 5.5 |
|---|---|---|---|
| Field accuracy | 100% | 100% | 99.5% |
| Cost / document | $0.020 | $0.010 | $0.0006 |

1. **Opus and Sonnet cannot be told apart on this set.** Both are perfect;
   Sonnet costs half. The 95% interval (89-100% exact documents) says the
   set is too small and too clean to rank them. Ranking them needs real,
   messier documents (`--dataset data/eval`).
2. **Haiku is 17x cheaper than Sonnet** and makes 1-2 field mistakes per 30
   documents. Over three runs it never made the same set of mistakes twice:
   its errors are partly random, which is why the regression check has a
   tolerance (ADR 0014).
3. **Latency is not a differentiator**: 2-3 s median for all three, most of
   it reading a ~4,200-token image.

## Every Haiku mistake, over three runs

| Case | Field | Truth | Haiku | Kind | Runs |
|---|---|---|---|---|---|
| `r_he_exempt_cash` | subtotal | null | 900 | hallucinated | 2 of 3 |
| `r_he_cheque` | payment_method | cheque | null | missed | 1 of 3 |
| `r_narrow_credit` | payment_method | credit_card | other | wrong | 1 of 3 |

- **Exempt dealer receipt, subtotal = total.** An exempt dealer (עוסק פטור)
  prints no VAT breakdown, so subtotal must be null. Haiku copies the total
  into it: the "never compute a value that is not printed" rule is the one
  small models break first. Harmless here (no business rule changes), but
  the same habit on a tax invoice would hide a missing field.
  *Possible fix*: one prompt line about exempt dealers. Must be measured:
  run Haiku 3 times before and after, compare (a single run is noise).
- **`צ'ק` read as nothing.** The geresh (׳) spelling of "cheque" is less
  common in training text than the English word. This one *did* change the
  decision: a receipt without a payment method gets a `missing_field` issue.
- **`אשראי` (credit) without the word "card"** classified as `other`.
  Arguably ambiguous; a till receipt always means a card.

## A "model mistake" that was ours

In the first run of the hard cases, Opus returned subtotal 83.06 on the
VAT-inclusive receipt where the truth said null. Reading the image showed
the generator printed the item at its NET price, so 83.06 was on the page
and Opus was right. The generator was fixed (items now include VAT, as on a
real till receipt). Lesson: read each mistake before blaming the model; a
benchmark has bugs too.

## Why a second batch of cases

The first 22 cases gave ~100% to every model: a ceiling effect, the
benchmark measured nothing. The 8 `hard_*` cases add what goes wrong in real
documents: a due date and an order number next to the real date and number,
a discount between the item lines and the subtotal, cash rounding, a USD
invoice that also shows ILS amounts, and two low-resolution skewed photos.
Opus and Sonnet passed all of them, which says the next gain will come from
real documents, not from more synthetic ones.

## Domain finding

On the VAT-inclusive till receipt, the truth itself gets a `missing_field`
issue (subtotal is required on a tax invoice-receipt). Many small shops
print only "of which VAT" (מתוכו מע"מ). Before production, check with an
accountant whether the subtotal can be derived (total - VAT) for these
documents, and adapt the rule, not the extraction.
