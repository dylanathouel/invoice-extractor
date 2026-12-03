"""CLI tests: each command is run through main(), like from a terminal.

The expensive parts (LLM, worker loop, broker) are replaced with fakes;
the database is the test database.
"""

import json
import signal
import sys
import uuid

import pytest

from invoice_extractor import cli
from invoice_extractor.db import repository
from invoice_extractor.extraction.base import ExtractionError, Usage


def run_cli(monkeypatch, *args: str) -> int:
    """Run `invoice-extractor <args>` and return its exit code."""
    monkeypatch.setattr(sys, "argv", ["invoice-extractor", *args])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    return exc_info.value.code


# --- extract -----------------------------------------------------------------


def test_extract_prints_the_result_as_json(
    monkeypatch, capsys, fake_extractor, tmp_path
):
    monkeypatch.setattr(cli, "create_claude_extractor", lambda settings: fake_extractor)

    assert run_cli(monkeypatch, "extract", str(tmp_path / "invoice.png")) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed"
    assert result["document"]["total"] == "14160.00"
    assert result["issues"] == []


def test_extract_failure_exits_with_an_error(
    monkeypatch, capsys, fake_extractor, tmp_path
):
    fake_extractor.error = ExtractionError("The model refused")
    monkeypatch.setattr(cli, "create_claude_extractor", lambda settings: fake_extractor)

    assert run_cli(monkeypatch, "extract", str(tmp_path / "invoice.png")) == 1
    assert "The model refused" in capsys.readouterr().err


# --- create-tenant -----------------------------------------------------------


def test_create_tenant_prints_a_working_api_key(monkeypatch, capsys, session_factory):
    monkeypatch.setattr(cli, "create_session_factory", lambda url: session_factory)

    assert run_cli(monkeypatch, "create-tenant", "Acme") == 0

    api_key = capsys.readouterr().out.strip().rsplit(": ", 1)[1]
    with session_factory() as session:
        assert repository.get_tenant_by_api_key(session, api_key).name == "Acme"


def test_create_tenant_twice_fails(monkeypatch, capsys, session_factory):
    monkeypatch.setattr(cli, "create_session_factory", lambda url: session_factory)
    run_cli(monkeypatch, "create-tenant", "Acme")

    assert run_cli(monkeypatch, "create-tenant", "Acme") == 1
    assert "already exists" in capsys.readouterr().err


# --- worker ------------------------------------------------------------------


class FakeWorker:
    """Replaces messaging.worker.Worker: records how it was built and run."""

    def __init__(self, parameters, topology, handle, give_up) -> None:
        self.handle = handle
        self.give_up = give_up
        self.stopping = False
        self.max_messages = "not run"

    def run(self, max_messages=None) -> None:
        self.max_messages = max_messages

    def stop(self) -> None:
        self.stopping = True


@pytest.fixture
def worker_command(monkeypatch, fake_extractor, fake_reviewer):
    """Run `worker` with a fake Worker; returns (worker, signal handlers)."""
    workers: list[FakeWorker] = []
    handlers = {}

    def build_worker(*args, **kwargs):
        workers.append(FakeWorker(*args, **kwargs))
        return workers[-1]

    def record_handler(signum, handler):
        # Record the handler instead of installing it in the test process.
        handlers[signum] = handler

    monkeypatch.setattr(cli, "Worker", build_worker)
    monkeypatch.setattr(cli, "create_claude_extractor", lambda settings: fake_extractor)
    monkeypatch.setattr(cli, "create_claude_reviewer", lambda settings: fake_reviewer)
    monkeypatch.setattr(signal, "signal", record_handler)

    def run(*args):
        assert run_cli(monkeypatch, "worker", *args) == 0
        return workers[-1], handlers

    return run


def test_worker_command_runs_the_worker(worker_command):
    worker, _ = worker_command("--max-messages", "3")

    assert worker.max_messages == 3


