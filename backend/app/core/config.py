import math
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_DIR.parent

_ALLOWED_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
_ALLOWED_JWT_ALGORITHMS = {"HS256"}


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Twiggy Genie API"
    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8001, ge=1, le=65535)

    database_url: SecretStr
    db_health_timeout_seconds: float = Field(default=2.0, gt=0.0)

    jwt_secret: SecretStr | None = None
    jwt_issuer: str = "twiggy-genie"
    jwt_audience: str = "twiggy-genie-api"
    jwt_algorithm: str = "HS256"
    jwt_ttl_seconds: int = Field(default=3600, ge=60)
    auth_rate_limit_register_per_min: int = Field(default=5, ge=1)
    auth_rate_limit_login_per_min: int = Field(default=10, ge=1)

    confirmation_ttl_seconds: int = 300
    sql_echo: bool = False
    eval_enabled: bool = False

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in _ALLOWED_LOG_LEVELS:
            raise ValueError(
                f"Unsupported log_level '{value}'. Allowed: {sorted(_ALLOWED_LOG_LEVELS)}."
            )
        return normalized

    @field_validator("jwt_algorithm")
    @classmethod
    def _validate_jwt_algorithm(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in _ALLOWED_JWT_ALGORITHMS:
            raise ValueError(
                f"Unsupported jwt_algorithm '{value}'. Allowed: {sorted(_ALLOWED_JWT_ALGORITHMS)}."
            )
        return normalized

    @field_validator("api_host")
    @classmethod
    def _validate_api_host(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or any(ch.isspace() for ch in stripped):
            raise ValueError("api_host must be a non-empty hostname or IP.")
        return stripped

    @field_validator("db_health_timeout_seconds")
    @classmethod
    def _validate_finite_timeout(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0:
            raise ValueError("db_health_timeout_seconds must be a positive finite number.")
        return value

    @field_validator("cors_origins")
    @classmethod
    def _validate_cors_origins(cls, origins: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in origins:
            origin = raw.strip()
            if not origin:
                continue
            if origin == "*":
                raise ValueError("Wildcard CORS origin '*' is not permitted.")
            parsed = urlparse(origin)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError(f"Invalid CORS origin: '{origin}'.")
            cleaned.append(origin)
        if not cleaned:
            raise ValueError("At least one valid CORS origin must be configured.")
        return cleaned

    def require_jwt_secret(self) -> str:
        """Return a validated strong JWT signing secret or fail safely."""
        if self.jwt_secret is None:
            raise RuntimeError("JWT_SECRET is not configured.")
        secret = self.jwt_secret.get_secret_value()
        if not secret or len(secret) < 32:
            raise RuntimeError("JWT_SECRET must be at least 32 characters.")
        lowered = secret.lower()
        if any(
            marker in lowered
            for marker in (
                "replace-with",
                "placeholder",
                "example",
                "changeme",
                "your-secret",
            )
        ):
            raise RuntimeError("JWT_SECRET must not use an example or placeholder value.")
        try:
            db_pw = make_url(self.database_url.get_secret_value()).password
        except Exception as exc:
            raise RuntimeError("DATABASE_URL is malformed.") from exc
        if db_pw and secret == db_pw:
            raise RuntimeError("JWT_SECRET must not reuse database credentials.")
        return secret


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
