"""Tests for application settings."""

from invoice_extractor.config import Settings


def test_settings_read_environment_variables(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("EXTRACTION_MODEL", "some-model")

    settings = Settings(_env_file=None)  # ignore the real .env in tests

    assert settings.anthropic_api_key.get_secret_value() == "test-key"
    assert settings.extraction_model == "some-model"


def test_api_key_is_hidden_when_printed(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    settings = Settings(_env_file=None)

    assert "test-key" not in repr(settings)
