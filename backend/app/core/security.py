import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
import jwt

from app.core.config import get_settings
from app.core.errors import AppError

_PASSWORD_HASHER = PasswordHasher()
_DUMMY_PASSWORD_HASH = _PASSWORD_HASHER.hash("dummy-timing-equalizer-secret")


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _PASSWORD_HASHER.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    try:
        return _PASSWORD_HASHER.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


async def hash_password_async(password: str) -> str:
    """Offload CPU-intensive Argon2id hashing from the async event loop."""
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, password_hash: str) -> bool:
    """Offload CPU-intensive Argon2id verification from the async event loop."""
    return await asyncio.to_thread(verify_password, password, password_hash)


async def verify_dummy_password_async(password: str) -> None:
    """Perform dummy Argon2id verification to equalize unknown-username timing."""
    await asyncio.to_thread(verify_password, password, _DUMMY_PASSWORD_HASH)


def create_access_token(user_id: UUID) -> tuple[str, int]:
    """Create a signed HS256 JWT access token returning (token, expires_in_seconds)."""
    settings = get_settings()
    secret = settings.require_jwt_secret()
    ttl = settings.jwt_ttl_seconds
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
    }
    token = jwt.encode(payload, secret, algorithm=settings.jwt_algorithm)
    return token, ttl


def decode_access_token(token: str) -> UUID:
    """Verify a JWT access token and return the authenticated user UUID."""
    settings = get_settings()
    secret = settings.require_jwt_secret()
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[settings.jwt_algorithm],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            options={"require": ["sub", "iss", "aud", "exp"]},
        )
        if "iat" in payload:
            iat = payload["iat"]
            if isinstance(iat, bool) or not isinstance(iat, int):
                raise jwt.InvalidIssuedAtError(
                    "Issued At claim (iat) must be an integer."
                )
            now_ts = int(datetime.now(timezone.utc).timestamp())
            if iat < 0 or iat > now_ts:
                raise jwt.InvalidIssuedAtError(
                    "Token issued in the future or out of range."
                )
        return UUID(str(payload["sub"]))
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise AppError(
            status_code=401,
            code="UNAUTHENTICATED",
            message="Invalid or expired authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
