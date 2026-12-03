# Evaluation

How accurate is the extraction, per field and per model? Method and choices:
[ADR 0014](../docs/adr/0014-evaluation-harness.md).

| Path | What |
|---|---|
| `dataset/` | 30 fictitious documents + their ground truth (`<case>.json`) |
| `baselines/` | Reference run of each model (raw outputs, tokens, cost) |
| `RESULTS.md` | Benchmark page, generated from the baselines |
| `ANALYSIS.md` | What the mistakes mean (written by hand) |
| `runs/` | Your own runs (gitignored) |

```bash
# Regenerate the dataset (macOS font; deterministic)
uv run python scripts/make_dataset.py

# Run one model on the dataset: paid, about $0.02 (Haiku) to $0.62 (Opus)
uv run invoice-extractor eval run --model claude-haiku-5-5 --max-cost 1

# Did my prompt change make things worse? Exit code 1 if yes.
uv run invoice-extractor eval compare eval/baselines/claude-haiku-5-5.json eval/runs/<run>.json

# Rebuild the benchmark page
uv run invoice-extractor eval report eval/baselines/claude-*.json --output eval/RESULTS.md

# Same harness on private real documents (never committed)
uv run invoice-extractor eval run --dataset data/eval --output data/eval-run.json
```
