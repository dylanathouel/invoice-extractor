"""Request ids, access logs, request spans and the usage report (ADR 0017-0019)."""

import json
import uuid
from decimal import Decimal

import pytest

from invoice_extractor.db import repository
from invoice_extractor.extraction.base import Usage
from invoice_extractor.observability.logs import configure_logging

# --- Request id and access log -----------------------------------------------


@pytest.fixture
def json_logs(capsys):
    configure_logging("INFO", "json")

    def lines() -> list[dict]:
        return [json.loads(line) for line in capsys.readouterr().err.splitlines()]

    yield lines
    configure_logging("INFO", "text")


def access_lines(lines: list[dict]) -> list[dict]:
    return [line for line in lines if line["logger"] == "invoice_extractor.api.access"]


def test_each_response_has_a_request_id(client):
    first = client.get("/health").headers["X-Request-ID"]
    second = client.get("/health").headers["X-Request-ID"]

    assert len(first) == 32
    assert first != second


def test_the_client_request_id_is_kept(client):
    response = client.get("/health", headers={"X-Request-ID": "order-42.retry_1"})

    assert response.headers["X-Request-ID"] == "order-42.retry_1"


@pytest.mark.parametrize("bad", ["x" * 65, "two words", 'quote"', ""])
def test_an_odd_request_id_is_replaced(client, bad):
    response = client.get("/health", headers={"X-Request-ID": bad})

    assert response.headers["X-Request-ID"] != bad


def test_one_access_line_per_request_with_the_tenant(client, acme, json_logs):
    response = client.get("/documents", headers=acme)

    [line] = access_lines(json_logs())
    assert line["message"] == "GET /documents 200"
    assert line["http_status"] == 200
    assert line["duration_ms"] >= 0
    assert line["request_id"] == response.headers["X-Request-ID"]
    # Bound by the authentication dependency, in another thread.
    assert uuid.UUID(line["tenant_id"])


def test_health_checks_are_not_logged_at_info(client, json_logs):
    client.get("/health")

    assert access_lines(json_logs()) == []


def test_a_failed_request_is_logged_too(client, json_logs):
    client.get("/documents")  # no API key

    [line] = access_lines(json_logs())
    assert line["http_status"] == 401
    assert "tenant_id" not in line


# --- Request spans -------------------------------------------------------------


def test_a_request_continues_the_caller_trace(client, acme, spans, json_logs):
    """A caller that traces too (another service, a load balancer) sends a
    W3C traceparent header: our spans join its trace."""
    trace_id = uuid.uuid4().hex
    traceparent = f"00-{trace_id}-{'1' * 16}-01"

    client.get("/documents", headers={**acme, "traceparent": traceparent})

    server_spans = [s for s in spans.get_finished_spans() if s.parent is not None]
    assert server_spans
    assert {format(s.context.trace_id, "032x") for s in server_spans} == {trace_id}
    [line] = access_lines(json_logs())
    assert line["trace_id"] == trace_id  # from the log line to the trace


# --- Usage report --------------------------------------------------------------


def record_call(session_factory, headers, *, model="claude-opus-5-5", usage=None):
    """One ledger row for the tenant behind `headers`, created now."""
    with session_factory.begin() as session:
        tenant = repository.get_tenant_by_api_key(session, headers["X-API-Key"])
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
        repository.add_llm_call(
            session,
            tenant_id=tenant.id,
            document_id=document.id,
            purpose="extraction",
            model=model,
            usage=usage or Usage(input_tokens=1_000_000, output_tokens=100_000),
            succeeded=True,
        )


def test_usage_of_the_current_month(client, session_factory, acme):
    record_call(session_factory, acme)
    record_call(session_factory, acme)
    record_call(session_factory, acme, model="mystery")

    report = client.get("/usage", headers=acme).json()

    assert report["total_cost_usd"] == "12.000000"  # exact decimal, as a string
    assert report["calls"] == 3
    assert report["unpriced_calls"] == 1  # the total is a lower bound
    [opus, mystery] = report["lines"]  # sorted by purpose, then model
    assert (opus["model"], opus["calls"], opus["documents"]) == (
        "claude-opus-5-5",
        2,
        2,
    )
    assert Decimal(opus["cost_usd"]) == 12
    assert opus["input_tokens"] == 2_000_000
    assert mystery["unpriced_calls"] == 1


def test_usage_is_per_tenant(client, session_factory, acme, beta):
    record_call(session_factory, acme)

    report = client.get("/usage", headers=beta).json()

    assert report["calls"] == 0
    assert report["lines"] == []
    assert report["total_cost_usd"] == "0"


def test_usage_of_another_month(client, session_factory, acme):
    record_call(session_factory, acme)

    report = client.get("/usage", headers=acme, params={"month": "2020-01"}).json()

    assert (report["month"], report["calls"]) == ("2020-01", 0)


@pytest.mark.parametrize("month", ["2026-13", "december", "2026-1"])
def test_usage_refuses_a_bad_month(client, acme, month):
    response = client.get("/usage", headers=acme, params={"month": month})

    assert response.status_code == 422


def test_usage_needs_an_api_key(client):
    assert client.get("/usage").status_code == 401
