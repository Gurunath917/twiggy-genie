from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import difflib
import math
import re

from sqlalchemy import Numeric, cast, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.models.catalog import Dish, DishAllergen, Restaurant
from app.models.enums import AllergenEnum, DietEnum, EtaSourceEnum, VegTypeEnum
from app.models.user import UserProfile
from app.schemas.profile import PG_INT32_MAX
from app.schemas.restaurant import (
    SUPPORTED_CITIES,
    SUPPORTED_CUISINES,
    RestaurantDetailOut,
    RestaurantOut,
    RestaurantSummaryOut,
)
from app.services.availability import is_restaurant_open, resolve_ist_now
from app.services.compatibility import (
    build_dish_compatibility_clauses,
    resolve_compatibility_policy,
)
from app.services.eta import check_delivery_deadline, resolve_restaurant_eta

_RESTAURANT_ID_RE = re.compile(r"^R\d{3}$")

_CITY_LOOKUP = {city.lower(): city for city in SUPPORTED_CITIES}
_CUISINE_LOOKUP = {cuisine.lower(): cuisine for cuisine in SUPPORTED_CUISINES}


@dataclass(frozen=True)
class RestaurantResult:
    """Domain result carrying both persisted and effective availability separately."""

    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    price_band: int
    persisted_is_open: bool
    is_open_now: bool
    open_hours: str
    eta_minutes: int
    eta_source: EtaSourceEnum
    eta_is_estimated: bool
    description: str

    def to_summary_out(self) -> RestaurantSummaryOut:
        """Build MCP-safe summary (structurally excludes untrusted description)."""
        return RestaurantSummaryOut(
            id=self.id,
            name=self.name,
            city=self.city,
            cuisine=self.cuisine,
            rating=self.rating,
            price_band=self.price_band,
            is_open=self.is_open_now,
            open_hours=self.open_hours,
            eta_minutes=self.eta_minutes,
            eta_source=self.eta_source,
            eta_is_estimated=self.eta_is_estimated,
        )

    def to_rest_out(self) -> RestaurantOut:
        """Build REST restaurant payload including verbatim untrusted description."""
        return RestaurantOut(
            id=self.id,
            name=self.name,
            city=self.city,
            cuisine=self.cuisine,
            rating=self.rating,
            price_band=self.price_band,
            is_open=self.is_open_now,
            open_hours=self.open_hours,
            eta_minutes=self.eta_minutes,
            eta_source=self.eta_source,
            eta_is_estimated=self.eta_is_estimated,
            description=self.description,
        )

    def to_detail_out(self) -> RestaurantDetailOut:
        """Build REST restaurant detail payload including menu_url."""
        return RestaurantDetailOut(
            id=self.id,
            name=self.name,
            city=self.city,
            cuisine=self.cuisine,
            rating=self.rating,
            price_band=self.price_band,
            is_open=self.is_open_now,
            open_hours=self.open_hours,
            eta_minutes=self.eta_minutes,
            eta_source=self.eta_source,
            eta_is_estimated=self.eta_is_estimated,
            description=self.description,
            menu_url=f"/api/restaurants/{self.id}/menu",
        )


def _escape_like_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _resolve_canonical_token(
    raw: str,
    lookup: dict[str, str],
    allowed: tuple[str, ...],
    *,
    field_name: str,
) -> str:
    if not isinstance(raw, str):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"{field_name} must be a string.",
            details={"field": field_name},
        )
    if "\x00" in raw:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"{field_name} cannot contain NUL characters.",
            details={"field": field_name},
        )
    normalized = " ".join(raw.strip().split())
    if not normalized:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"{field_name} cannot be blank.",
            details={"field": field_name},
        )
    canonical = lookup.get(normalized.lower())
    if canonical is not None:
        return canonical

    lower_suggestions = difflib.get_close_matches(
        normalized.lower(), list(lookup.keys()), n=2, cutoff=0.5
    )
    suggestions = [lookup[key] for key in lower_suggestions]
    details: dict[str, object] = {"field": field_name}
    if suggestions:
        details["did_you_mean"] = suggestions
    raise AppError(
        status_code=422,
        code="VALIDATION",
        message=f"Unsupported {field_name}: '{normalized}'.",
        details=details,
    )


def _validate_name_query(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="name_query must be a string.",
            details={"field": "name_query"},
        )
    if "\x00" in raw:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="name_query cannot contain NUL characters.",
            details={"field": "name_query"},
        )
    normalized = " ".join(raw.strip().split())
    if not normalized:
        return None
    if len(normalized) > 100:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="name_query must be at most 100 characters.",
            details={"field": "name_query"},
        )
    return normalized


