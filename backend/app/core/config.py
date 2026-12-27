import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_DIR.parent

_ALLOWED_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
_ALLOWED_JWT_ALGORITHMS = {"HS256"}
_LLM_PLACEHOLDER_MARKERS = (
    "replace-with",
    "placeholder",
    "example",
    "changeme",
    "your-groq-api-key",
    "your-api-key",
)


def normalize_llm_api_key(value: object) -> str | None:
    """Normalize an LLM API key, treating blank and placeholder values as missing."""
    if value is None:
        return None
    if isinstance(value, SecretStr):
        return normalize_llm_api_key(value.get_secret_value())
    if not isinstance(value, str):
        raise ValueError("GROQ_API_KEY must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("GROQ_API_KEY must not contain control characters.")
    stripped = value.strip()
    if not stripped:
        return None
    lowered = stripped.lower()
    if any(marker in lowered for marker in _LLM_PLACEHOLDER_MARKERS):
        return None
    return stripped


def validate_llm_base_url(value: object, *, allow_loopback_http: bool = False) -> str:
    """Validate the configured LLM provider base URL."""
    if not isinstance(value, str):
        raise ValueError("LLM_BASE_URL must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("LLM_BASE_URL must not contain control characters.")
    candidate = value.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        raise ValueError("LLM_BASE_URL must be a non-empty URL without whitespace.")
    parsed = urlparse(candidate)
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("LLM_BASE_URL must include a host.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("LLM_BASE_URL must have a valid TCP port (1-65535).") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("LLM_BASE_URL must have a valid TCP port (1-65535).")
    if parsed.username or parsed.password:
        raise ValueError("LLM_BASE_URL must not embed credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("LLM_BASE_URL must not include a query string or fragment.")
    if parsed.scheme == "https":
        pass
    elif (
        parsed.scheme == "http"
        and allow_loopback_http
        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        # Loopback HTTP is permitted strictly for explicitly controlled tests.
        pass
    else:
        raise ValueError(
            "LLM_BASE_URL must use https (loopback http is allowed only in test environment)."
        )
    return candidate.rstrip("/")


def validate_llm_model(value: object) -> str:
    """Validate the configured LLM model identifier."""
    if not isinstance(value, str):
        raise ValueError("LLM_MODEL must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("LLM_MODEL must not contain control characters.")
    stripped = value.strip()
    if not stripped or len(stripped) > 128:
        raise ValueError("LLM_MODEL must be a non-empty model identifier (max 128 chars).")
    if any(ch.isspace() for ch in stripped):
        raise ValueError("LLM_MODEL must not contain whitespace or control characters.")
    return stripped


def validate_llm_timeout_seconds(value: object) -> float:
    """Strictly validate LLM timeout seconds before numeric coercion."""
    if isinstance(value, bool):
        raise ValueError("LLM_TIMEOUT_SECONDS must be a positive finite number, not a boolean.")
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("LLM_TIMEOUT_SECONDS must be a positive finite number.")
        try:
            num = float(stripped)
        except ValueError as exc:
            raise ValueError("LLM_TIMEOUT_SECONDS must be a positive finite number.") from exc
    elif isinstance(value, (int, float)):
        try:
            num = float(value)
        except OverflowError as exc:
            raise ValueError("LLM_TIMEOUT_SECONDS must be a positive finite number.") from exc
    else:
        raise ValueError("LLM_TIMEOUT_SECONDS must be a positive finite number.")
    if not math.isfinite(num) or num <= 0 or num > 300.0:
        raise ValueError("LLM_TIMEOUT_SECONDS must be a finite number between 0 and 300.")
    return num


def validate_llm_max_completion_tokens(value: object) -> int:
    """Strictly validate max completion tokens before numeric coercion."""
    if isinstance(value, bool):
        raise ValueError("LLM_MAX_COMPLETION_TOKENS must be an integer, not a boolean.")
    if isinstance(value, int):
        num = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped or not (
            stripped.isdigit()
            or (stripped[0] in "+-" and len(stripped) > 1 and stripped[1:].isdigit())
        ):
            raise ValueError("LLM_MAX_COMPLETION_TOKENS must be an integer.")
        num = int(stripped)
    else:
        raise ValueError("LLM_MAX_COMPLETION_TOKENS must be an integer.")
    if num < 1 or num > 32768:
        raise ValueError("LLM_MAX_COMPLETION_TOKENS must be between 1 and 32768.")
    return num


_DEFAULT_MCP_ALLOWED_HOSTS: tuple[str, ...] = (
    "localhost",
    "localhost:*",
    "127.0.0.1",
    "127.0.0.1:*",
    "[::1]",
    "[::1]:*",
)


def _parse_str_list(value: object) -> object:
    """Accept JSON array strings or comma-separated strings from env vars."""
    if value is None or isinstance(value, list):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            return json.loads(stripped)
        return [part.strip() for part in stripped.split(",") if part.strip()]
    return value


def _validate_origins(origins: list[str], *, field_name: str) -> list[str]:
    cleaned: list[str] = []
    for raw in origins:
        origin = raw.strip()
        if not origin:
            continue
        if origin == "*":
            raise ValueError(f"Wildcard {field_name} origin '*' is not permitted.")
        parsed = urlparse(origin)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Invalid {field_name} origin: '{origin}'.")
        cleaned.append(origin)
    if not cleaned:
        raise ValueError(f"At least one valid {field_name} origin must be configured.")
    return cleaned


def _validate_mcp_allowed_hosts(hosts: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in hosts:
        host = raw.strip()
        if not host:
            continue
        if host == "*" or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in host):
            raise ValueError(f"Invalid MCP_ALLOWED_HOSTS entry: '{host}'.")
        if "://" in host or "/" in host or "?" in host or "#" in host:
            raise ValueError(
                f"MCP_ALLOWED_HOSTS entry must be a host or host:port pattern, not a URL: '{host}'."
            )
        cleaned.append(host)
    if not cleaned:
        raise ValueError("At least one valid MCP_ALLOWED_HOSTS entry must be configured.")
    return cleaned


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
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )
    mcp_allowed_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(_DEFAULT_MCP_ALLOWED_HOSTS)
    )
    mcp_allowed_origins: Annotated[list[str] | None, NoDecode] = None
    frontend_dist_dir: str | None = None
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8001, ge=1, le=65535)
    port: int | None = Field(default=None, ge=1, le=65535)

    database_url: SecretStr
    db_ssl_mode: Literal["disable", "require", "verify-ca", "verify-full"] | None = None
    db_ssl_root_cert: str | None = None
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_health_timeout_seconds: float = Field(default=2.0, gt=0.0)

    jwt_secret: SecretStr | None = None
    jwt_issuer: str = "twiggy-genie"
    jwt_audience: str = "twiggy-genie-api"
    jwt_algorithm: str = "HS256"
    jwt_ttl_seconds: int = Field(default=3600, ge=60)
    auth_rate_limit_register_per_min: int = Field(default=5, ge=1)
    auth_rate_limit_login_per_min: int = Field(default=10, ge=1)
    auth_rate_limit_eval_token_per_min: int = Field(default=120, ge=1)

    groq_api_key: SecretStr | None = None
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = "openai/gpt-oss-120b"
    llm_timeout_seconds: float = Field(default=45.0, gt=0.0, le=300.0)
    llm_max_completion_tokens: int = Field(default=1024, ge=1, le=32768)

    confirmation_ttl_seconds: int = 300
    order_simulator_enabled: bool = True
    order_simulator_poll_seconds: float = Field(default=2.0, gt=0.0, le=300.0)
    order_simulator_batch_size: int = Field(default=50, ge=1, le=500)
    order_simulator_accepted_seconds: int = Field(default=10, ge=0)
    order_simulator_preparing_seconds: int = Field(default=25, ge=0)
    order_simulator_out_for_delivery_seconds: int = Field(default=50, ge=0)
    order_simulator_delivered_seconds: int = Field(default=90, ge=0)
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

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: object) -> object:
        return _parse_str_list(value)

    @field_validator("cors_origins")
    @classmethod
    def _validate_cors_origins(cls, origins: list[str]) -> list[str]:
        return _validate_origins(origins, field_name="CORS")

    @field_validator("mcp_allowed_hosts", mode="before")
    @classmethod
    def _parse_mcp_allowed_hosts(cls, value: object) -> object:
        return _parse_str_list(value)

    @field_validator("mcp_allowed_hosts")
    @classmethod
    def _validate_mcp_hosts(cls, hosts: list[str]) -> list[str]:
        return _validate_mcp_allowed_hosts(hosts)

    @field_validator("mcp_allowed_origins", mode="before")
    @classmethod
    def _parse_mcp_allowed_origins(cls, value: object) -> object:
        if value is None:
            return None
        parsed = _parse_str_list(value)
        if isinstance(parsed, list) and not parsed:
            return None
        return parsed

    @field_validator("mcp_allowed_origins")
    @classmethod
    def _validate_mcp_origins(cls, origins: list[str] | None) -> list[str] | None:
        if origins is None:
            return None
        return _validate_origins(origins, field_name="MCP_ALLOWED_ORIGINS")

    def effective_mcp_allowed_origins(self) -> list[str]:
        """Return configured MCP allowed origins, falling back to CORS origins."""
        return list(self.mcp_allowed_origins) if self.mcp_allowed_origins is not None else list(self.cors_origins)

    def effective_port(self) -> int:
        """Return dynamic hosting PORT if set, otherwise configured api_port."""
        return self.port if self.port is not None else self.api_port

    @field_validator("groq_api_key", mode="before")
    @classmethod
    def _normalize_groq_api_key(cls, value: object) -> object:
        return normalize_llm_api_key(value)

    @field_validator("llm_base_url", mode="before")
    @classmethod
    def _validate_llm_base_url(cls, value: object) -> str:
        # Format/port/host checks run first; app_env-gated loopback enforcement
        # runs in _enforce_llm_url_environment once app_env is available.
        return validate_llm_base_url(value, allow_loopback_http=True)

    @field_validator("llm_model", mode="before")
    @classmethod
    def _validate_llm_model(cls, value: object) -> str:
        return validate_llm_model(value)

    @field_validator("llm_timeout_seconds", mode="before")
    @classmethod
    def _validate_llm_timeout(cls, value: object) -> float:
        return validate_llm_timeout_seconds(value)

    @field_validator("llm_max_completion_tokens", mode="before")
    @classmethod
    def _validate_llm_max_tokens(cls, value: object) -> int:
        return validate_llm_max_completion_tokens(value)

    @model_validator(mode="after")
    def _enforce_llm_url_environment(self) -> "Settings":
        self.llm_base_url = validate_llm_base_url(
            self.llm_base_url, allow_loopback_http=(self.app_env == "test")
        )
        if not math.isfinite(self.order_simulator_poll_seconds):
            raise ValueError("order_simulator_poll_seconds must be a finite number.")
        offsets = (
            self.order_simulator_accepted_seconds,
            self.order_simulator_preparing_seconds,
            self.order_simulator_out_for_delivery_seconds,
            self.order_simulator_delivered_seconds,
        )
        if any(offsets[i] > offsets[i + 1] for i in range(len(offsets) - 1)):
            raise ValueError(
                "Order simulator stage offsets must be monotonically non-decreasing "
                "(accepted <= preparing <= out_for_delivery <= delivered)."
            )
        return self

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
