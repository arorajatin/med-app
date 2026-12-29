from functools import lru_cache
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Medical Records Backend"
    environment: str = "local"
    database_url: str = "sqlite:///./med_app.db"
    local_storage_root: str = ".local_storage"
    dev_auth_enabled: bool = True
    supabase_url: str | None = None
    supabase_jwt_audience: str = "authenticated"
    supabase_jwks_url: str | None = None
    extraction_provider: str = "mock"
    extraction_run_inline: bool = True
    max_upload_bytes: int = 15_000_000
    telegram_ingestion_enabled: bool = False
    telegram_bot_token: str | None = None
    telegram_webhook_secret: str | None = None
    telegram_bot_username: str | None = None
    abha_integration_enabled: bool = False
    abdm_env: Literal["sandbox", "production"] = "sandbox"
    abdm_gateway_base_url: str | None = None
    abdm_client_id: str | None = None
    abdm_client_secret: str | None = None
    abdm_hiu_id: str | None = None
    abdm_callback_secret: str | None = None
    abdm_data_push_url: str | None = None
    abdm_key_encryption_key: str | None = None
    abha_use_fake_adapter: bool = False

    @field_validator(
        "telegram_bot_token",
        "telegram_webhook_secret",
        "abdm_gateway_base_url",
        "abdm_client_id",
        "abdm_client_secret",
        "abdm_hiu_id",
        "abdm_callback_secret",
        "abdm_data_push_url",
        "abdm_key_encryption_key",
        mode="before",
    )
    @classmethod
    def _strip_optional_secret(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("telegram_bot_username", mode="before")
    @classmethod
    def _normalize_bot_username(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip().lstrip("@").strip()
            return cleaned or None
        return value

    @model_validator(mode="after")
    def _validate_abha_production_safety(self) -> "Settings":
        if self.abha_use_fake_adapter and (
            self.environment.strip().lower() == "production" or self.abdm_env == "production"
        ):
            raise ValueError("ABHA_USE_FAKE_ADAPTER cannot be enabled in production.")
        return self

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


# decorator to indicate a cached function
@lru_cache
def get_settings() -> Settings:
    return Settings()
