"""Tracing setup (ADR 0018). The spans of each component are tested next to it."""

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import StatusCode

from invoice_extractor.observability import tracing


def test_tracing_is_off_without_an_endpoint(monkeypatch):
    installed = []
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", installed.append)

    assert tracing.setup_tracing("svc", None) is False
    assert tracing.setup_tracing("svc", "") is False
    assert installed == []


def test_an_endpoint_installs_a_provider(monkeypatch):
    installed = []
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", installed.append)

    assert tracing.setup_tracing("invoice-extractor-worker", "http://jaeger:4318")

    [provider] = installed
    assert provider.resource.attributes["service.name"] == "invoice-extractor-worker"
    provider.shutdown()


def test_spans_go_to_the_otlp_traces_path():
    provider = tracing.create_tracer_provider("svc", "http://localhost:4318/")

    [processor] = provider._active_span_processor._span_processors
    assert processor.span_exporter._endpoint == "http://localhost:4318/v1/traces"
    provider.shutdown()


def test_record_error_marks_the_span_failed():
    provider = TracerProvider()
    with provider.get_tracer("test").start_as_current_span("job") as span:
        tracing.record_error(span, ValueError("bad"))

    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description == "ValueError: bad"
    assert span.events[0].name == "exception"
