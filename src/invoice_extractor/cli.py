"""Command line entry point.

uv run invoice-extractor extract samples/tax_invoice_clean.png
uv run invoice-extractor create-tenant "Acme Ltd"
"""

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from invoice_extractor.config import Settings, get_settings
from invoice_extractor.db.repository import create_tenant
from invoice_extractor.db.session import create_session_factory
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


def _create_tenant(args: argparse.Namespace) -> int:
    session_factory = create_session_factory(get_settings().database_url)
    try:
        # begin(): commit at the end of the block, rollback on error.
        with session_factory.begin() as session:
            tenant, api_key = create_tenant(session, args.name)
    except IntegrityError:
        print(f"A tenant named {args.name!r} already exists.", file=sys.stderr)
        return 1

    print(f"Tenant created: {tenant.name} ({tenant.id})")
    # Only the hash is stored (ADR 0007): this is the only time the key exists.
    print(f"API key (shown once, store it now): {api_key}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="invoice-extractor")
    commands = parser.add_subparsers(dest="command", required=True)

    extract = commands.add_parser(
        "extract", help="Extract one document (calls the LLM)"
    )
    extract.add_argument("path", help="PDF or image file")
    extract.set_defaults(handler=_extract)

    tenant = commands.add_parser(
        "create-tenant", help="Create a tenant and print its API key"
    )
    tenant.add_argument("name", help="Tenant name (unique)")
    tenant.set_defaults(handler=_create_tenant)

    args = parser.parse_args()
    sys.exit(args.handler(args))


if __name__ == "__main__":
    main()
