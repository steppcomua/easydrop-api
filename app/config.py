from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: SecretStr
    admin_username: str = "admin"
    admin_password: SecretStr = Field(min_length=16)
    session_secret: SecretStr = Field(min_length=32)
    config_encryption_key: SecretStr | None = None
    diagnostic_database_url: SecretStr | None = None
    demo_store_key: SecretStr | None = None
    secure_cookies: bool = False
    app_host: str = "127.0.0.1"
    app_port: int = 8765
    checkout_allow_live: bool = False
    checkout_headless: bool = True
    checkout_browser_channel: str | None = None
    checkout_review_seconds: int = Field(default=0, ge=0, le=30)
    webhook_test_url: str | None = None


@lru_cache
def settings() -> Settings:
    return Settings()
