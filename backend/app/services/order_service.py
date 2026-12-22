"""Transactional order preview, canonical fingerprinting, delivery/ETA, and confirmation service.

Locking hierarchy (aligned with PATCH /api/me and M3 cart_service):
1. users (SELECT, no lock) — verifies authenticated user existence (401 if missing).
2. user_profiles (SELECT ... FOR UPDATE, populate_existing=True) — common serialization
   point shared with profile and cart mutations.
3. user_allergens (SELECT, no lock) — reads current committed allergen exclusions.
4. carts (active row SELECT ... FOR UPDATE, populate_existing=True) — serializes
   cart reads, price snapshot refreshes, version bumps, and confirmation superseding.
5. cart_items (LEFT OUTER JOIN dishes, no extra lock — serialized by user_profiles + carts),
   restaurants, dish_allergens, city centroid aggregate, and bulk expire of prior
   PENDING order_confirmations scoped to (user_id, cart_id), followed by inserting the
   new PENDING OrderConfirmation row.

All work runs inside one explicit async with session.begin(): transaction requiring a clean
session (never creates an order and never records consent during preview). When no explicit
test clock (now) is provided, the IST timestamp is captured after acquiring locks and reused
consistently for availability evaluation, confirmation created_at/expires_at, and response
serialization.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from uuid import UUID, uuid4

from sqlalchemy import Numeric, cast, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.models.cart import Cart, CartItem
from app.models.catalog import Dish, DishAllergen, Restaurant
from app.models.enums import ConfirmationStatusEnum, DietEnum, EtaSourceEnum
from app.models.order import OrderConfirmation
from app.models.user import User, UserAllergen, UserProfile
from app.schemas.cart import CartWarningOut
from app.schemas.order import (
    OrderPreviewItemOut,
    OrderPreviewRequest,
    OrderPreviewResponse,
    OrderPreviewRestaurantOut,
)
from app.schemas.profile import PG_INT32_MAX
from app.services.availability import is_restaurant_open, resolve_ist_now
from app.services.compatibility import evaluate_dish_violations
from app.services.eta import resolve_restaurant_eta

_ACTIVE_CART_STATUS = "ACTIVE"
_MAX_ITEM_QUANTITY = 50
_SECOND_CONFIRMATION_THRESHOLD = 2000


def _validate_optional_budget(budget: object) -> int | None:
    if budget is None:
        return None
    if isinstance(budget, bool) or not isinstance(budget, int):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"budget must be an integer between 1 and {PG_INT32_MAX}.",
            details={"field": "budget"},
        )
    if budget < 1 or budget > PG_INT32_MAX:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"budget must be between 1 and {PG_INT32_MAX}.",
            details={"field": "budget"},
        )
    return budget


def _validate_confirmation_ttl(ttl: object) -> int:
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1:
        raise RuntimeError("CONFIRMATION_TTL_SECONDS must be a positive integer.")
    return ttl


def _normalize_coord(value: float | int, *, low: float, high: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number.") from exc
    if not math.isfinite(numeric) or numeric < low or numeric > high:
        raise ValueError(f"{name} must be finite and within [{low}, {high}].")
    return 0.0 if numeric == 0.0 else numeric


def _compute_budget_warnings(
    total_amount: int, *, request_budget: int | None, profile_budget: int | None
) -> list[CartWarningOut]:
    effective_budget = request_budget if request_budget is not None else profile_budget
    if effective_budget is not None and total_amount > effective_budget:
        return [
            CartWarningOut(
                code="BUDGET_WARNING",
                message=f"Order total ({total_amount}) exceeds effective budget ({effective_budget}).",
            )
        ]
    return []


def compute_order_fingerprint(
    *,
    user_id: UUID,
    cart_id: UUID,
    cart_version: int,
    restaurant_id: str,
    items: Iterable[Mapping[str, object]],
    total_amount: int,
    diet: DietEnum,
    allergens: Iterable[str],
    city: str,
    budget_max: int | None,
    delivery_address: str,
    delivery_lat: float,
    delivery_lng: float,
) -> str:
    """Compute a deterministic lowercase 64-char SHA-256 hex digest binding order state.

    Excludes volatile fields (confirmation_id, created_at, expires_at, current time,
    temporary request budget override, and ORM metadata). This digest detects drift
    and does not itself constitute user authorization or consent.
    """
    if isinstance(cart_version, bool) or not isinstance(cart_version, int) or cart_version < 0:
        raise ValueError("cart_version must be a non-negative integer.")
    if isinstance(total_amount, bool) or not isinstance(total_amount, int) or total_amount < 0:
        raise ValueError("total_amount must be a non-negative integer.")
    if budget_max is not None and (
        isinstance(budget_max, bool) or not isinstance(budget_max, int) or budget_max < 1
    ):
        raise ValueError("budget_max must be None or a positive integer.")

    norm_lat = _normalize_coord(delivery_lat, low=-90.0, high=90.0, name="delivery_lat")
    norm_lng = _normalize_coord(delivery_lng, low=-180.0, high=180.0, name="delivery_lng")

    normalized_items: list[dict[str, object]] = []
    for item in items:
        dish_id = str(item["dish_id"])
        qty = item["quantity"]
        unit_price = item["unit_price"]
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
            raise ValueError("item quantity must be a positive integer.")
        if isinstance(unit_price, bool) or not isinstance(unit_price, int) or unit_price < 1:
            raise ValueError("item unit_price must be a positive integer.")
        normalized_items.append(
            {
                "dish_id": dish_id,
                "quantity": qty,
                "unit_price": unit_price,
            }
        )
    normalized_items.sort(key=lambda entry: str(entry["dish_id"]))

    payload = {
        "user_id": str(user_id),
        "cart_id": str(cart_id),
        "cart_version": cart_version,
        "restaurant_id": str(restaurant_id),
        "items": normalized_items,
        "total_amount": total_amount,
        "profile": {
            "diet": diet.value,
            "allergens": sorted({str(code) for code in allergens}),
            "city": str(city),
            "budget_max": budget_max,
        },
        "delivery": {
            "address": str(delivery_address),
            "lat": norm_lat,
            "lng": norm_lng,
        },
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _resolve_delivery_address(
    profile: UserProfile, *, eta_source: EtaSourceEnum
) -> str:
    raw = profile.address_line
    if raw is not None:
        if not isinstance(raw, str) or "\x00" in raw:
            raise AppError(
                status_code=422,
                code="VALIDATION",
                message="Invalid delivery address.",
                details={"field": "address_line"},
            )
        stripped = raw.strip()
        if stripped:
            if len(stripped) > 255:
                raise AppError(
                    status_code=422,
                    code="VALIDATION",
                    message="Delivery address exceeds maximum length.",
                    details={"field": "address_line"},
                )
            return stripped

    suffix = "coordinates" if eta_source == EtaSourceEnum.USER_COORDINATES else "centroid"
    fallback = f"{profile.city} ({suffix})"
    if "\x00" in fallback or len(fallback) > 255:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Invalid delivery address fallback.",
            details={"field": "city"},
        )
    return fallback


async def _fetch_city_centroid(
    session: AsyncSession, city: str
) -> tuple[float, float] | None:
    """Compute deterministic arithmetic centroid across ALL restaurants in the given city.

    Casts float8 coordinates to PostgreSQL NUMERIC before AVG() so exact base-10
    summation is independent of physical heap scan order, converting to float once
    after aggregation.
    """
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


async def _resolve_delivery_and_eta(
    session: AsyncSession,
    *,
    profile: UserProfile,
    restaurant: Restaurant,
    max_prep_minutes: int,
) -> tuple[str, float, float, int, EtaSourceEnum, bool]:
    if (profile.lat is None) != (profile.lng is None):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="User delivery coordinates must include both lat and lng.",
            details={},
        )

    city_centroid: tuple[float, float] | None = None
    if profile.lat is None and profile.lng is None:
        city_centroid = await _fetch_city_centroid(session, str(profile.city))

    travel_minutes, eta_source, eta_is_estimated = resolve_restaurant_eta(
        restaurant_lat=float(restaurant.lat),
        restaurant_lng=float(restaurant.lng),
        user_lat=profile.lat,
        user_lng=profile.lng,
        city_centroid=city_centroid,
    )

    if eta_source == EtaSourceEnum.USER_COORDINATES:
        assert profile.lat is not None and profile.lng is not None
        norm_lat = _normalize_coord(profile.lat, low=-90.0, high=90.0, name="lat")
        norm_lng = _normalize_coord(profile.lng, low=-180.0, high=180.0, name="lng")
    else:
        assert city_centroid is not None
        norm_lat = _normalize_coord(city_centroid[0], low=-90.0, high=90.0, name="city_lat")
        norm_lng = _normalize_coord(city_centroid[1], low=-180.0, high=180.0, name="city_lng")

    delivery_address = _resolve_delivery_address(profile, eta_source=eta_source)
    return (
        delivery_address,
        norm_lat,
        norm_lng,
        max_prep_minutes + travel_minutes,
        eta_source,
        eta_is_estimated,
    )


async def _verify_user_and_lock_profile(
    session: AsyncSession, user_id: UUID
) -> tuple[UserProfile, set[str]]:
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

    allergen_codes = set(
        (
            await session.execute(
                select(UserAllergen.allergen_code)
                .where(UserAllergen.user_id == user_id)
                .order_by(UserAllergen.allergen_code.asc())
            )
        )
        .scalars()
        .all()
    )
    return profile, allergen_codes


async def preview_order(
    session: AsyncSession,
    user_id: UUID,
    payload: OrderPreviewRequest | None = None,
    *,
    now: datetime | None = None,
) -> OrderPreviewResponse:
    """Validate the active cart, refresh live prices, mint a PENDING confirmation, and return preview."""
    request_budget = _validate_optional_budget(None if payload is None else payload.budget)
    fixed_now = resolve_ist_now(now) if now is not None else None
    ttl_seconds = _validate_confirmation_ttl(get_settings().confirmation_ttl_seconds)

    try:
        async with session.begin():
            profile, user_allergens = await _verify_user_and_lock_profile(session, user_id)

            cart = (
                await session.execute(
                    select(Cart)
                    .where(Cart.user_id == user_id, Cart.status == _ACTIVE_CART_STATUS)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if cart is None or cart.restaurant_id is None:
                raise AppError(
                    status_code=422,
                    code="EMPTY_CART",
                    message="Cart is empty.",
                    details={},
                )

            # LEFT OUTER JOIN ensures no persisted cart item is ever silently dropped.
            item_rows = (
                await session.execute(
                    select(CartItem, Dish)
                    .outerjoin(Dish, CartItem.dish_id == Dish.id)
                    .where(CartItem.cart_id == cart.id)
                    .order_by(CartItem.dish_id.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
            if not item_rows:
                raise AppError(
                    status_code=422,
                    code="EMPTY_CART",
                    message="Cart is empty.",
                    details={},
                )

            restaurant = (
                await session.execute(
                    select(Restaurant)
                    .where(Restaurant.id == cart.restaurant_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if restaurant is None:
                raise RuntimeError("Active cart references a missing restaurant record.")

            validated_pairs: list[tuple[CartItem, Dish]] = []
            for cart_item, dish in item_rows:
                if dish is None:
                    raise RuntimeError("Cart item references a missing dish record.")
                if str(dish.restaurant_id) != str(cart.restaurant_id):
                    raise RuntimeError("Cart item restaurant does not match active cart restaurant.")
                qty = int(cart_item.quantity)
                if qty < 1 or qty > _MAX_ITEM_QUANTITY:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION",
                        message=f"Cart item quantity must be between 1 and {_MAX_ITEM_QUANTITY}.",
                        details={"dish_id": str(dish.id)},
                    )
                if int(dish.price) < 1:
                    raise RuntimeError("Catalog dish price must be positive.")
                validated_pairs.append((cart_item, dish))

            dish_ids = [str(dish.id) for _, dish in validated_pairs]
            allergens_by_dish: dict[str, list[str]] = defaultdict(list)
            for dish_id, allergen_code in (
                await session.execute(
                    select(DishAllergen.dish_id, DishAllergen.allergen_code)
                    .where(DishAllergen.dish_id.in_(dish_ids))
                    .order_by(DishAllergen.dish_id.asc(), DishAllergen.allergen_code.asc())
                )
            ).all():
                allergens_by_dish[str(dish_id)].append(str(allergen_code))

            effective_now = fixed_now if fixed_now is not None else resolve_ist_now(None)
            created_at = effective_now.astimezone(timezone.utc)
            expires_at = created_at + timedelta(seconds=ttl_seconds)

            if not is_restaurant_open(
                bool(restaurant.is_open), str(restaurant.open_hours), now=effective_now
            ):
                raise AppError(
                    status_code=409,
                    code="RESTAURANT_CLOSED",
                    message=f"{restaurant.id} is closed and cannot take orders.",
                    details={"restaurant_id": str(restaurant.id)},
                )

            for _, dish in validated_pairs:
                violations = evaluate_dish_violations(
                    dish_id=str(dish.id),
                    dish_veg_type=dish.veg_type,
                    dish_jain_friendly=bool(dish.jain_friendly),
                    dish_allergens=allergens_by_dish.get(str(dish.id), []),
                    diet=profile.diet,
                    user_allergens=user_allergens,
                )
                if violations:
                    first = violations[0]
                    raise AppError(
                        status_code=422,
                        code=first.code,
                        message=first.message,
                        details=first.details,
                    )

            price_changed = False
            for cart_item, dish in validated_pairs:
                live_price = int(dish.price)
                if int(cart_item.unit_price_snapshot) != live_price:
                    cart_item.unit_price_snapshot = live_price
                    cart_item.updated_at = func.clock_timestamp()
                    price_changed = True

            if price_changed:
                cart.version = Cart.version + 1
                cart.updated_at = func.clock_timestamp()
                await session.flush()
                await session.refresh(cart)

            cart_version = int(cart.version)
            total_amount = sum(int(ci.quantity) * int(dish.price) for ci, dish in validated_pairs)
            max_prep_minutes = max(int(dish.prep_minutes) for _, dish in validated_pairs)
            requires_second_confirmation = total_amount > _SECOND_CONFIRMATION_THRESHOLD

            (
                delivery_address,
                delivery_lat,
                delivery_lng,
                eta_minutes,
                eta_source,
                eta_is_estimated,
            ) = await _resolve_delivery_and_eta(
                session,
                profile=profile,
                restaurant=restaurant,
                max_prep_minutes=max_prep_minutes,
            )

            items_snapshot: list[dict[str, object]] = [
                {
                    "dish_id": str(dish.id),
                    "name": str(dish.name),
                    "quantity": int(ci.quantity),
                    "unit_price": int(dish.price),
                }
                for ci, dish in validated_pairs
            ]
            order_fingerprint = compute_order_fingerprint(
                user_id=user_id,
                cart_id=cart.id,
                cart_version=cart_version,
                restaurant_id=str(restaurant.id),
                items=items_snapshot,
                total_amount=total_amount,
                diet=profile.diet,
                allergens=user_allergens,
                city=str(profile.city),
                budget_max=profile.budget_max,
                delivery_address=delivery_address,
                delivery_lat=delivery_lat,
                delivery_lng=delivery_lng,
            )

            # Expire any prior PENDING confirmations for this user and cart atomically.
            await session.execute(
                update(OrderConfirmation)
                .where(
                    OrderConfirmation.cart_id == cart.id,
                    OrderConfirmation.user_id == user_id,
                    OrderConfirmation.status == ConfirmationStatusEnum.PENDING,
                )
                .values(status=ConfirmationStatusEnum.EXPIRED)
            )

            confirmation_id = uuid4()
            confirmation = OrderConfirmation(
                confirmation_id=confirmation_id,
                user_id=user_id,
                cart_id=cart.id,
                cart_version=cart_version,
                order_fingerprint=order_fingerprint,
                restaurant_id=str(restaurant.id),
                items_snapshot=items_snapshot,
                total_amount=total_amount,
                eta_minutes=eta_minutes,
                eta_source=eta_source,
                eta_is_estimated=eta_is_estimated,
                delivery_address=delivery_address,
                delivery_lat=delivery_lat,
                delivery_lng=delivery_lng,
                requires_second_confirmation=requires_second_confirmation,
                first_consented_at=None,
                second_consented_at=None,
                consent_channel=None,
                status=ConfirmationStatusEnum.PENDING,
                created_at=created_at,
                expires_at=expires_at,
                consumed_at=None,
                order_id=None,
            )
            session.add(confirmation)
            await session.flush()

            warnings = _compute_budget_warnings(
                total_amount,
                request_budget=request_budget,
                profile_budget=profile.budget_max,
            )
            return OrderPreviewResponse(
                confirmation_id=confirmation_id,
                order_fingerprint=order_fingerprint,
                consent_url=f"/orders/confirm/{confirmation_id}",
                expires_at=expires_at,
                expires_in_seconds=ttl_seconds,
                restaurant=OrderPreviewRestaurantOut(
                    id=str(restaurant.id),
                    name=str(restaurant.name),
                ),
                items=[
                    OrderPreviewItemOut(
                        dish_id=str(item["dish_id"]),
                        name=str(item["name"]),
                        quantity=int(item["quantity"]),  # type: ignore[arg-type]
                        unit_price=int(item["unit_price"]),  # type: ignore[arg-type]
                    )
                    for item in items_snapshot
                ],
                total_amount=total_amount,
                eta_minutes=eta_minutes,
                eta_source=eta_source,
                eta_is_estimated=eta_is_estimated,
                requires_second_confirmation=requires_second_confirmation,
                cart_version=cart_version,
                warnings=warnings,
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