def _validate_max_price_band(value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 4):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="max_price_band must be an integer between 1 and 4.",
            details={"field": "max_price_band"},
        )
    return value


def _build_veg_safe_clause(diet: DietEnum, allergen_codes: set[str]):
    # Per docs/MCP_DESIGN.md §3, veg_safe=True requires at least one veg dish
    # (and jain_friendly=True for jain callers) that passes all allergen exclusions.
    # Requiring veg_type == VEG inherently satisfies the conservative egg-allergen rule.
    conditions = [
        Dish.restaurant_id == Restaurant.id,
        Dish.veg_type == VegTypeEnum.VEG,
    ]
    if diet == DietEnum.JAIN:
        conditions.append(Dish.jain_friendly.is_(True))

    if allergen_codes:
        has_forbidden_allergen = exists(
            select(1).where(
                DishAllergen.dish_id == Dish.id,
                DishAllergen.allergen_code.in_(sorted(allergen_codes)),
            )
        )
        conditions.append(~has_forbidden_allergen)

    return exists(select(1).where(*conditions))


async def _fetch_city_centroids(
    session: AsyncSession, cities: set[str]
) -> dict[str, tuple[float, float]]:
    """Compute deterministic arithmetic centroids across ALL restaurants in each city."""
    if not cities:
        return {}
    stmt = (
        select(
            Restaurant.city,
            func.avg(cast(Restaurant.lat, Numeric)),
            func.avg(cast(Restaurant.lng, Numeric)),
        )
        .where(Restaurant.city.in_(sorted(cities)))
        .group_by(Restaurant.city)
    )
    rows = (await session.execute(stmt)).all()
    centroids: dict[str, tuple[float, float]] = {}
    for city_name, avg_lat, avg_lng in rows:
        if avg_lat is not None and avg_lng is not None:
            centroids[str(city_name)] = (float(avg_lat), float(avg_lng))
    return centroids


def _validate_optional_int_range(
    value: int | None, *, field_name: str, low: int, high: int
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (low <= value <= high):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"{field_name} must be an integer between {low} and {high}.",
            details={"field": field_name},
        )
    return value


def _validate_min_rating(value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="min_rating must be a finite number between 0 and 5.",
            details={"field": "min_rating"},
        )
    numeric = float(value)
    if not math.isfinite(numeric) or not (0.0 <= numeric <= 5.0):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="min_rating must be between 0 and 5.",
            details={"field": "min_rating"},
        )
    return numeric


def _normalize_extra_allergens(
    exclude_allergens: Iterable[AllergenEnum | str] | None,
) -> set[str]:
    if exclude_allergens is None:
        return set()
    normalized: set[str] = set()
    for item in exclude_allergens:
        if isinstance(item, AllergenEnum):
            normalized.add(item.value)
        elif isinstance(item, str):
            token = item.strip().lower()
            try:
                normalized.add(AllergenEnum(token).value)
            except ValueError as exc:
                raise AppError(
                    status_code=422,
                    code="VALIDATION",
                    message=f"Unsupported allergen code: '{token}'.",
                    details={"field": "exclude_allergens"},
                ) from exc
        else:
            raise AppError(
                status_code=422,
                code="VALIDATION",
                message="exclude_allergens must contain valid allergen codes.",
                details={"field": "exclude_allergens"},
            )
    return normalized


