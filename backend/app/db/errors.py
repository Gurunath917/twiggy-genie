import asyncio

import asyncpg
from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError as SQLTimeoutError

_CONNECTIVITY_TYPES = (
    ConnectionError,
    TimeoutError,
    SQLTimeoutError,
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
)


def is_db_connectivity_error(exc: BaseException) -> bool:
    """Return True only for genuine database connectivity, pool, or timeout failures."""
    if isinstance(exc, asyncio.CancelledError):
        return False
    if isinstance(exc, _CONNECTIVITY_TYPES):
        return True
    if isinstance(exc, (OperationalError, InterfaceError)):
        orig = getattr(exc, "orig", None)
        cause = getattr(exc, "__cause__", None)
        orig_cause = getattr(orig, "__cause__", None) if orig is not None else None
        for inner in (orig, cause, orig_cause):
            if inner is not None and not isinstance(inner, asyncio.CancelledError) and isinstance(inner, _CONNECTIVITY_TYPES):
                return True
    return False
