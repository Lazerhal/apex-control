from pydantic import Field, field_validator
from pydantic_settings import BaseSettings
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import os

MIN_SECRET_LENGTH = 32

class Settings(BaseSettings):
    database_url: str
    apex_session_secret: str
    telegram_bot_token: str = ""
    telegram_owner_chat_id: str = ""
    hermes_telegram_bot_token: str = ""
    cloudflare_tunnel_token: str = ""
    anthropic_api_key: str = ""
    google_api_key: str = ""
    deepseek_api_key: str = ""
    openai_api_key: str = ""
    github_token: str = ""
    github_username: str = "Lazerhal"
    apex_dashboard_username: str = "hunter"
    apex_dashboard_password_hash: str = ""
    jwt_secret_key: str = Field("", validate_default=True)
    # Shared by the API and the Telegram bot (X-Bot-Auth). Empty turns bot auth off.
    apex_internal_key: str = ""
    # Scout (research). All optional: without an NVIDIA key and model, Scout uses only the local model
    nvidia_api_key: str = ""
    nvidia_model: str = ""
    scout_searxng_url: str = "http://127.0.0.1:8890"
    scout_ollama_url: str = "http://127.0.0.1:11434"
    scout_local_model: str = "qwen3:14b"
    # The time zone Austin shows times in (/today, /inbox): an IANA name
    apex_timezone: str = "America/Chicago"
    jwt_algorithm: str = "HS256"
    jwt_expire_hours: int = 24
    environment: str = "development"
    debug: bool = True

    @field_validator("jwt_secret_key")
    @classmethod
    def jwt_secret_key_is_long_enough(cls, value: str) -> str:
        if len(value.strip()) < MIN_SECRET_LENGTH:
            raise ValueError(f"JWT_SECRET_KEY must be set to at least {MIN_SECRET_LENGTH} characters")
        return value

    @field_validator("apex_internal_key")
    @classmethod
    def internal_key_is_long_enough(cls, value: str) -> str:
        if not value.isascii():  # it is sent as an HTTP header
            raise ValueError("APEX_INTERNAL_KEY must contain only ASCII characters")
        if value and len(value.strip()) < MIN_SECRET_LENGTH:
            raise ValueError(f"APEX_INTERNAL_KEY must be at least {MIN_SECRET_LENGTH} characters")
        return value

    @field_validator("apex_timezone")
    @classmethod
    def timezone_is_known(cls, value: str) -> str:
        value = value.strip() or "America/Chicago"  # an empty APEX_TIMEZONE means the default
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("APEX_TIMEZONE must be an IANA time zone name, e.g. America/Chicago") from None
        return value

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings,
                                   file_secret_settings):
        """An empty DATABASE_URL in the environment counts as not set, so the one in .env is used.
        Only that one: for others, empty has a meaning (an empty APEX_INTERNAL_KEY turns bot auth
        off), which env_ignore_empty would lose."""
        def environment():
            values = env_settings()
            if values.get("database_url") == "":
                del values["database_url"]
            return values
        return init_settings, environment, dotenv_settings, file_secret_settings

    class Config:
        env_file = ".env"
        case_sensitive = False
        hide_input_in_errors = True  # startup errors must not print secrets

@lru_cache()
def get_settings() -> Settings:
    return Settings()

def migration_database_url() -> str:
    """The database URL for alembic: DATABASE_URL from the environment if set, else the app settings
    (which also read .env). Alembic runs synchronously, so an asyncpg URL is turned into the plain form."""
    url = os.environ.get("DATABASE_URL") or get_settings().database_url
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)