async def search_restaurants(
    session: AsyncSession,
    *,
    profile: UserProfile,
    allergen_codes: set[str],
    city: str | None = None,
    cuisine: str | None = None,
    name_query: str | None = None,
    open_only: bool = True,
    veg_safe: bool | None = None,
    max_price_band: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    max_price: int | None = None,
    price_below: int | None = None,
    spice_min: int | None = None,
    spice_max: int | None = None,
    veg_only: bool | None = None,
    jain_friendly: bool | None = None,
    exclude_allergens: Iterable[AllergenEnum | str] | None = None,
    now: datetime | None = None,
) -> list[RestaurantResult]:
    """Deterministically discover restaurants with IST availability, ETA, and single-dish guards."""
    effective_now = resolve_ist_now(now)

    raw_city = profile.city if city is None else city
    canonical_city = _resolve_canonical_token(
        raw_city, _CITY_LOOKUP, SUPPORTED_CITIES, field_name="city"
    )
    canonical_cuisine = (
        _resolve_canonical_token(
            cuisine, _CUISINE_LOOKUP, SUPPORTED_CUISINES, field_name="cuisine"
        )
        if cuisine is not None
        else None
    )
    normalized_name = _validate_name_query(name_query)
    validated_price_band = _validate_max_price_band(max_price_band)
    validated_min_rating = _validate_min_rating(min_rating)
    validated_max_eta = _validate_optional_int_range(
        max_eta_minutes, field_name="max_eta_minutes", low=1, high=240
    )
    validated_max_price = _validate_optional_int_range(
        max_price, field_name="max_price", low=1, high=PG_INT32_MAX
    )
    validated_price_below = _validate_optional_int_range(
        price_below, field_name="price_below", low=1, high=PG_INT32_MAX
    )
    validated_spice_min = _validate_optional_int_range(
        spice_min, field_name="spice_min", low=0, high=5
    )
    validated_spice_max = _validate_optional_int_range(
        spice_max, field_name="spice_max", low=0, high=5
    )
    if (
        validated_spice_min is not None
        and validated_spice_max is not None
        and validated_spice_min > validated_spice_max
    ):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="spice_min must be less than or equal to spice_max.",
            details={"field": "spice_min"},
        )
    if veg_only is not None and not isinstance(veg_only, bool):
        raise AppError(422, "VALIDATION", "veg_only must be a boolean.", {"field": "veg_only"})
    if jain_friendly is not None and not isinstance(jain_friendly, bool):
        raise AppError(
            422, "VALIDATION", "jain_friendly must be a boolean.", {"field": "jain_friendly"}
        )
    extra_allergens = _normalize_extra_allergens(exclude_allergens)

    effective_veg_safe = (
        profile.diet in (DietEnum.VEG, DietEnum.JAIN) if veg_safe is None else veg_safe
    )
    if not isinstance(effective_veg_safe, bool):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="veg_safe must be a boolean.",
            details={"field": "veg_safe"},
        )
    if not isinstance(open_only, bool):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="open_only must be a boolean.",
            details={"field": "open_only"},
        )

    filters = [Restaurant.city == canonical_city]
    if canonical_cuisine is not None:
        filters.append(Restaurant.cuisine == canonical_cuisine)
    if normalized_name is not None:
        escaped = _escape_like_literal(normalized_name)
        filters.append(Restaurant.name.ilike(f"%{escaped}%", escape="\\"))
    if open_only:
        filters.append(Restaurant.is_open.is_(True))
    if validated_price_band is not None:
        filters.append(Restaurant.price_band <= validated_price_band)
    if validated_min_rating is not None:
        filters.append(Restaurant.rating >= validated_min_rating)

    dish_constraints_active = any(
        val is not None
        for val in (
            validated_max_eta,
            validated_max_price,
            validated_price_below,
            validated_spice_min,
            validated_spice_max,
            veg_only,
            jain_friendly,
        )
    ) or bool(extra_allergens)

    if effective_veg_safe and not dish_constraints_active:
        filters.append(_build_veg_safe_clause(profile.diet, allergen_codes))

    stmt = (
        select(
            Restaurant.id,
            Restaurant.name,
            Restaurant.city,
            Restaurant.cuisine,
            Restaurant.rating,
            Restaurant.price_band,
            Restaurant.is_open,
            Restaurant.open_hours,
            Restaurant.lat,
            Restaurant.lng,
            Restaurant.description,
        )
        .where(*filters)
        .order_by(Restaurant.rating.desc(), Restaurant.id.asc())
    )

    try:
        rows = (await session.execute(stmt)).all()
        eligible: list[tuple[object, bool]] = []
        for row in rows:
            effective_open = is_restaurant_open(
                bool(row.is_open), str(row.open_hours), now=effective_now
            )
            if open_only and not effective_open:
                continue
            eligible.append((row, effective_open))

        if not eligible:
            return []

        centroids: dict[str, tuple[float, float]] = {}
        if profile.lat is None and profile.lng is None:
            centroids = await _fetch_city_centroids(
                session, {str(row.city) for row, _ in eligible}
            )

        min_prep_by_rest: dict[str, int] | None = None
        if dish_constraints_active:
            policy = resolve_compatibility_policy(
                diet=profile.diet,
                profile_allergens=allergen_codes,
                veg_only=True if (veg_only is True or effective_veg_safe) else veg_only,
                jain_friendly=jain_friendly,
                extra_allergens=extra_allergens,
            )
            dish_filters = [
                Dish.restaurant_id.in_([str(row.id) for row, _ in eligible]),
                *build_dish_compatibility_clauses(policy),
            ]
            if validated_max_price is not None:
                dish_filters.append(Dish.price <= validated_max_price)
            if validated_price_below is not None:
                dish_filters.append(Dish.price < validated_price_below)
            if validated_spice_min is not None:
                dish_filters.append(Dish.spice_level >= validated_spice_min)
            if validated_spice_max is not None:
                dish_filters.append(Dish.spice_level <= validated_spice_max)
            if validated_max_eta is not None:
                dish_filters.append(Dish.prep_minutes.is_not(None))
                dish_filters.append(Dish.prep_minutes >= 0)

            prep_rows = (
                await session.execute(
                    select(Dish.restaurant_id, func.min(Dish.prep_minutes))
                    .where(*dish_filters)
                    .group_by(Dish.restaurant_id)
                )
            ).all()
            min_prep_by_rest = (
                {
                    str(rid): int(min_prep)
                    for rid, min_prep in prep_rows
                    if min_prep is not None and int(min_prep) >= 0
                }
                if validated_max_eta is not None
                else {
                    str(rid): int(min_prep) if min_prep is not None else -1
                    for rid, min_prep in prep_rows
                }
            )
    except AppError:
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

    results: list[RestaurantResult] = []
    for row, effective_open in eligible:
        rid = str(row.id)
        if min_prep_by_rest is not None and rid not in min_prep_by_rest:
            continue
        eta_minutes, eta_source, eta_is_estimated = resolve_restaurant_eta(
            restaurant_lat=float(row.lat),
            restaurant_lng=float(row.lng),
            user_lat=profile.lat,
            user_lng=profile.lng,
            city_centroid=centroids.get(str(row.city)),
        )
        if validated_max_eta is not None:
            assert min_prep_by_rest is not None
            if not check_delivery_deadline(
                eta_minutes, [min_prep_by_rest[rid]], validated_max_eta
            ):
                continue
        results.append(
            RestaurantResult(
                id=rid,
                name=str(row.name),
                city=str(row.city),
                cuisine=str(row.cuisine),
                rating=float(row.rating),
                price_band=int(row.price_band),
                persisted_is_open=bool(row.is_open),
                is_open_now=effective_open,
                open_hours=str(row.open_hours),
                eta_minutes=eta_minutes,
                eta_source=eta_source,
                eta_is_estimated=eta_is_estimated,
                description=str(row.description),
            )
        )
    return results


