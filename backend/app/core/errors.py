import logging
import math
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import get_settings
from app.core.logging import redact_sensitive_text

logger = logging.getLogger("twiggy_genie.errors")

_STATUS_TO_CODE: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "VALIDATION",
    429: "RATE_LIMITED",
    503: "SERVICE_UNAVAILABLE",
}


def sanitize_error_details(value: Any) -> Any:
    """Ensure error details contain only safe, JSON-native, redacted values."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else "[NON_FINITE_FLOAT]"
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, (list, tuple)):
        return [sanitize_error_details(item) for item in value]
    if isinstance(value, dict):
        return {
            str(k): sanitize_error_details(v)
            for k, v in value.items()
        }
    return "[NON_SERIALIZABLE]"


def error_payload(
    code: str, message: str, details: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the standardized API error envelope with safe JSON-serializable details."""
    safe_details = (
        sanitize_error_details(details) if isinstance(details, dict) else {}
    )
    return {
        "error": {
            "code": str(code),
            "message": redact_sensitive_text(str(message)),
            "details": safe_details,
        }
    }


class AppError(Exception):
    """Structured application error mapped directly to the API error envelope."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = sanitize_error_details(details) if isinstance(details, dict) else {}
        self.headers = headers


def register_exception_handlers(app: FastAPI) -> None:
    """Register centralized exception handlers producing the standard error envelope."""

    @app.exception_handler(AppError)
    async def _handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(exc.code, exc.message, exc.details),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        sanitized_errors = [
            {
                "loc": [str(part) for part in err.get("loc", ())],
                "msg": redact_sensitive_text(str(err.get("msg", "Invalid value."))),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content=error_payload(
                "VALIDATION",
                "Request validation failed.",
                {"errors": sanitized_errors},
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code = _STATUS_TO_CODE.get(exc.status_code, "HTTP_ERROR")
        message = (
            redact_sensitive_text(str(exc.detail))
            if isinstance(exc.detail, str)
            else "Request failed."
        )
        if exc.status_code == 404:
            message = "Resource not found."
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(code, message, {}),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception(
            "Unhandled error on %s %s: %s",
            request.method,
            request.url.path,
            type(exc).__name__,
        )
        headers: dict[str, str] = {}
        origin = request.headers.get("origin")
        if origin and origin in get_settings().cors_origins:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Access-Control-Allow-Credentials"] = "true"
            headers["Vary"] = "Origin"
        return JSONResponse(
            status_code=500,
            content=error_payload(
                "INTERNAL_ERROR",
                "An unexpected internal error occurred.",
                {},
            ),
            headers=headers or None,
        )
