from uuid import UUID

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.security import decode_access_token
from app.db.errors import is_db_connectivity_error
from app.db.session import get_db
from app.models.user import User
from app.services.profile_service import get_user_with_profile

_bearer_scheme = HTTPBearer(auto_error=False)


def get_current_user_id(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> UUID:
    """Extract and validate a bearer JWT, returning the verified user UUID."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AppError(
            status_code=401,
            code="UNAUTHENTICATED",
            message="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = credentials.credentials
    if not token or any(ch.isspace() for ch in token):
        raise AppError(
            status_code=401,
            code="UNAUTHENTICATED",
            message="Invalid or expired authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return decode_access_token(token)


async def get_current_user(
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> User:
    """Resolve the authenticated User with eagerly loaded profile and allergens.

    Does not commit or mutate the session; write endpoints should depend on
    get_current_user_id and manage their own explicit database transaction.
    """
    try:
        user = await get_user_with_profile(session, user_id)
    except Exception as exc:
        if is_db_connectivity_error(exc):
            raise AppError(
                status_code=503,
                code="DATABASE_UNAVAILABLE",
                message="Database connectivity check failed.",
                details={},
            ) from exc
        raise

    if user is None:
        raise AppError(
            status_code=401,
            code="UNAUTHENTICATED",
            message="Invalid or expired authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if user.profile is None:
        raise RuntimeError("Authenticated user profile record is missing.")
    return user
