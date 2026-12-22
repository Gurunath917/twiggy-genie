from dataclasses import dataclass
from datetime import datetime
import difflib
import re

from sqlalchemy import and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.models.catalog import Dish, DishAllergen, Restaurant
from app.models.enums import DietEnum, EtaSourceEnum, VegTypeEnum
from app.models.user import UserProfile
from app.schemas.restaurant import (
    SUPPORTED_CITIES,
    SUPPORTED_CUISINES,
    RestaurantDetailOut,
    RestaurantOut,
    RestaurantSummaryOut,
)
from app.services.availability import is_restaurant_open, resolve_ist_now
from app.services.eta import resolve_restaurant_eta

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
    conditions = [Dish.restaurant_id == Restaurant.id]
    if diet == DietEnum.VEG:
        conditions.append(Dish.veg_type == VegTypeEnum.VEG)
    elif diet == DietEnum.JAIN:
        conditions.append(
            and_(Dish.veg_type == VegTypeEnum.VEG, Dish.jain_friendly.is_(True))
        )
    elif diet == DietEnum.EGG:
        conditions.append(Dish.veg_type.in_((VegTypeEnum.VEG, VegTypeEnum.EGG)))

    if "egg" in allergen_codes:
        conditions.append(Dish.veg_type != VegTypeEnum.EGG)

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
    """Compute arithmetic centroids across ALL restaurants in each requested city."""
    if not cities:
        return {}
    stmt = (
        select(
            Restaurant.city,
            func.avg(Restaurant.lat),
            func.avg(Restaurant.lng),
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
    now: datetime | None = None,
) -> list[RestaurantResult]:
    """Deterministically discover restaurants with IST availability, ETA, and dietary guards."""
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
    if effective_veg_safe:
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
        eta_minutes, eta_source, eta_is_estimated = resolve_restaurant_eta(
            restaurant_lat=float(row.lat),
            restaurant_lng=float(row.lng),
            user_lat=profile.lat,
            user_lng=profile.lng,
            city_centroid=centroids.get(str(row.city)),
        )
        results.append(
            RestaurantResult(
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
