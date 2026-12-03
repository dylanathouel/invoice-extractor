"""Structured logs: JSON lines, context fields, trace ids (ADR 0017)."""

import contextvars
import json
import logging
import threading

import pytest
from opentelemetry import trace

from invoice_extractor.observability.logs import (
    HANDLER_NAME,
    bind,
    configure_logging,
    current_context,
    log_context,
)

logger = logging.getLogger("invoice_extractor.test")


@pytest.fixture
def json_logs(capsys):
    """Configure JSON logs; return a function giving the lines written so far."""
    configure_logging("INFO", "json")

    def lines() -> list[dict]:
        return [json.loads(line) for line in capsys.readouterr().err.splitlines()]

    yield lines
    configure_logging("INFO", "text")


def test_a_line_is_one_json_object(json_logs):
    logger.info("Document %s handled", "abc", extra={"status": "completed"})

    [line] = json_logs()
    assert line["level"] == "INFO"
    assert line["logger"] == "invoice_extractor.test"
    assert line["message"] == "Document abc handled"
    assert line["status"] == "completed"  # extra={...} becomes a field
    assert line["timestamp"].endswith("+00:00")  # UTC, ISO 8601


def test_context_fields_are_on_every_line_of_the_block(json_logs):
    with log_context(request_id="r1"):
        logger.info("inside")
        with log_context(document_id="d1"):
            logger.info("nested")
    logger.info("outside")

    inside, nested, outside = json_logs()
    assert inside["request_id"] == "r1"
    assert "document_id" not in inside
    assert (nested["request_id"], nested["document_id"]) == ("r1", "d1")
    assert "request_id" not in outside


def test_bind_is_seen_by_every_copy_of_the_context():
    """FastAPI runs a dependency and the route in two threads, each with a
    copy of the request's context: a tenant bound in one shows in the other."""
    with log_context(request_id="r1"):
        copy = contextvars.copy_context()
        thread = threading.Thread(
            target=copy.run, args=(bind,), kwargs={"tenant_id": 7}
        )
        thread.start()
        thread.join()

        assert current_context() == {"request_id": "r1", "tenant_id": "7"}
    assert current_context() == {}


def test_bind_outside_any_block_does_nothing():
    """No block end would ever clear it: it would leak into later lines."""
    bind(tenant_id="t1")

    assert current_context() == {}


def test_none_values_are_left_out():
    with log_context(document_id=None, request_id="r1"):
        bind(tenant_id=None)

        assert current_context() == {"request_id": "r1"}


def test_trace_ids_link_a_line_to_its_trace(json_logs, spans):
    with trace.get_tracer("test").start_as_current_span("job") as span:
        logger.info("in a span")
    logger.info("no span")

    in_span, no_span = json_logs()
    assert in_span["trace_id"] == format(span.get_span_context().trace_id, "032x")
    assert in_span["span_id"] == format(span.get_span_context().span_id, "016x")
    assert "trace_id" not in no_span


def test_an_exception_is_one_field_not_many_lines(json_logs):
    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("failed")

    [line] = json_logs()
    assert "ValueError: boom" in line["exception"]
    assert "Traceback" in line["exception"]


def test_text_format_ends_with_the_context(capsys):
    configure_logging("INFO", "text")
    with log_context(document_id="d1"):
        logger.warning("retry later")

    err = capsys.readouterr().err
    assert "WARNING invoice_extractor.test: retry later [document_id=d1]" in err


def test_configure_twice_keeps_one_handler():
    configure_logging("INFO", "text")
    configure_logging("DEBUG", "json")

    ours = [h for h in logging.getLogger().handlers if h.get_name() == HANDLER_NAME]
    assert len(ours) == 1
    assert logging.getLogger().level == logging.DEBUG
    configure_logging("INFO", "text")