def test_sigterm_stops_the_worker_gracefully(worker_command):
    worker, handlers = worker_command()

    handlers[signal.SIGTERM](signal.SIGTERM, None)

    assert worker.stopping  # finishes the current message, then exits


def test_second_ctrl_c_forces_the_exit(worker_command):
    _, handlers = worker_command()
    handlers[signal.SIGINT](signal.SIGINT, None)  # first: graceful

    with pytest.raises(KeyboardInterrupt):
        handlers[signal.SIGINT](signal.SIGINT, None)  # second: now


# --- dlq-replay --------------------------------------------------------------


def test_dlq_replay_reports_how_many_messages(monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "replay_dead_letters", lambda parameters, topology, reset: 2
    )

    assert run_cli(monkeypatch, "dlq-replay") == 0
    assert "2 message(s) sent back" in capsys.readouterr().out


# --- review ------------------------------------------------------------------


@pytest.fixture
def review_command(monkeypatch, session_factory, fake_reviewer):
    monkeypatch.setattr(cli, "create_session_factory", lambda url: session_factory)
    monkeypatch.setattr(cli, "create_claude_reviewer", lambda settings: fake_reviewer)
    calls = []

    def fake_review(factory, storage, reviewer, document_id):
        calls.append(document_id)
        if str(document_id).startswith("0"):
            raise RuntimeError("API down")
        return "completed"

    monkeypatch.setattr(cli, "review_document", fake_review)
    return calls


def test_review_one_document(monkeypatch, capsys, review_command):
    document_id = "f" * 8 + "-0000-0000-0000-" + "0" * 12

    assert run_cli(monkeypatch, "review", document_id) == 0
    assert f"{document_id}: completed" in capsys.readouterr().out


def test_review_pending_goes_on_after_a_failure(monkeypatch, capsys, review_command):
    ids = [uuid.UUID(int=1), uuid.UUID("f" * 32)]  # the first one fails
    monkeypatch.setattr(cli, "list_unreviewed", lambda session, limit: ids)

    assert run_cli(monkeypatch, "review", "--pending") == 1
    assert review_command == ids
    captured = capsys.readouterr()
    assert "review failed: API down" in captured.err
    assert "completed" in captured.out


# --- usage -------------------------------------------------------------------


@pytest.fixture
def usage_command(monkeypatch, session_factory):
    monkeypatch.setattr(cli, "create_session_factory", lambda url: session_factory)
    with session_factory.begin() as session:
        for name, calls in [("Acme", 1), ("Beta", 2)]:
            tenant, _ = repository.create_tenant(session, name)
            document = repository.add_document(
                session,
                document_id=uuid.uuid4(),
                tenant_id=tenant.id,
                filename="invoice.png",
                content_type="image/png",
                size_bytes=1,
                sha256=uuid.uuid4().hex * 2,
                storage_key="key",
            )
            for _ in range(calls):
                repository.add_llm_call(
                    session,
                    tenant_id=tenant.id,
                    document_id=document.id,
                    purpose="extraction",
                    model="claude-opus-5-5",
                    usage=Usage(input_tokens=1_000_000),  # $4
                    succeeded=True,
                )


def test_usage_lists_each_tenant_most_expensive_first(
    monkeypatch, capsys, usage_command
):
    assert run_cli(monkeypatch, "usage") == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("LLM usage for ")
    assert lines[2].split() == ["Beta", "1", "2", "8.0000"]
    assert lines[3].split() == ["Acme", "1", "1", "4.0000"]
    assert lines[4].split() == ["Total", "3", "12.0000"]


def test_usage_of_a_month_without_calls(monkeypatch, capsys, usage_command):
    assert run_cli(monkeypatch, "usage", "--month", "2020-01") == 0

    assert "No LLM call." in capsys.readouterr().out


def test_usage_refuses_a_bad_month(monkeypatch, capsys):
    assert run_cli(monkeypatch, "usage", "--month", "2026-13") == 2  # argparse

    assert "YYYY-MM" in capsys.readouterr().err
