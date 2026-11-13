"""Application settings, read from environment variables and the `.env` file.

Real values live in `.env` (gitignored). `.env.example` lists the names only.
"""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # SecretStr hides the value in logs and error messages: printing the
    # settings shows '**********' instead of the key.
    anthropic_api_key: SecretStr
    extraction_model: str = "claude-opus-5-5"
