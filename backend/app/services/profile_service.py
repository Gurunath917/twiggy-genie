from uuid import UUID

from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.models.user import Allergen, User, UserAllergen, UserProfile
from app.schemas.auth import ProfileOut, UserOut
from app.schemas.profile import ProfileUpdateRequest


def _extract_constraint_name(exc: IntegrityError) -> str | None:
    cause = getattr(exc.orig, "__cause__", None)
    if cause is not None and getattr(cause, "constraint_name", None):
        return str(cause.constraint_name)
    return getattr(exc.orig, "constraint_name", None)


async def get_user_with_profile(
    session: AsyncSession, user_id: UUID
) -> User | None:
    """Fetch a user with profile and allergens in a single consistent SQL snapshot."""
    stmt = (
        select(User)
        .options(
            joinedload(User.profile),
            joinedload(User.user_allergens),
        )
        .where(User.id == user_id)
        .execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    return result.unique().scalar_one_or_none()


def build_user_out(user: User, allergen_codes: list[str] | None = None) -> UserOut:
    """Serialize a User and its required UserProfile into the approved UserOut schema."""
    profile = user.profile
    if profile is None:
        raise RuntimeError("Authenticated user profile record is missing.")
    codes = (
        sorted(allergen_codes)
        if allergen_codes is not None
        else sorted(ua.allergen_code for ua in user.user_allergens)
    )
    return UserOut(
        id=user.id,
        username=user.username,
        profile=ProfileOut(
            diet=profile.diet,
            allergens=codes,
            city=profile.city,
            budget=profile.budget_max,
            lat=profile.lat,
            lng=profile.lng,
        ),
    )


def _serialize_user_profile(
    user: User, profile: UserProfile, allergen_codes: list[str]
) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        profile=ProfileOut(
            diet=profile.diet,
            allergens=sorted(allergen_codes),
            city=profile.city,
            budget=profile.budget_max,
            lat=profile.lat,
            lng=profile.lng,
        ),
    )


async def update_user_profile(
    session: AsyncSession,
    user_id: UUID,
    payload: ProfileUpdateRequest,
) -> UserOut:
    """Atomically verify user, lock profile, validate effective state, and apply partial updates."""
    fields_set = payload.model_fields_set

    try:
        async with session.begin():
            user = (
                await session.execute(
                    select(User)
                    .where(User.id == user_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if user is None:
                raise AppError(
                    status_code=401,
                    code="UNAUTHENTICATED",
                    message="Invalid or expired authentication token.",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            profile = (
                await session.execute(
                    select(UserProfile)
                    .where(UserProfile.user_id == user_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if profile is None:
                raise RuntimeError("Authenticated user profile record is missing.")

            existing_codes = set(
                (
                    await session.execute(
                        select(UserAllergen.allergen_code)
                        .where(UserAllergen.user_id == user_id)
                        .order_by(UserAllergen.allergen_code)
                    )
                )
                .scalars()
                .all()
            )

            if not fields_set:
                return _serialize_user_profile(user, profile, sorted(existing_codes))

            if "allergens" in fields_set:
                if payload.allergens is None:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION",
                        message="allergens cannot be null.",
                        details={},
                    )
                desired_codes = {a.value for a in payload.allergens}
                if desired_codes:
                    found_codes = set(
                        (
                            await session.execute(
                                select(Allergen.code).where(
                                    Allergen.code.in_(desired_codes)
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    missing = sorted(desired_codes - found_codes)
                    if missing:
                        raise AppError(
                            status_code=422,
                            code="VALIDATION",
                            message="One or more allergen codes are invalid.",
                            details={"unknown_allergens": missing},
                        )
            else:
                desired_codes = set(existing_codes)

            effective_lat = payload.lat if "lat" in fields_set else profile.lat
            effective_lng = payload.lng if "lng" in fields_set else profile.lng
            if (effective_lat is None) != (effective_lng is None):
                raise AppError(
                    status_code=422,
                    code="VALIDATION",
                    message="lat and lng must both be provided or both be null.",
                    details={},
                )

            scalar_changed = False
            if "diet" in fields_set:
                if payload.diet is None:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION",
                        message="diet cannot be null.",
                        details={},
                    )
                if payload.diet != profile.diet:
                    profile.diet = payload.diet
                    scalar_changed = True

            if "city" in fields_set:
                if payload.city is None:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION",
                        message="city cannot be null.",
                        details={},
                    )
                if payload.city != profile.city:
                    profile.city = payload.city
                    scalar_changed = True

            if "budget" in fields_set and payload.budget != profile.budget_max:
                profile.budget_max = payload.budget
                scalar_changed = True

            if (
                "address_line" in fields_set
                and payload.address_line != profile.address_line
            ):
                profile.address_line = payload.address_line
                scalar_changed = True

            if "lat" in fields_set and payload.lat != profile.lat:
                profile.lat = payload.lat
                scalar_changed = True

            if "lng" in fields_set and payload.lng != profile.lng:
                profile.lng = payload.lng
                scalar_changed = True

            to_delete = existing_codes - desired_codes
            to_insert = desired_codes - existing_codes
            allergens_changed = bool(to_delete or to_insert)

            if scalar_changed or allergens_changed:
                profile.updated_at = func.greatest(
                    func.clock_timestamp(),
                    UserProfile.updated_at + text("INTERVAL '1 microsecond'"),
                )

            if to_delete:
                await session.execute(
                    delete(UserAllergen).where(
                        UserAllergen.user_id == user_id,
                        UserAllergen.allergen_code.in_(to_delete),
                    )
                )
            if to_insert:
                for code in sorted(to_insert):
                    session.add(UserAllergen(user_id=user_id, allergen_code=code))

            if scalar_changed or allergens_changed:
                await session.flush()
                await session.refresh(profile)

            final_codes = (
                await session.execute(
                    select(UserAllergen.allergen_code)
                    .where(UserAllergen.user_id == user_id)
                    .order_by(UserAllergen.allergen_code)
                )
            ).scalars().all()
            result = _serialize_user_profile(user, profile, list(final_codes))

        return result
    except IntegrityError as exc:
        constraint = _extract_constraint_name(exc)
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
