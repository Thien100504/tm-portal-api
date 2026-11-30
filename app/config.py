"""
Task Manager application configuration.

Uses pydantic-settings to read environment variables from the .env file.
Applies the singleton pattern with lru_cache to avoid re-initializing multiple times.
"""

from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# the example value: refused when ENVIRONMENT=production
DEFAULT_SECRET_KEY = "super-secret-change-me-in-production"
DEFAULT_ADMIN_PASSWORD = "Admin@123456"


class Settings(BaseSettings):
    """Main application settings, read from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
    )

    # Release tag (e.g. v1.1.0) or sha-<commit>, baked into the image by CI
    APP_VERSION: str = "dev"
    # "production" turns on the start-up checks below (set by the prod compose)
    ENVIRONMENT: str = "development"
    # When Redis is down, refuse sign-in and token refresh (503) instead of
    # skipping the lockout / rotation checks. None = on in production only.
    AUTH_REDIS_FAIL_CLOSED: bool | None = None

    # --- Database ---
    DATABASE_URL: str = (
        "postgresql+asyncpg://taskmanager:secret@localhost:5432/taskmanager_db"
    )
    DB_POOL_SIZE: int = 3
    DB_MAX_OVERFLOW: int = 2

    # --- Redis ---
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- RabbitMQ ---
    RABBITMQ_URL: str = "amqp://guest:guest@localhost:5672//"

    # --- JWT / Authentication ---
    SECRET_KEY: str = DEFAULT_SECRET_KEY
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    # OAuth client ID from Google Cloud Console ("Web application"). Empty turns
    # "Sign in with Google" off. It is public: the browser sends it to Google.
    GOOGLE_CLIENT_ID: str = ""
    # The site's public address (e.g. https://tm.tiedevops.com), used to build the
    # links sent by email. Empty turns "forgot password" off.
    PUBLIC_APP_URL: str = ""
    PASSWORD_RESET_MINUTES: int = 30

    # --- AI Integration (NVIDIA / OpenAI) ---
    OPENAI_API_KEY: str = ""
    OPENAI_BASE_URL: str | None = None
    OPENAI_MODEL_NAME: str = "gpt-4o-mini"
    NVIDIA_API_KEY: str = ""
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    # Empty = the provider default from app/modules/ai/llm.py
    AI_CHAT_MODEL: str = ""
    AI_TASK_MODEL: str = ""
    # Room for the reply; Vietnamese and reasoning models need far more than 512
    AI_MAX_TOKENS: int = 4096
    # chat abuse limits: message length, messages per user per minute
    AI_CHAT_MAX_CHARS: int = 4000
    AI_CHAT_PER_MINUTE: int = 10

    # --- CORS (GAP-01 fix) ---
    CORS_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:3000",
    ]

    # --- Default admin (GAP-05) ---
    ADMIN_EMAIL: str = "admin@taskmanager.local"
    # Example value for a local dev database only: the first admin account is
    # created with it. Production refuses to start with it (see
    # _production_secrets) and the prod compose requires ADMIN_PASSWORD to be set.
    ADMIN_PASSWORD: str = DEFAULT_ADMIN_PASSWORD

    # --- Logging ---
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool = True

    # --- Notification Service (microservice) ---
    NOTIFICATION_SERVICE_URL: str = "http://localhost:8002"
    # Shared secret sent to worker.notify in X-Internal-Token (must match its value)
    INTERNAL_API_TOKEN: str = ""

    # --- Telegram Bot ---
    TELEGRAM_BOT_TOKEN: str = ""

    @property
    def AUTH_FAIL_CLOSED(self) -> bool:
        if self.AUTH_REDIS_FAIL_CLOSED is not None:
            return self.AUTH_REDIS_FAIL_CLOSED
        return self.ENVIRONMENT == "production"

    @model_validator(mode="after")
    def _production_secrets(self):
        """Refuse to start in production with the example secrets: a known
        SECRET_KEY lets anyone sign tokens; an empty INTERNAL_API_TOKEN would let
        anyone on the network call worker.notify's internal API."""
        if self.ENVIRONMENT != "production":
            return self
        problems = []
        if self.SECRET_KEY == DEFAULT_SECRET_KEY or len(self.SECRET_KEY) < 32:
            problems.append("SECRET_KEY must be a random value of 32+ characters")
        if len(self.INTERNAL_API_TOKEN) < 24:
            problems.append("INTERNAL_API_TOKEN must be set (24+ characters)")
        if self.ADMIN_PASSWORD == DEFAULT_ADMIN_PASSWORD:
            problems.append("ADMIN_PASSWORD must not be the example value")
        if problems:
            raise ValueError("ENVIRONMENT=production: " + "; ".join(problems))
        return self

    @property
    def SYNC_DATABASE_URL(self) -> str:
        """Return the synchronous database URL (used by scripts)."""
        return self.DATABASE_URL.replace("+asyncpg", "+psycopg2")


@lru_cache
def get_settings() -> Settings:
    """
    Singleton factory for Settings.

    Uses lru_cache to make sure settings are created only once
    for the whole application lifetime.
    """
    return Settings()
