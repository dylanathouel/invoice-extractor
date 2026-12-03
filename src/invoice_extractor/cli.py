"""Command line entry point.

uv run invoice-extractor extract samples/tax_invoice_clean.png
uv run invoice-extractor create-tenant "Acme Ltd"
uv run invoice-extractor worker
uv run invoice-extractor dlq-replay
uv run invoice-extractor review --pending
uv run invoice-extractor mcp   (MCP server over stdio, see mcp_server.py)
uv run invoice-extractor eval run --model claude-haiku-5-5   (see evaluation/cli.py)
"""

import argparse
import json
import logging
import signal
import sys
import uuid
from functools import partial
from pathlib import Path

import pika
from sqlalchemy.exc import IntegrityError

from invoice_extractor.config import get_settings
from invoice_extractor.db.repository import create_tenant, list_unreviewed
from invoice_extractor.db.session import create_session_factory
from invoice_extractor.domain.validation import validate_business
from invoice_extractor.evaluation import cli as eval_cli
from invoice_extractor.extraction.base import ExtractionError
from invoice_extractor.extraction.claude import create_claude_extractor
from invoice_extractor.messaging.replay import replay_dead_letters
from invoice_extractor.messaging.topology import Topology
from invoice_extractor.messaging.worker import Worker
from invoice_extractor.processing import (
    extract_then_review,
    mark_failed,
    reset_for_replay,
    review_document,
)
from invoice_extractor.review.agent import create_claude_reviewer
from invoice_extractor.storage import LocalFileStorage

logger = logging.getLogger(__name__)


def _extract(args: argparse.Namespace) -> int:
    extractor = create_claude_extractor(get_settings())
    try:
        document = extractor.extract(Path(args.path)).document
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


def _worker(args: argparse.Namespace) -> int:
    settings = get_settings()
    session_factory = create_session_factory(settings.database_url)
    reviewer = create_claude_reviewer(settings) if settings.review_enabled else None
    worker = Worker(
        pika.URLParameters(settings.rabbitmq_url),
        Topology(),
        handle=partial(
            extract_then_review,
            session_factory,
            LocalFileStorage(settings.storage_dir),
            create_claude_extractor(settings),
            reviewer,
        ),
        give_up=partial(mark_failed, session_factory),
    )

    def stop(signum: int, _frame: object) -> None:
        # First signal: finish the current document, then exit (graceful).
        # Second Ctrl-C: exit now (the unacked message will be redelivered).
        if worker.stopping and signum == signal.SIGINT:
            raise KeyboardInterrupt
        logger.info("Stopping after the current message (Ctrl-C again to force)")
        worker.stop()

    # SIGTERM is what `docker stop` and ECS send before killing a container.
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    worker.run(max_messages=args.max_messages)
    return 0


def _dlq_replay(_args: argparse.Namespace) -> int:
    settings = get_settings()
    session_factory = create_session_factory(settings.database_url)
    replayed = replay_dead_letters(
        pika.URLParameters(settings.rabbitmq_url),
        Topology(),
        reset=partial(reset_for_replay, session_factory),
    )
    print(f"{replayed} message(s) sent back to the queue")
    return 0


def _review(args: argparse.Namespace) -> int:
    """Run the review agent by hand: one document, or every one not reviewed yet."""
    settings = get_settings()
    session_factory = create_session_factory(settings.database_url)
    if args.pending:
        with session_factory() as session:
            ids = list_unreviewed(session, limit=args.limit)
    else:
        ids = [args.document_id]
    reviewer = create_claude_reviewer(settings)
    storage = LocalFileStorage(settings.storage_dir)
    failures = 0
    for document_id in ids:
        try:
            status = review_document(session_factory, storage, reviewer, document_id)
        except Exception as exc:  # noqa: BLE001 - report it, go on with the others
            failures += 1
            print(f"{document_id}: review failed: {exc}", file=sys.stderr)
            continue
        print(f"{document_id}: {status or 'nothing to review'}")
    return 1 if failures else 0


def _mcp(_args: argparse.Namespace) -> int:
    # Imported here: only this command needs the MCP SDK.
    from invoice_extractor.mcp_server import run_stdio

    run_stdio()
    return 0


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("pika").setLevel(logging.WARNING)  # very chatty at INFO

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

    worker = commands.add_parser(
        "worker", help="Consume the queue and extract documents"
    )
    worker.add_argument(
        "--max-messages",
        type=int,
        help="Exit after this many messages (default: never)",
    )
    worker.set_defaults(handler=_worker)

    replay = commands.add_parser(
        "dlq-replay", help="Send the dead-letter queue back for processing"
    )
    replay.set_defaults(handler=_dlq_replay)

    review = commands.add_parser(
        "review", help="Run the review agent on needs_review documents"
    )
    target = review.add_mutually_exclusive_group(required=True)
    target.add_argument("document_id", nargs="?", type=uuid.UUID)
    target.add_argument(
        "--pending", action="store_true", help="Every document not reviewed yet"
    )
    review.add_argument("--limit", type=int, default=20)
    review.set_defaults(handler=_review)

    mcp = commands.add_parser(
        "mcp", help="MCP server over stdio, for AI assistants (needs INVOICE_API_KEY)"
    )
    mcp.set_defaults(handler=_mcp)

    eval_cli.add_commands(commands)

    args = parser.parse_args()
    sys.exit(args.handler(args))


if __name__ == "__main__":
    main()
