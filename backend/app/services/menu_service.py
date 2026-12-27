from collections import defaultdict
from datetime import datetime
import re

from sqlalchemy import Numeric, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.models.catalog import Dish, DishAllergen, Restaurant
from app.models.user import UserProfile
from app.schemas.menu import (
    DishOut,
    MenuDetails,
    MenuQuery,
    MenuResponse,
    MenuRestaurantDetails,
    MenuRestaurantOut,
)
from app.services.availability import is_restaurant_open, resolve_ist_now
from app.services.compatibility import (
    build_dish_compatibility_clauses,
    resolve_compatibility_policy,
)
from app.services.eta import check_delivery_deadline, resolve_restaurant_eta

_RESTAURANT_ID_RE = re.compile(r"^R\d{3}$")


async def _fetch_single_city_centroid(
    session: AsyncSession, city: str
) -> tuple[float, float] | None:
    row = (
        await session.execute(
            select(
                func.avg(cast(Restaurant.lat, Numeric)),
                func.avg(cast(Restaurant.lng, Numeric)),
            ).where(Restaurant.city == city)
        )
    ).one()
    avg_lat, avg_lng = row
    if avg_lat is None or avg_lng is None:
        return None
    return float(avg_lat), float(avg_lng)


async def get_restaurant_menu(
    session: AsyncSession,
    *,
    restaurant_id: str,
    profile: UserProfile,
    allergen_codes: set[str],
    params: MenuQuery | None = None,
    now: datetime | None = None,
) -> MenuResponse:
    """Keep the REST summary limited to id, name and effective availability."""
    menu = await get_menu_details(
        session,
        restaurant_id=restaurant_id,
        profile=profile,
        allergen_codes=allergen_codes,
        params=params,
        now=now,
    )
    return MenuResponse(
        restaurant=MenuRestaurantOut(
            id=menu.restaurant.id, name=menu.restaurant.name, is_open=menu.restaurant.is_open
        ),
        dishes=menu.dishes,
    )


async def get_menu_details(
    session: AsyncSession,
    *,
    restaurant_id: str,
    profile: UserProfile,
    allergen_codes: set[str],
    params: MenuQuery | None = None,
    now: datetime | None = None,
) -> MenuDetails:
    """Return a restaurant's filtered menu (read-only) using tighten-only profile guards.

    Query counts (excluding authentication):
    - Malformed restaurant_id: 0 queries (raises 404 RESTAURANT_NOT_FOUND).
    - Unknown valid restaurant_id: 1 query (raises 404 RESTAURANT_NOT_FOUND).
    - Valid restaurant with no matching dishes: 2 queries.
    - Valid restaurant with matching dishes: 3 queries.
    """
    effective_now = resolve_ist_now(now)
    effective_params = MenuQuery() if params is None else params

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

    extra_allergens = (
        {a.value for a in effective_params.exclude_allergens}
        if effective_params.exclude_allergens is not None
        else None
    )
    policy = resolve_compatibility_policy(
        diet=profile.diet,
        profile_allergens=allergen_codes,
        veg_only=effective_params.veg_only,
        jain_friendly=effective_params.jain_friendly,
        extra_allergens=extra_allergens,
    )

    dish_filters = [
        Dish.restaurant_id == restaurant_id,
        *build_dish_compatibility_clauses(policy),
    ]
    if effective_params.max_price is not None:
        dish_filters.append(Dish.price <= effective_params.max_price)
    if effective_params.price_below is not None:
        dish_filters.append(Dish.price < effective_params.price_below)
    if effective_params.spice_min is not None:
        dish_filters.append(Dish.spice_level >= effective_params.spice_min)
    if effective_params.spice_max is not None:
        dish_filters.append(Dish.spice_level <= effective_params.spice_max)
    if effective_params.max_eta_minutes is not None:
        dish_filters.append(Dish.prep_minutes.is_not(None))
        dish_filters.append(Dish.prep_minutes >= 0)

    rest_stmt = select(
        Restaurant.id,
        Restaurant.name,
        Restaurant.city,
        Restaurant.is_open,
        Restaurant.open_hours,
        Restaurant.lat,
        Restaurant.lng,
    ).where(Restaurant.id == restaurant_id)

    dish_stmt = (
        select(
            Dish.id,
            Dish.name,
            Dish.veg_type,
            Dish.jain_friendly,
            Dish.spice_level,
            Dish.price,
            Dish.prep_minutes,
            Dish.rating,
        )
        .where(*dish_filters)
        .order_by(Dish.id.asc())
    )

    try:
        rest_row = (await session.execute(rest_stmt)).one_or_none()
        if rest_row is None:
            raise AppError(
                status_code=404,
                code="RESTAURANT_NOT_FOUND",
                message="Restaurant not found.",
                details={"restaurant_id": restaurant_id},
            )

        travel_minutes: int | None = None
        if effective_params.max_eta_minutes is not None:
            centroid = None
            if profile.lat is None and profile.lng is None:
                centroid = await _fetch_single_city_centroid(session, str(rest_row.city))
            travel_minutes, _, _ = resolve_restaurant_eta(
                restaurant_lat=float(rest_row.lat),
                restaurant_lng=float(rest_row.lng),
                user_lat=profile.lat,
                user_lng=profile.lng,
                city_centroid=centroid,
            )

        dish_rows = (await session.execute(dish_stmt)).all()
        if effective_params.max_eta_minutes is not None and travel_minutes is not None:
            dish_rows = [
                row
                for row in dish_rows
                if check_delivery_deadline(
                    travel_minutes,
                    [row.prep_minutes],
                    effective_params.max_eta_minutes,
                )
            ]
        allergens_by_dish: dict[str, list[str]] = defaultdict(list)
        if dish_rows:
            dish_ids = [str(row.id) for row in dish_rows]
            alg_stmt = (
                select(DishAllergen.dish_id, DishAllergen.allergen_code)
                .where(DishAllergen.dish_id.in_(dish_ids))
                .order_by(DishAllergen.dish_id.asc(), DishAllergen.allergen_code.asc())
            )
            for dish_id, allergen_code in (await session.execute(alg_stmt)).all():
                allergens_by_dish[str(dish_id)].append(str(allergen_code))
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
        bool(rest_row.is_open), str(rest_row.open_hours), now=effective_now
    )
    restaurant_out = MenuRestaurantDetails(
        id=str(rest_row.id),
        name=str(rest_row.name),
        city=str(rest_row.city),
        open_hours=str(rest_row.open_hours),
        is_open=effective_open,
    )
    dishes_out = [
        DishOut(
            id=str(row.id),
            name=str(row.name),
            veg_type=row.veg_type,
            jain_friendly=bool(row.jain_friendly),
            spice_level=int(row.spice_level),
            allergens=allergens_by_dish.get(str(row.id), []),
            price=int(row.price),
            prep_minutes=int(row.prep_minutes),
            rating=float(row.rating),
        )
        for row in dish_rows
    ]
    return MenuDetails(restaurant=restaurant_out, dishes=dishes_out)
