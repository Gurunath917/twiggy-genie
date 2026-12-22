import asyncio
import socket

import asyncpg
from sqlalchemy.exc import (
    DBAPIError,
    DataError,
    IntegrityError,
    InvalidRequestError,
    ProgrammingError,
    TimeoutError as SQLTimeoutError,
)

_CONNECTIVITY_TYPES = (
    ConnectionError,
    TimeoutError,
    socket.gaierror,
    SQLTimeoutError,
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
)

_EXCLUDED_TYPES = (
    asyncio.CancelledError,
    ProgrammingError,
    IntegrityError,
    DataError,
    InvalidRequestError,
    asyncpg.QueryCanceledError,
    asyncpg.InterfaceError,
    asyncpg.SerializationError,
    asyncpg.DeadlockDetectedError,
    asyncpg.UniqueViolationError,
    asyncpg.UndefinedTableError,
)


def is_db_connectivity_error(exc: BaseException) -> bool:
    """Return True only for genuine database connectivity, pool, DNS, or timeout failures."""
    if isinstance(exc, _EXCLUDED_TYPES):
        return False
    if isinstance(exc, _CONNECTIVITY_TYPES):
        return True
    if not isinstance(exc, DBAPIError):
        return False

    seen: set[tuple[int, bool]] = set()
    # (exception, allow_cause): inspect DBAPI wrappers and direct non-semantic driver orig.
    stack: list[tuple[BaseException, bool]] = [(exc, True)]
    while stack:
        node, allow_cause = stack.pop()
        state = (id(node), allow_cause)
        if state in seen:
            continue
        seen.add(state)

        if isinstance(node, _EXCLUDED_TYPES):
            continue
        if isinstance(node, _CONNECTIVITY_TYPES):
            return True

        if isinstance(node, DBAPIError):
            orig = getattr(node, "orig", None)
            if orig is not None:
                stack.append((orig, not isinstance(orig, (ValueError, RuntimeError))))
            cause = getattr(node, "__cause__", None)
            if cause is not None:
                stack.append((cause, isinstance(cause, DBAPIError)))
        elif allow_cause:
            cause = getattr(node, "__cause__", None)
            if cause is not None:
                stack.append((cause, False))

    return False
