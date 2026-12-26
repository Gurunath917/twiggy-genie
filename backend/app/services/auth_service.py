import secrets
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.core.security import (
    create_access_token,
    hash_password_async,
    verify_dummy_password_async,
    verify_password_async,
)
from app.models import Allergen, User, UserAllergen, UserProfile
from app.schemas.auth import (
    LoginRequest,
    LoginResponse,
    ProfileOut,
    RegisterRequest,
    UserOut,
)
from app.schemas.eval_token import EvalTokenRequest, EvalTokenResponse


def _extract_constraint_name(exc: IntegrityError) -> str | None:
    cause = getattr(exc.orig, "__cause__", None)
    if cause is not None and getattr(cause, "constraint_name", None):
        return str(cause.constraint_name)
    return getattr(exc.orig, "constraint_name", None)


async def register_user(session: AsyncSession, payload: RegisterRequest) -> UserOut:
    """Register a new user, profile, and allergen associations atomically."""
    # Fail before any DB commit if JWT signing configuration is missing/invalid.
    get_settings().require_jwt_secret()

    password_hash = await hash_password_async(payload.password)
    allergen_codes = [a.value for a in payload.allergens]

    try:
        async with session.begin():
            if allergen_codes:
                found_codes = set(
                    (
                        await session.execute(
                            select(Allergen.code).where(
                                Allergen.code.in_(allergen_codes)
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                missing = sorted(set(allergen_codes) - found_codes)
                if missing:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION",
                        message="One or more allergen codes are invalid.",
                        details={"unknown_allergens": missing},
                    )

            user = User(
                username=payload.username,
                password_hash=password_hash,
                role="user",
            )
            session.add(user)
            await session.flush()

            profile = UserProfile(
                user_id=user.id,
                diet=payload.diet,
                city=payload.city,
                budget_max=payload.budget,
                address_line=payload.address_line,
                lat=payload.lat,
                lng=payload.lng,
            )
            session.add(profile)

            for code in allergen_codes:
                session.add(UserAllergen(user_id=user.id, allergen_code=code))

            await session.flush()

        return UserOut(
            id=user.id,
            username=user.username,
            profile=ProfileOut(
                diet=profile.diet,
                allergens=allergen_codes,
                city=profile.city,
                budget=profile.budget_max,
                lat=profile.lat,
                lng=profile.lng,
            ),
        )
    except IntegrityError as exc:
        constraint = _extract_constraint_name(exc)
        if constraint == "uq_users_username_lower":
            raise AppError(
                status_code=409,
                code="CONFLICT",
                message="Username is already taken.",
                details={},
            ) from exc
        if constraint == "fk_user_allergens_allergen_code_allergens":
            raise AppError(
                status_code=422,
                code="VALIDATION",
                message="Invalid allergen code.",
                details={},
            ) from exc
        raise
    except Exception as exc:
        if is_db_connectivity_error(exc):
            raise AppError(
                status_code=503,
                code="DATABASE_UNAVAILABLE",
                message="Database connectivity check failed.",
                details={},
            ) from exc
        raise


async def authenticate_user(
    session: AsyncSession, payload: LoginRequest
) -> LoginResponse:
    """Authenticate credentials with Argon2id and return a signed HS256 JWT."""
    get_settings().require_jwt_secret()

    try:
        user = (
            await session.execute(
                select(User).where(func.lower(User.username) == payload.username)
            )
        ).scalar_one_or_none()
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
        await verify_dummy_password_async(payload.password)
        raise AppError(
            status_code=401,
            code="UNAUTHENTICATED",
            message="Invalid username or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    valid = await verify_password_async(payload.password, user.password_hash)
    if not valid:
        raise AppError(
            status_code=401,
            code="UNAUTHENTICATED",
            message="Invalid username or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token, expires_in = create_access_token(user.id)
    return LoginResponse(token=token, token_type="bearer", expires_in=expires_in)


async def issue_eval_token(
    session: AsyncSession, payload: EvalTokenRequest
) -> EvalTokenResponse:
    """Create a fresh isolated non-admin evaluation user and issue a bearer JWT."""
    get_settings().require_jwt_secret()

    register_payload = RegisterRequest(
        username=f"eval_{uuid4().hex}",
        password=secrets.token_urlsafe(32),
        diet=payload.to_diet_enum(),
        allergens=payload.allergens,
        city=payload.city,
        budget=payload.budget,
        address_line=None,
        lat=None,
        lng=None,
    )
    user_out = await register_user(session, register_payload)
    token, _ = create_access_token(user_out.id)
    return EvalTokenResponse(token=token)
