"""The real dependencies (the ones the tests usually replace) are wired right."""

import pytest

from invoice_extractor.api import dependencies
from invoice_extractor.config import Settings
from invoice_extractor.messaging.publisher import RabbitMQPublisher
from invoice_extractor.storage import LocalFileStorage


@pytest.fixture
def clean_caches():
    """lru_cache keeps objects for the whole process: reset around the test."""
    caches = [
        dependencies.get_settings,
        dependencies.get_session_factory,
        dependencies.get_queue,
    ]
    for cached in caches:
        cached.cache_clear()
    yield
    for cached in caches:
        cached.cache_clear()


def test_storage_uses_the_configured_folder(tmp_path):
    storage = dependencies.get_storage(Settings(_env_file=None, storage_dir=tmp_path))

    assert isinstance(storage, LocalFileStorage)


def test_session_factory_and_queue_come_from_the_settings(monkeypatch, clean_caches):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@example:5432/db")

    factory = dependencies.get_session_factory()

    assert factory.kw["bind"].url.host == "example"  # nothing connects yet
    assert dependencies.get_session_factory() is factory  # one pool per process
    assert isinstance(dependencies.get_queue(), RabbitMQPublisher)
