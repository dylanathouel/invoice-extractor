import pytest
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from invoice_extractor.db.session import create_session_factory


def test_session_factory_connects(db_engine):
    url = db_engine.url.render_as_string(hide_password=False)  # the test database
    session_factory = create_session_factory(url)

    with session_factory() as session:
        assert session.scalar(text("SELECT 1")) == 1


def test_each_query_is_a_span_without_its_parameters(db_engine, spans):
    url = db_engine.url.render_as_string(hide_password=False)
    session_factory = create_session_factory(url)

    with session_factory() as session:
        session.execute(text("SELECT :secret"), {"secret": "api-key-hash"})
        with pytest.raises(ProgrammingError):
            session.execute(text("SELEC 1"))  # a typo: the span shows the error

    ok, failed = [s for s in spans.get_finished_spans() if s.name.startswith("SELEC")]
    assert ok.name == "SELECT"
    assert ok.kind == SpanKind.CLIENT
    assert ok.attributes["db.query.text"] == "SELECT %(secret)s"
    assert ok.attributes["db.namespace"] == "invoice_test"
    assert "api-key-hash" not in str(ok.attributes)
    assert failed.status.status_code == StatusCode.ERROR
