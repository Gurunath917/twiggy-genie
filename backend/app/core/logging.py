import base64
import json
import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from sqlalchemy.engine import make_url

from app.core.config import get_settings

_HANDLER_ATTR = "_twiggy_genie_handler"
_FILTER_ATTR = "_twiggy_genie_redaction_filter"
_ACCESS_FILTER_ATTR = "_twiggy_genie_access_filter"

_URL_CREDS_RE = re.compile(r"(postgresql(?:\+\w+)?://)([^@\s'\"]+)(@)")
_AUTH_HEADER_RE = re.compile(
    r"((?:Bearer|Basic)\s+)[A-Za-z0-9\-._~+/=]+", re.IGNORECASE
)
_COMPACT_JWT_CANDIDATE_RE = re.compile(
    r"\b([A-Za-z0-9_-]{4,})\.([A-Za-z0-9_-]{4,})\.([A-Za-z0-9_-]{4,})\b"
)
_ARGON2_RE = re.compile(r"\$argon2(?:id|i|d)\$[^\s\"']+")
_JSON_SECRET_RE = re.compile(
    r'(["\']?(?:password|passwd|api_key|apikey|jwt_secret|secret|token|authorization|database_url)["\']?\s*:\s*["\'])([^"\']*)(["\'])',
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"((?:password|passwd|api_key|apikey|jwt_secret|secret|token|authorization)\s*[=:]\s*)([^\s,;'\"}]+)",
    re.IGNORECASE,
)
_GROQ_API_KEY_RE = re.compile(r"\bgsk_[A-Za-z0-9_-]{20,}\b")
_ACCESS_QUERY_RE = re.compile(r"(\S+\?)([^\s\"']+)")


