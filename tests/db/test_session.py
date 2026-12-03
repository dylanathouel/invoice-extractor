from sqlalchemy import text

from invoice_extractor.db.session import create_session_factory


def test_session_factory_connects(db_engine):
    url = db_engine.url.render_as_string(hide_password=False)  # the test database
    session_factory = create_session_factory(url)

    with session_factory() as session:
        assert session.scalar(text("SELECT 1")) == 1