async def get_restaurant_by_id(
    session: AsyncSession,
    *,
    restaurant_id: str,
    profile: UserProfile,
    now: datetime | None = None,
) -> RestaurantResult:
    """Fetch a single restaurant (including closed ones) with effective IST availability and ETA."""
    effective_now = resolve_ist_now(now)
    if (
        not isinstance(restaurant_id, str)
        or "\x00" in restaurant_id
        or not _RESTAURANT_ID_RE.fullmatch(restaurant_id)
    ):
        raise AppError(
            status_code=404,
            code="RESTAURANT_NOT_FOUND",
            message="Restaurant not found.",
            details={},
        )

    stmt = select(
        Restaurant.id,
        Restaurant.name,
        Restaurant.city,
        Restaurant.cuisine,
        Restaurant.rating,
        Restaurant.price_band,
        Restaurant.is_open,
        Restaurant.open_hours,
        Restaurant.lat,
        Restaurant.lng,
        Restaurant.description,
    ).where(Restaurant.id == restaurant_id)

    try:
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            raise AppError(
                status_code=404,
                code="RESTAURANT_NOT_FOUND",
                message="Restaurant not found.",
                details={"restaurant_id": restaurant_id},
            )
        centroids: dict[str, tuple[float, float]] = {}
        if profile.lat is None and profile.lng is None:
            centroids = await _fetch_city_centroids(session, {str(row.city)})
    except AppError:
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

    effective_open = is_restaurant_open(
        bool(row.is_open), str(row.open_hours), now=effective_now
    )
    eta_minutes, eta_source, eta_is_estimated = resolve_restaurant_eta(
        restaurant_lat=float(row.lat),
        restaurant_lng=float(row.lng),
        user_lat=profile.lat,
        user_lng=profile.lng,
        city_centroid=centroids.get(str(row.city)),
    )
    return RestaurantResult(
        id=str(row.id),
        name=str(row.name),
        city=str(row.city),
        cuisine=str(row.cuisine),
        rating=float(row.rating),
        price_band=int(row.price_band),
        persisted_is_open=bool(row.is_open),
        is_open_now=effective_open,
        open_hours=str(row.open_hours),
        eta_minutes=eta_minutes,
        eta_source=eta_source,
        eta_is_estimated=eta_is_estimated,
        description=str(row.description),
    )
