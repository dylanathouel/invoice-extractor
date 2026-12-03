# ADR 0014: Evaluation harness and model benchmark

## Status
Accepted (2026-12-03)

## Context
Unit tests check the code around the LLM with a fake model. They say nothing
about the real question: on real documents, how often is each field right?
Without a number we cannot choose a model, change the prompt safely, or
claim anything in the README. The benchmark is also the public centerpiece
of the project.

## Decision 1: a synthetic, annotated dataset in the repository
`scripts/make_dataset.py` draws 30 fictitious documents (`eval/dataset/`):
the three document types, Hebrew / English / bilingual, table layouts, till
receipts, phone-photo scans, and traps (a VAT amount printed wrong, an
absent allocation number, a due date and an order number next to the real
ones, a VAT-inclusive receipt with no subtotal, a USD invoice that also
shows ILS amounts). Each document has a JSON file with its ground truth.

- **The truth is what is printed**, even when it is wrong. Extraction copies;
  business validation judges (ADR 0001). A model that "fixes" a wrong VAT
  amount is wrong.
- **Generated, not hand-labelled**: the same data draws the image and writes
  the truth, so a labelling typo is impossible. A generator bug is still
  possible (one was found, see Consequences), which is why every mistake is
  read by a human before blaming the model.
- **Synthetic, so it can be public**: real invoices never go in the
  repository. `--dataset data/eval` runs the same harness on a private set
  of real documents (`data/` is gitignored).
- `also_accepted` lists other right answers when a value is printed twice
  (a bilingual company name).

Options rejected: a public dataset (none for Israeli tax documents in
Hebrew), hand-labelling real invoices (private, slow, cannot be published).

## Decision 2: field-level scoring with four kinds of mistakes
Each field is compared after light normalization (Decimal values compared as
numbers, VAT numbers as digits only, names ignoring case, spaces and Hebrew
quote styles). The outcome is one of: correct, **missed** (printed, returned
null), **hallucinated** (not printed, invented), **wrong**, or **error** (the
call failed). Missed is the safe mistake: validation sends the document to
review. Hallucinated and wrong are dangerous: they look like real data.

Metrics per model: field accuracy, exact documents (all 14 fields right),
**same decision** (the extraction yields the same business issues as the
truth, so the same status), cost per document, latency p50/p95. Exact
documents carry a 95% Wilson interval: with 30 documents, "100%" means
"probably above 89%", and the report says so.

## Decision 3: store raw outputs, score later
A run file (`eval/runs/*.json`) keeps what the model returned, the tokens,
the cost, the latency and a fingerprint of the prompt + schema. Scores are
computed from it. When a scoring rule improves, old runs are scored again
for free. Committed baselines (`eval/baselines/<model>.json`) are the
reference runs; `eval/RESULTS.md` is generated from them.

## Decision 4: regression check with a tolerance
`invoice-extractor eval compare BASELINE CURRENT` exits 1 when the overall
field accuracy or the same-decision rate drops by more than 2 points, or one
field by more than 10 points, and always lists every field that flipped.
LLM output varies between identical runs (Haiku's few mistakes changed
from run to run), so "any change fails" would fail all the time.

It runs from a **manual** GitHub workflow (`eval.yml`), not on every push:
it costs money and needs the API key as a repository secret. The free part
(scoring, comparison, report) is covered by unit tests in the normal CI.

## Decision 5: cost from the response, prices as dated data
The extractor now returns `Extraction(document, model, usage)`: the tokens
of the response and the model that actually answered (a server-side
fallback can switch models). `pricing.py` holds the price table with its
date; an unknown model costs "unknown", never 0. Phase 6 reuses both for the
cost per tenant. Haiku 5.5 has no server-side fallback: the parameter is
only sent to the models that accept it.

The Message Batches API would halve the price (asynchronous, up to 24 h),
but it does not accept server-side fallbacks. Fine for a nightly benchmark
on a bigger dataset; not needed at 30 documents and about $1 per full run.

## Consequences
- First run: every model scored ~100% on 22 clean cases. A benchmark where
  everyone wins measures nothing (ceiling effect): 8 hard cases were added.
- One "Opus mistake" on the hard cases was a generator bug (the VAT-inclusive
  receipt printed net prices). Fixed in the generator, and the reason the
  error analysis reads each mistake.
- Results (`eval/RESULTS.md`, analysis in `eval/ANALYSIS.md`): Opus 5.5 and
  Sonnet 5.5 are perfect on this set; Haiku 5.5 makes 1-2 field mistakes per
  30 documents at 1/17 of Sonnet's price. The synthetic set is still too
  clean to separate Opus from Sonnet: real documents are the next step.
- Only Claude models are compared for now. The `Extractor` protocol lets
  another provider be added as one class; its run files work unchanged.