def _redact_compact_jwt_match(match: re.Match[str]) -> str:
    header_b64 = match.group(1)
    if header_b64.startswith("eyJ"):
        return "[REDACTED_JWT]"
    padded = header_b64 + ("=" * (-len(header_b64) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        if decoded.lstrip().startswith("{"):
            parsed = json.loads(decoded)
            if isinstance(parsed, dict) and any(
                k in parsed for k in ("alg", "typ", "enc", "kid")
            ):
                return "[REDACTED_JWT]"
    except Exception:
        pass
    return match.group(0)


def redact_sensitive_text(text: str) -> str:
    """Scrub known secrets, connection credentials, JSON secrets, hashes, and auth headers."""
    if not text:
        return text

    redacted = _URL_CREDS_RE.sub(r"\1[REDACTED]\3", text)
    redacted = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _COMPACT_JWT_CANDIDATE_RE.sub(_redact_compact_jwt_match, redacted)
    redacted = _ARGON2_RE.sub("[REDACTED_HASH]", redacted)
    redacted = _JSON_SECRET_RE.sub(r"\1[REDACTED]\3", redacted)
    redacted = _KV_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _GROQ_API_KEY_RE.sub("[REDACTED_LLM_API_KEY]", redacted)

    try:
        settings = get_settings()
        db_url = settings.database_url.get_secret_value()
        if db_url and db_url in redacted:
            redacted = redacted.replace(db_url, "[REDACTED_DATABASE_URL]")
        parsed = urlparse(db_url)
        if parsed.password and parsed.password in redacted:
            redacted = redacted.replace(parsed.password, "[REDACTED]")
        try:
            decoded_pw = make_url(db_url).password
            if decoded_pw and decoded_pw in redacted:
                redacted = redacted.replace(decoded_pw, "[REDACTED]")
        except Exception:
            pass
        if settings.jwt_secret is not None:
            jwt_val = settings.jwt_secret.get_secret_value()
            if jwt_val and jwt_val in redacted:
                redacted = redacted.replace(jwt_val, "[REDACTED_JWT_SECRET]")
        if settings.groq_api_key is not None:
            groq_val = settings.groq_api_key.get_secret_value()
            if groq_val and groq_val in redacted:
                redacted = redacted.replace(groq_val, "[REDACTED_LLM_API_KEY]")
    except Exception:
        pass

    return redacted


class SecretRedactionFilter(logging.Filter):
    """Logging filter that redacts sensitive credentials from log messages and exceptions."""

    def filter(self, record: logging.LogRecord) -> bool:
        rendered = record.getMessage()
        record.msg = redact_sensitive_text(rendered)
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = redact_sensitive_text(record.exc_text)
        return True


class AccessQuerySanitizingFilter(logging.Filter):
    """Logging filter that sanitizes URL query strings and redacts secrets/exceptions in access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client_addr, method, full_path, http_version, status_code = record.args
            sanitized_path = _ACCESS_QUERY_RE.sub(
                r"\1[REDACTED_QUERY]", str(full_path)
            )
            if isinstance(record.msg, str):
                record.msg = redact_sensitive_text(record.msg)
            record.args = (
                redact_sensitive_text(str(client_addr)),
                redact_sensitive_text(str(method)),
                redact_sensitive_text(sanitized_path),
                redact_sensitive_text(str(http_version)),
                status_code,
            )
        else:
            rendered = record.getMessage()
            sanitized = _ACCESS_QUERY_RE.sub(r"\1[REDACTED_QUERY]", rendered)
            record.msg = redact_sensitive_text(sanitized)
            record.args = ()

        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = redact_sensitive_text(record.exc_text)
        return True


class StructuredJsonFormatter(logging.Formatter):
    """Structured JSON log formatter."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive_text(record.getMessage()),
        }
        if record.exc_text:
            payload["exception"] = redact_sensitive_text(record.exc_text)
        elif record.exc_info:
            payload["exception"] = redact_sensitive_text(
                self.formatException(record.exc_info)
            )
        return json.dumps(payload, ensure_ascii=True)


def _attach_filter_once(
    target_logger: logging.Logger, filter_cls: type[logging.Filter], marker: str
) -> None:
    if not any(getattr(f, marker, False) for f in target_logger.filters):
        flt = filter_cls()
        setattr(flt, marker, True)
        target_logger.addFilter(flt)


def _attach_filter_to_handler(
    handler: logging.Handler, filter_cls: type[logging.Filter], marker: str
) -> None:
    if not any(getattr(f, marker, False) for f in handler.filters):
        flt = filter_cls()
        setattr(flt, marker, True)
        handler.addFilter(flt)


def _attach_filter_to_logger_and_handlers(
    target_logger: logging.Logger, filter_cls: type[logging.Filter], marker: str
) -> None:
    _attach_filter_once(target_logger, filter_cls, marker)
    for handler in target_logger.handlers:
        _attach_filter_to_handler(handler, filter_cls, marker)


def register_logging_handler(
    handler: logging.Handler, logger_name: str = "twiggy_genie"
) -> logging.Handler:
    """Register a handler on an application-managed logger with equivalent redaction protection.

    Protection boundary: handlers registered via this function or attached to
    application-managed loggers before configure_logging() receive secret
    redaction (including for records propagated from descendant loggers).
    Handlers installed directly on loggers outside application control (such as
    unrelated third-party or root handlers) are intentionally left unmodified.
    """
    if logger_name == "uvicorn.access" or logger_name.startswith("uvicorn.access."):
        _attach_filter_to_handler(handler, AccessQuerySanitizingFilter, _ACCESS_FILTER_ATTR)
    else:
        _attach_filter_to_handler(handler, SecretRedactionFilter, _FILTER_ATTR)
    setattr(handler, _HANDLER_ATTR, True)
    target_logger = logging.getLogger(logger_name)
    if handler not in target_logger.handlers:
        target_logger.addHandler(handler)
    return handler


def configure_logging(level: str = "INFO") -> logging.Logger:
    """Configure idempotent structured logging and redaction across app, uvicorn, and SQLAlchemy.

    Protection boundary: redaction filters are attached to application-managed
    loggers and their handlers (twiggy_genie, uvicorn.error, uvicorn.access,
    sqlalchemy.engine, sqlalchemy.pool, and their managed handlers), ensuring
    records propagated from descendant loggers are redacted before output.
    Unrelated third-party handlers installed outside application control (such as
    arbitrary root logger handlers) are intentionally not modified.
    """
    logger = logging.getLogger("twiggy_genie")
    logger.disabled = False
    logging.getLogger("twiggy_genie.errors").disabled = False
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    logger.propagate = False

    has_managed_handler = any(
        getattr(h, _HANDLER_ATTR, False) for h in logger.handlers
    )
    if not has_managed_handler:
        handler = logging.StreamHandler()
        handler.setFormatter(StructuredJsonFormatter())
        setattr(handler, _HANDLER_ATTR, True)
        logger.addHandler(handler)

    for handler in logger.handlers:
        if getattr(handler, _HANDLER_ATTR, False):
            handler.setLevel(numeric_level)

    _attach_filter_to_logger_and_handlers(logger, SecretRedactionFilter, _FILTER_ATTR)
    _attach_filter_to_logger_and_handlers(
        logging.getLogger("uvicorn.error"), SecretRedactionFilter, _FILTER_ATTR
    )
    _attach_filter_to_logger_and_handlers(
        logging.getLogger("uvicorn.access"), AccessQuerySanitizingFilter, _ACCESS_FILTER_ATTR
    )
    for sqla_name in (
        "sqlalchemy.engine",
        "sqlalchemy.engine.Engine",
        "sqlalchemy.pool",
        "sqlalchemy.pool.impl.AsyncAdaptedQueuePool",
    ):
        _attach_filter_to_logger_and_handlers(
            logging.getLogger(sqla_name), SecretRedactionFilter, _FILTER_ATTR
        )

    return logger
