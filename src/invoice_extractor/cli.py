"""Command line entry point.

uv run invoice-extractor extract samples/tax_invoice_clean.png
"""

import argparse
import json
import sys
from pathlib import Path

from invoice_extractor.config import Settings
from invoice_extractor.domain.validation import validate_business
from invoice_extractor.extraction.base import ExtractionError
from invoice_extractor.extraction.claude import create_claude_extractor


def _extract(args: argparse.Namespace) -> int:
    extractor = create_claude_extractor(Settings())
    try:
        document = extractor.extract(Path(args.path))
    except ExtractionError as exc:
        print(f"Extraction failed: {exc}", file=sys.stderr)
        return 1

    issues = validate_business(document)
    result = {
        "status": "needs_review" if issues else "completed",
        "document": document.model_dump(mode="json"),
        "issues": [issue.model_dump(mode="json") for issue in issues],
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="invoice-extractor")
    commands = parser.add_subparsers(dest="command", required=True)

    extract = commands.add_parser(
        "extract", help="Extract one document (calls the LLM)"
    )
    extract.add_argument("path", help="PDF or image file")
    extract.set_defaults(handler=_extract)

    args = parser.parse_args()
    sys.exit(args.handler(args))


if __name__ == "__main__":
    main()
