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

from sqlalchemy import Numeric, cast, delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.models.cart import Cart, CartItem
from app.models.catalog import Dish, DishAllergen, Restaurant
from app.models.enums import (
    ConfirmationStatusEnum,
    DietEnum,
    EtaSourceEnum,
    OrderStatusEnum,
)
from app.models.order import Order, OrderConfirmation, OrderEvent, OrderItem
from app.models.user import User, UserAllergen, UserProfile
from app.schemas.cart import CartWarningOut
from app.schemas.order import (
    OrderCancelRequest,
    OrderCancelResponse,
    OrderConsentRequest,
    OrderConsentResponse,
    OrderDetailResponse,
    OrderEventOut,
    OrderListResponse,
    OrderOut,
    OrderPlaceRequest,
    OrderPlaceResponse,
    OrderPreviewItemOut,
    OrderPreviewRequest,
    OrderPreviewResponse,
    OrderPreviewRestaurantOut,
)
from app.schemas.profile import PG_INT32_MAX
from app.services.availability import IST, is_restaurant_open, resolve_ist_now
from app.services.compatibility import evaluate_dish_violations
from app.services.eta import compute_delivery_eta_minutes, resolve_restaurant_eta

_ACTIVE_CART_STATUS = "ACTIVE"
_MAX_ITEM_QUANTITY = 50
_SECOND_CONFIRMATION_THRESHOLD = 2000
_REST_CONSENT_CHANNEL = "rest_consent"
_CHAT_CONSENT_CHANNEL = "chat_consent"
_ALLOWED_CONSENT_CHANNELS: frozenset[str] = frozenset(
    {_REST_CONSENT_CHANNEL, _CHAT_CONSENT_CHANNEL}
)
_SNAPSHOT_ITEM_KEYS: frozenset[str] = frozenset({"dish_id", "name", "quantity", "unit_price"})

# Centralized guarded state machine for order lifecycle transitions.
_ALLOWED_ORDER_TRANSITIONS: dict[OrderStatusEnum, frozenset[OrderStatusEnum]] = {
    OrderStatusEnum.PLACED: frozenset({OrderStatusEnum.ACCEPTED, OrderStatusEnum.CANCELLED}),
    OrderStatusEnum.ACCEPTED: frozenset({OrderStatusEnum.PREPARING, OrderStatusEnum.CANCELLED}),
    OrderStatusEnum.PREPARING: frozenset({OrderStatusEnum.OUT_FOR_DELIVERY}),
    OrderStatusEnum.OUT_FOR_DELIVERY: frozenset({OrderStatusEnum.DELIVERED}),
    OrderStatusEnum.DELIVERED: frozenset(),
    OrderStatusEnum.CANCELLED: frozenset(),
}

# Single-evaluation PostgreSQL clock_timestamp() CTE guarantees the expiry check
# and recorded timestamp share one authoritative wall-clock instant at write execution.
_CONSENT_STEP1_UPDATE_SQL = text(
    """
    WITH clk AS MATERIALIZED (SELECT clock_timestamp() AS ts)
    UPDATE order_confirmations
    SET first_consented_at = clk.ts,
        consent_channel = :channel
    FROM clk
    WHERE order_confirmations.confirmation_id = :cid
      AND order_confirmations.user_id = :uid
      AND order_confirmations.status = CAST(:pending_status AS confirmation_status_enum)
      AND order_confirmations.order_id IS NULL
      AND order_confirmations.consumed_at IS NULL
      AND order_confirmations.first_consented_at IS NULL
      AND order_confirmations.second_consented_at IS NULL
      AND order_confirmations.consent_channel IS NULL
      AND order_confirmations.total_amount >= 0
      AND order_confirmations.requires_second_confirmation = (order_confirmations.total_amount > :threshold)
      AND order_confirmations.created_at <= clk.ts
      AND order_confirmations.expires_at > clk.ts
    RETURNING order_confirmations.confirmation_id,
              order_confirmations.first_consented_at,
              order_confirmations.expires_at,
              clk.ts AS write_ts
    """
)

_CONSENT_STEP2_UPDATE_SQL = text(
    """
    WITH clk AS MATERIALIZED (SELECT clock_timestamp() AS ts)
    UPDATE order_confirmations
    SET second_consented_at = clk.ts
    FROM clk
    WHERE order_confirmations.confirmation_id = :cid
      AND order_confirmations.user_id = :uid
      AND order_confirmations.status = CAST(:pending_status AS confirmation_status_enum)
      AND order_confirmations.order_id IS NULL
      AND order_confirmations.consumed_at IS NULL
      AND order_confirmations.requires_second_confirmation IS TRUE
      AND order_confirmations.total_amount > :threshold
      AND order_confirmations.first_consented_at IS NOT NULL
      AND order_confirmations.second_consented_at IS NULL
      AND order_confirmations.consent_channel IN (:ch_rest, :ch_chat)
      AND order_confirmations.created_at <= order_confirmations.first_consented_at
      AND order_confirmations.first_consented_at < order_confirmations.expires_at
      AND order_confirmations.first_consented_at <= clk.ts
      AND order_confirmations.created_at <= clk.ts
      AND order_confirmations.expires_at > clk.ts
    RETURNING order_confirmations.confirmation_id,
              order_confirmations.second_consented_at,
              order_confirmations.expires_at,
              clk.ts AS write_ts
    """
)

_CLAIM_ORDER_CONFIRMATION_SQL = text(
    """
    WITH clk AS MATERIALIZED (SELECT clock_timestamp() AS ts)
    UPDATE order_confirmations
    SET status = CAST(:consumed_status AS confirmation_status_enum),
        consumed_at = clk.ts,
        order_id = :order_id
    FROM clk
    WHERE order_confirmations.confirmation_id = :cid
      AND order_confirmations.user_id = :uid
      AND order_confirmations.status = CAST(:pending_status AS confirmation_status_enum)
      AND order_confirmations.order_id IS NULL
      AND order_confirmations.consumed_at IS NULL
      AND order_confirmations.total_amount >= 0
      AND order_confirmations.requires_second_confirmation = (order_confirmations.total_amount > :threshold)
      AND order_confirmations.consent_channel IN (:ch_rest, :ch_chat)
      AND order_confirmations.first_consented_at IS NOT NULL
      AND order_confirmations.created_at <= order_confirmations.first_consented_at
      AND order_confirmations.first_consented_at < order_confirmations.expires_at
      AND order_confirmations.first_consented_at <= clk.ts
      AND (
          (
              order_confirmations.requires_second_confirmation IS FALSE
              AND order_confirmations.second_consented_at IS NULL
          )
          OR (
              order_confirmations.requires_second_confirmation IS TRUE
              AND order_confirmations.second_consented_at IS NOT NULL
              AND order_confirmations.second_consented_at >= order_confirmations.first_consented_at
              AND order_confirmations.second_consented_at < order_confirmations.expires_at
              AND order_confirmations.second_consented_at <= clk.ts
          )
      )
      AND order_confirmations.created_at <= clk.ts
      AND order_confirmations.expires_at > clk.ts
    RETURNING order_confirmations.confirmation_id,
              order_confirmations.consumed_at,
              order_confirmations.order_id,
              clk.ts AS claim_ts
    """
)


def _validate_monetary_int(value: object, *, name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"{name} must be an integer between {minimum} and {PG_INT32_MAX}.",
            details={"field": name},
        )
    if value < minimum or value > PG_INT32_MAX:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"{name} must be between {minimum} and {PG_INT32_MAX}.",
            details={"field": name},
        )
    return value


def _compute_validated_total(validated_pairs: list[tuple[CartItem, Dish]]) -> int:
    total = 0
    for cart_item, dish in validated_pairs:
        qty = _validate_monetary_int(int(cart_item.quantity), name="quantity", minimum=1)
        if qty > _MAX_ITEM_QUANTITY:
            raise AppError(
                status_code=422,
                code="VALIDATION",
                message=f"Cart item quantity must be between 1 and {_MAX_ITEM_QUANTITY}.",
                details={"dish_id": str(dish.id)},
            )
        price = _validate_monetary_int(dish.price, name="unit_price", minimum=1)
        line_total = _validate_monetary_int(qty * price, name="line_total", minimum=1)
        total = _validate_monetary_int(total + line_total, name="total_amount", minimum=1)
    return total


async def _fetch_db_clock_utc(session: AsyncSession) -> datetime:
    db_now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
    if not isinstance(db_now, datetime) or db_now.tzinfo is None:
        raise RuntimeError("Database clock_timestamp() must return a timezone-aware datetime.")
    return db_now.astimezone(timezone.utc)


def _invalid_confirmation(message: str = "Order confirmation is invalid.") -> AppError:
    return AppError(
        status_code=409,
        code="CONFIRMATION_INVALID",
        message=message,
        details={},
    )


def _validate_confirmation_structural_state(
    confirmation: OrderConfirmation,
    *,
    authoritative_now: datetime,
) -> None:
    """Validate structural invariants of a PENDING confirmation before expiry checks."""
    if confirmation.consumed_at is not None or confirmation.order_id is not None:
        raise _invalid_confirmation("Order confirmation has inconsistent consumption state.")
    total = confirmation.total_amount
    if isinstance(total, bool) or not isinstance(total, int) or total < 0 or total > PG_INT32_MAX:
        raise _invalid_confirmation("Order confirmation total is invalid.")
    expected_second = total > _SECOND_CONFIRMATION_THRESHOLD
    if not isinstance(confirmation.requires_second_confirmation, bool) or (
        confirmation.requires_second_confirmation != expected_second
    ):
        raise _invalid_confirmation("Order confirmation threshold flag is inconsistent.")
    if confirmation.created_at is None or confirmation.expires_at is None:
        raise _invalid_confirmation("Order confirmation lifetime is missing.")
    if confirmation.created_at > authoritative_now or confirmation.created_at >= confirmation.expires_at:
        raise _invalid_confirmation("Order confirmation lifetime is invalid.")


def _validate_consent_state(
    confirmation: OrderConfirmation,
    *,
    authoritative_now: datetime,
) -> None:
    """Centralized consent-state and temporal integrity validator (F-02)."""
    _validate_confirmation_structural_state(confirmation, authoritative_now=authoritative_now)

    created_at = confirmation.created_at
    expires_at = confirmation.expires_at
    first = confirmation.first_consented_at
    second = confirmation.second_consented_at
    channel = confirmation.consent_channel
    requires_second = bool(confirmation.requires_second_confirmation)

    if first is None:
        if channel is not None or second is not None:
            raise _invalid_confirmation("Order confirmation consent metadata is inconsistent.")
        return

    if not isinstance(channel, str) or channel not in _ALLOWED_CONSENT_CHANNELS:
        raise _invalid_confirmation("Order confirmation consent channel is invalid.")
    if first < created_at or first >= expires_at or first > authoritative_now:
        raise _invalid_confirmation("Order confirmation first consent timestamp is invalid.")

    if second is not None:
        if not requires_second:
            raise _invalid_confirmation("Second consent is invalid for this order total.")
        if second < first or second >= expires_at or second > authoritative_now:
            raise _invalid_confirmation("Order confirmation second consent timestamp is invalid.")


def _validate_confirmation_snapshot(
    confirmation: OrderConfirmation,
    *,
    validated_pairs: list[tuple[CartItem, Dish]],
    live_total: int,
    delivery_address: str,
    delivery_lat: float,
    delivery_lng: float,
) -> None:
    """Reconcile persisted confirmation snapshot against validated live cart and delivery data (F-04)."""
    snap = confirmation.items_snapshot
    if not isinstance(snap, list) or not snap:
        raise _invalid_confirmation("Order confirmation item snapshot is invalid.")

    snap_by_dish: dict[str, tuple[int, int]] = {}
    snap_total = 0
    for entry in snap:
        if not isinstance(entry, dict) or set(entry.keys()) != _SNAPSHOT_ITEM_KEYS:
            raise _invalid_confirmation("Order confirmation item snapshot entry is invalid.")
        dish_id = entry["dish_id"]
        name = entry["name"]
        qty = entry["quantity"]
        unit_price = entry["unit_price"]
        if not isinstance(dish_id, str) or not dish_id or dish_id in snap_by_dish:
            raise _invalid_confirmation("Order confirmation item snapshot dish IDs are invalid.")
        if not isinstance(name, str) or not name:
            raise _invalid_confirmation("Order confirmation item snapshot name is invalid.")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1 or qty > _MAX_ITEM_QUANTITY:
            raise _invalid_confirmation("Order confirmation item snapshot quantity is invalid.")
        if (
            isinstance(unit_price, bool)
            or not isinstance(unit_price, int)
            or unit_price < 1
            or unit_price > PG_INT32_MAX
        ):
            raise _invalid_confirmation("Order confirmation item snapshot price is invalid.")
        line_total = qty * unit_price
        if line_total > PG_INT32_MAX or snap_total + line_total > PG_INT32_MAX:
            raise _invalid_confirmation("Order confirmation item snapshot total exceeds range.")
        snap_total += line_total
        snap_by_dish[dish_id] = (qty, unit_price)

    live_by_dish = {
        str(dish.id): (int(ci.quantity), int(dish.price)) for ci, dish in validated_pairs
    }
    if (
        snap_by_dish != live_by_dish
        or snap_total != live_total
        or snap_total != int(confirmation.total_amount)
    ):
        raise _invalid_confirmation("Order confirmation item snapshot does not match live order.")

    if (
        confirmation.delivery_address != delivery_address
        or float(confirmation.delivery_lat) != delivery_lat
        or float(confirmation.delivery_lng) != delivery_lng
    ):
        raise _invalid_confirmation("Order confirmation delivery snapshot does not match live order.")


async def _classify_failed_confirmation_write(
    session: AsyncSession,
    *,
    user_id: UUID,
    confirmation_id: UUID,
    step: int | None,
) -> AppError:
    """Re-read authoritative DB state and clock_timestamp() to classify a 0-row guarded write."""
    conf = (
        await session.execute(
            select(OrderConfirmation)
            .where(
                OrderConfirmation.confirmation_id == confirmation_id,
                OrderConfirmation.user_id == user_id,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    fresh_now = await _fetch_db_clock_utc(session)
    if conf is None:
        return _invalid_confirmation()
    if conf.status == ConfirmationStatusEnum.CONSUMED:
        return AppError(
            status_code=409,
            code="CONFIRMATION_REPLAYED",
            message="Order confirmation has already been used.",
            details={},
        )
    if conf.status == ConfirmationStatusEnum.EXPIRED:
        return AppError(
            status_code=409,
            code="CONFIRMATION_EXPIRED",
            message="Order confirmation has expired.",
            details={},
        )
    if conf.status != ConfirmationStatusEnum.PENDING:
        return _invalid_confirmation()
    try:
        _validate_confirmation_structural_state(conf, authoritative_now=fresh_now)
    except AppError as exc:
        return exc
    if conf.expires_at <= fresh_now:
        return AppError(
            status_code=409,
            code="CONFIRMATION_EXPIRED",
            message="Order confirmation has expired.",
            details={},
        )
    try:
        _validate_consent_state(conf, authoritative_now=fresh_now)
    except AppError as exc:
        return exc

    if step == 1 and conf.first_consented_at is not None:
        return AppError(
            status_code=409,
            code="CONSENT_ALREADY_RECORDED",
            message="Step 1 consent has already been recorded.",
            details={"step": 1},
        )
    if step == 2:
        if not conf.requires_second_confirmation:
            return AppError(
                status_code=422,
                code="VALIDATION",
                message="Step 2 consent is not applicable for this order.",
                details={"step": 2},
            )
        if conf.first_consented_at is None:
            return AppError(
                status_code=422,
                code="VALIDATION",
                message="Step 1 consent must be recorded before step 2.",
                details={"step": 2},
            )
        if conf.second_consented_at is not None:
            return AppError(
                status_code=409,
                code="CONSENT_ALREADY_RECORDED",
                message="Step 2 consent has already been recorded.",
                details={"step": 2},
            )
    if step is None:
        if conf.first_consented_at is None:
            return AppError(
                status_code=409,
                code="CONSENT_REQUIRED",
                message="Explicit user consent is required before placing an order.",
                details={},
            )
        if conf.requires_second_confirmation and conf.second_consented_at is None:
            return AppError(
                status_code=409,
                code="SECOND_CONSENT_REQUIRED",
                message="Second explicit user consent is required for orders over 2000.",
                details={},
            )
    return _invalid_confirmation()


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
    try:
        full_eta_minutes = compute_delivery_eta_minutes(travel_minutes, [max_prep_minutes])
    except ValueError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Dish preparation time is missing or invalid.",
            details={},
        ) from exc
    return (
        delivery_address,
        norm_lat,
        norm_lng,
        full_eta_minutes,
        eta_source,
        eta_is_estimated,
    )


async def _verify_user_exists(session: AsyncSession, user_id: UUID) -> None:
    user = (
        await session.execute(
            select(User.id)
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


def _order_to_out(order: Order) -> OrderOut:
    return OrderOut(
        id=order.id,
        status=order.status,
        restaurant_id=str(order.restaurant_id),
        total_amount=int(order.total_amount),
        eta_minutes=int(order.eta_minutes),
        eta_source=order.eta_source,
        eta_is_estimated=bool(order.eta_is_estimated),
        placed_at=order.placed_at,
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


async def _load_validated_cart_items_and_restaurant(
    session: AsyncSession,
    cart: Cart,
) -> tuple[Restaurant, list[tuple[CartItem, Dish]], dict[str, list[str]]]:
    """Load restaurant, cart items (LEFT OUTER JOIN dishes), and dish allergens."""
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
        _validate_monetary_int(dish.price, name="unit_price", minimum=1)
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

    return restaurant, validated_pairs, allergens_by_dish


def _revalidate_restaurant_and_dishes(
    *,
    restaurant: Restaurant,
    validated_pairs: list[tuple[CartItem, Dish]],
    allergens_by_dish: dict[str, list[str]],
    profile: UserProfile,
    user_allergens: set[str],
    effective_now: datetime,
) -> None:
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


async def _lock_and_validate_confirmation_base(
    session: AsyncSession,
    *,
    user_id: UUID,
    confirmation_id: UUID,
    fixed_availability_now: datetime | None,
) -> tuple[UserProfile, set[str], Cart | None, OrderConfirmation, datetime, datetime]:
    """Acquire locks in canonical order and validate confirmation ownership, status, and lifetime.

    Authoritative lifetime checks always use PostgreSQL clock_timestamp() captured after
    lock acquisition. fixed_availability_now simulates IST restaurant open-hours only.
    """
    profile, user_allergens = await _verify_user_and_lock_profile(session, user_id)

    cart = (
        await session.execute(
            select(Cart)
            .where(Cart.user_id == user_id, Cart.status == _ACTIVE_CART_STATUS)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    confirmation = (
        await session.execute(
            select(OrderConfirmation)
            .where(
                OrderConfirmation.confirmation_id == confirmation_id,
                OrderConfirmation.user_id == user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if confirmation is None:
        raise _invalid_confirmation()

    if confirmation.status == ConfirmationStatusEnum.CONSUMED:
        raise AppError(
            status_code=409,
            code="CONFIRMATION_REPLAYED",
            message="Order confirmation has already been used.",
            details={},
        )
    if confirmation.status == ConfirmationStatusEnum.EXPIRED:
        raise AppError(
            status_code=409,
            code="CONFIRMATION_EXPIRED",
            message="Order confirmation has expired.",
            details={},
        )
    if confirmation.status != ConfirmationStatusEnum.PENDING:
        raise _invalid_confirmation()

    db_now = await _fetch_db_clock_utc(session)
    _validate_confirmation_structural_state(confirmation, authoritative_now=db_now)
    if confirmation.expires_at <= db_now:
        raise AppError(
            status_code=409,
            code="CONFIRMATION_EXPIRED",
            message="Order confirmation has expired.",
            details={},
        )
    _validate_consent_state(confirmation, authoritative_now=db_now)

    availability_now = (
        fixed_availability_now if fixed_availability_now is not None else db_now.astimezone(IST)
    )
    return profile, user_allergens, cart, confirmation, availability_now, db_now


async def _revalidate_live_confirmation_state(
    session: AsyncSession,
    *,
    user_id: UUID,
    profile: UserProfile,
    user_allergens: set[str],
    cart: Cart | None,
    confirmation: OrderConfirmation,
    effective_now: datetime,
) -> tuple[Cart, Restaurant, list[tuple[CartItem, Dish]], int, str, float, float, int, EtaSourceEnum, bool]:
    """Verify cart identity/version and recompute live fingerprint, delivery, ETA, and guardrails."""
    if (
        cart is None
        or cart.id != confirmation.cart_id
        or cart.restaurant_id is None
        or str(cart.restaurant_id) != str(confirmation.restaurant_id)
        or int(cart.version) != int(confirmation.cart_version)
    ):
        raise AppError(
            status_code=409,
            code="CART_CHANGED",
            message="Cart has changed since preview; please preview again.",
            details={},
        )

    try:
        restaurant, validated_pairs, allergens_by_dish = (
            await _load_validated_cart_items_and_restaurant(session, cart)
        )
    except AppError as exc:
        if exc.code == "EMPTY_CART":
            raise AppError(
                status_code=409,
                code="CART_CHANGED",
                message="Cart has changed since preview; please preview again.",
                details={},
            ) from exc
        raise

    live_total = _compute_validated_total(validated_pairs)
    try:
        max_prep_minutes = compute_delivery_eta_minutes(
            0, [dish.prep_minutes for _, dish in validated_pairs]
        )
    except ValueError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Dish preparation time is missing or invalid.",
            details={},
        ) from exc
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
    live_fingerprint = compute_order_fingerprint(
        user_id=user_id,
        cart_id=cart.id,
        cart_version=int(cart.version),
        restaurant_id=str(restaurant.id),
        items=items_snapshot,
        total_amount=live_total,
        diet=profile.diet,
        allergens=user_allergens,
        city=str(profile.city),
        budget_max=profile.budget_max,
        delivery_address=delivery_address,
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
    )

    if (
        live_total != int(confirmation.total_amount)
        or live_fingerprint != confirmation.order_fingerprint
    ):
        raise AppError(
            status_code=409,
            code="CONFIRMATION_STALE",
            message="Order details have changed since preview; please preview again.",
            details={},
        )

    _revalidate_restaurant_and_dishes(
        restaurant=restaurant,
        validated_pairs=validated_pairs,
        allergens_by_dish=allergens_by_dish,
        profile=profile,
        user_allergens=user_allergens,
        effective_now=effective_now,
    )

    return (
        cart,
        restaurant,
        validated_pairs,
        live_total,
        delivery_address,
        delivery_lat,
        delivery_lng,
        eta_minutes,
        eta_source,
        eta_is_estimated,
    )


async def record_consent(
    session: AsyncSession,
    user_id: UUID,
    confirmation_id: UUID,
    payload: OrderConsentRequest,
    *,
    consent_channel: str = _REST_CONSENT_CHANNEL,
    now: datetime | None = None,
) -> OrderConsentResponse:
    """Record explicit step-1 or step-2 user consent on an active PENDING confirmation.

    now, when supplied for tests, controls simulated IST restaurant availability only;
    confirmation lifetime and consent timestamps always use PostgreSQL clock_timestamp().
    """
    if consent_channel not in _ALLOWED_CONSENT_CHANNELS:
        raise ValueError("Unsupported consent channel.")
    fixed_availability_now = resolve_ist_now(now) if now is not None else None
    try:
        async with session.begin():
            (
                profile,
                user_allergens,
                cart,
                confirmation,
                availability_now,
                _db_now,
            ) = await _lock_and_validate_confirmation_base(
                session,
                user_id=user_id,
                confirmation_id=confirmation_id,
                fixed_availability_now=fixed_availability_now,
            )

            if (
                payload.order_fingerprint != confirmation.order_fingerprint
                or payload.total_amount != int(confirmation.total_amount)
            ):
                raise _invalid_confirmation("Confirmation fingerprint or total amount does not match.")

            requires_second = bool(confirmation.requires_second_confirmation)
            if payload.step == 1:
                if confirmation.first_consented_at is not None:
                    raise AppError(
                        status_code=409,
                        code="CONSENT_ALREADY_RECORDED",
                        message="Step 1 consent has already been recorded.",
                        details={"step": 1},
                    )
            elif payload.step == 2:
                if not requires_second:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION",
                        message="Step 2 consent is not applicable for this order.",
                        details={"step": 2},
                    )
                if confirmation.first_consented_at is None:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION",
                        message="Step 1 consent must be recorded before step 2.",
                        details={"step": 2},
                    )
                if confirmation.second_consented_at is not None:
                    raise AppError(
                        status_code=409,
                        code="CONSENT_ALREADY_RECORDED",
                        message="Step 2 consent has already been recorded.",
                        details={"step": 2},
                    )
            else:
                raise AppError(
                    status_code=422,
                    code="VALIDATION",
                    message="Consent step must be 1 or 2.",
                    details={"step": payload.step},
                )

            await _revalidate_live_confirmation_state(
                session,
                user_id=user_id,
                profile=profile,
                user_allergens=user_allergens,
                cart=cart,
                confirmation=confirmation,
                effective_now=availability_now,
            )

            if payload.step == 1:
                write_result = await session.execute(
                    _CONSENT_STEP1_UPDATE_SQL,
                    {
                        "cid": confirmation.confirmation_id,
                        "uid": user_id,
                        "pending_status": ConfirmationStatusEnum.PENDING.value,
                        "channel": consent_channel,
                        "threshold": _SECOND_CONFIRMATION_THRESHOLD,
                    },
                )
                ready_to_place = not requires_second
            else:
                write_result = await session.execute(
                    _CONSENT_STEP2_UPDATE_SQL,
                    {
                        "cid": confirmation.confirmation_id,
                        "uid": user_id,
                        "pending_status": ConfirmationStatusEnum.PENDING.value,
                        "ch_rest": _REST_CONSENT_CHANNEL,
                        "ch_chat": _CHAT_CONSENT_CHANNEL,
                        "threshold": _SECOND_CONFIRMATION_THRESHOLD,
                    },
                )
                ready_to_place = True

            if write_result.first() is None:
                raise await _classify_failed_confirmation_write(
                    session,
                    user_id=user_id,
                    confirmation_id=confirmation.confirmation_id,
                    step=payload.step,
                )

            return OrderConsentResponse(
                confirmation_id=confirmation.confirmation_id,
                step=payload.step,
                consented=True,
                requires_second_confirmation=requires_second,
                ready_to_place=ready_to_place,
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


async def place_order(
    session: AsyncSession,
    user_id: UUID,
    payload: OrderPlaceRequest,
    *,
    now: datetime | None = None,
) -> OrderPlaceResponse:
    """Atomically claim a consented confirmation, persist order snapshots, and reset cart.

    now, when supplied for tests, controls simulated IST restaurant availability only;
    expiry checks, claim validation, consumed_at, and placed_at always use PostgreSQL
    clock_timestamp().
    """
    fixed_availability_now = resolve_ist_now(now) if now is not None else None
    try:
        async with session.begin():
            (
                profile,
                user_allergens,
                cart,
                confirmation,
                availability_now,
                _db_now,
            ) = await _lock_and_validate_confirmation_base(
                session,
                user_id=user_id,
                confirmation_id=payload.confirmation_id,
                fixed_availability_now=fixed_availability_now,
            )

            (
                locked_cart,
                restaurant,
                validated_pairs,
                live_total,
                delivery_address,
                delivery_lat,
                delivery_lng,
                eta_minutes,
                eta_source,
                eta_is_estimated,
            ) = await _revalidate_live_confirmation_state(
                session,
                user_id=user_id,
                profile=profile,
                user_allergens=user_allergens,
                cart=cart,
                confirmation=confirmation,
                effective_now=availability_now,
            )

            _validate_confirmation_snapshot(
                confirmation,
                validated_pairs=validated_pairs,
                live_total=live_total,
                delivery_address=delivery_address,
                delivery_lat=delivery_lat,
                delivery_lng=delivery_lng,
            )

            requires_second = bool(confirmation.requires_second_confirmation)
            if confirmation.first_consented_at is None:
                raise AppError(
                    status_code=409,
                    code="CONSENT_REQUIRED",
                    message="Explicit user consent is required before placing an order.",
                    details={},
                )
            if requires_second and confirmation.second_consented_at is None:
                raise AppError(
                    status_code=409,
                    code="SECOND_CONSENT_REQUIRED",
                    message="Second explicit user consent is required for orders over 2000.",
                    details={},
                )

            order_ts = await _fetch_db_clock_utc(session)
            order_id = uuid4()
            order = Order(
                id=order_id,
                user_id=user_id,
                restaurant_id=str(restaurant.id),
                confirmation_id=confirmation.confirmation_id,
                status=OrderStatusEnum.PLACED,
                total_amount=live_total,
                eta_minutes=eta_minutes,
                eta_source=eta_source,
                eta_is_estimated=eta_is_estimated,
                delivery_address=delivery_address,
                delivery_lat=delivery_lat,
                delivery_lng=delivery_lng,
                placed_at=order_ts,
                updated_at=order_ts,
            )
            session.add(order)
            await session.flush()

            session.add_all(
                [
                    OrderItem(
                        order_id=order_id,
                        dish_id=str(dish.id),
                        dish_name=str(dish.name),
                        quantity=int(ci.quantity),
                        unit_price=int(dish.price),
                    )
                    for ci, dish in validated_pairs
                ]
            )
            session.add(
                OrderEvent(
                    order_id=order_id,
                    from_status=None,
                    to_status=OrderStatusEnum.PLACED,
                    note=None,
                    occurred_at=order_ts,
                )
            )
            await session.flush()

            claim_result = await session.execute(
                _CLAIM_ORDER_CONFIRMATION_SQL,
                {
                    "cid": confirmation.confirmation_id,
                    "uid": user_id,
                    "order_id": order_id,
                    "pending_status": ConfirmationStatusEnum.PENDING.value,
                    "consumed_status": ConfirmationStatusEnum.CONSUMED.value,
                    "ch_rest": _REST_CONSENT_CHANNEL,
                    "ch_chat": _CHAT_CONSENT_CHANNEL,
                    "threshold": _SECOND_CONFIRMATION_THRESHOLD,
                },
            )
            if claim_result.first() is None:
                raise await _classify_failed_confirmation_write(
                    session,
                    user_id=user_id,
                    confirmation_id=confirmation.confirmation_id,
                    step=None,
                )

            # Expire any remaining PENDING confirmations for this user and cart.
            await session.execute(
                update(OrderConfirmation)
                .where(
                    OrderConfirmation.cart_id == locked_cart.id,
                    OrderConfirmation.user_id == user_id,
                    OrderConfirmation.status == ConfirmationStatusEnum.PENDING,
                    OrderConfirmation.confirmation_id != confirmation.confirmation_id,
                )
                .values(status=ConfirmationStatusEnum.EXPIRED)
            )

            await session.execute(delete(CartItem).where(CartItem.cart_id == locked_cart.id))
            locked_cart.restaurant_id = None
            locked_cart.version = Cart.version + 1
            locked_cart.updated_at = func.clock_timestamp()
            await session.flush()

            return OrderPlaceResponse(
                order=OrderOut(
                    id=order_id,
                    status=OrderStatusEnum.PLACED,
                    restaurant_id=str(restaurant.id),
                    total_amount=live_total,
                    eta_minutes=eta_minutes,
                    eta_source=eta_source,
                    eta_is_estimated=eta_is_estimated,
                    placed_at=order_ts,
                )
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


async def list_orders(
    session: AsyncSession,
    user_id: UUID,
) -> OrderListResponse:
    """Return all orders owned by the authenticated user ordered newest-first."""
    try:
        async with session.begin():
            await _verify_user_exists(session, user_id)
            orders = (
                await session.execute(
                    select(Order)
                    .where(Order.user_id == user_id)
                    .order_by(Order.placed_at.desc(), Order.id.desc())
                    .execution_options(populate_existing=True)
                )
            ).scalars().all()
            return OrderListResponse(orders=[_order_to_out(order) for order in orders])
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


async def get_order_detail(
    session: AsyncSession,
    user_id: UUID,
    order_id: UUID,
) -> OrderDetailResponse:
    """Return an owned order and its chronological event timeline from one SQL snapshot."""
    try:
        async with session.begin():
            await _verify_user_exists(session, user_id)
            rows = (
                await session.execute(
                    select(Order, OrderEvent)
                    .outerjoin(OrderEvent, OrderEvent.order_id == Order.id)
                    .where(Order.id == order_id, Order.user_id == user_id)
                    .order_by(OrderEvent.occurred_at.asc(), OrderEvent.id.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
            if not rows:
                raise AppError(
                    status_code=404,
                    code="ORDER_NOT_FOUND",
                    message="Order not found.",
                    details={},
                )
            order = rows[0][0]
            events = [
                OrderEventOut(
                    from_status=event.from_status,
                    to_status=event.to_status,
                    occurred_at=event.occurred_at,
                )
                for _, event in rows
                if event is not None
            ]
            return OrderDetailResponse(order=_order_to_out(order), events=events)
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


def _validate_transition_note(note: object) -> str | None:
    if note is None:
        return None
    if not isinstance(note, str):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Order transition note must be a string.",
            details={"field": "reason"},
        )
    if "\x00" in note:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Order transition note cannot contain NUL characters.",
            details={"field": "reason"},
        )
    if len(note) > 255:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Order transition note exceeds maximum length of 255 characters.",
            details={"field": "reason"},
        )
    return note


async def transition_order_status(
    session: AsyncSession,
    order_id: UUID,
    to_status: OrderStatusEnum,
    *,
    note: str | None = None,
    expected_user_id: UUID | None = None,
    skip_locked: bool = False,
    expected_from_status: OrderStatusEnum | None = None,
    min_elapsed_seconds: int | None = None,
    now: datetime | None = None,
) -> OrderOut | None:
    """Internal guarded state-machine transition persisting status, updated_at, and OrderEvent.

    Restricted to trusted backend workflows; never expose directly as a public user endpoint.
    When ``skip_locked=True``, returns ``None`` cleanly if the row is locked, missing,
    no longer in ``expected_from_status``, or has not yet reached ``min_elapsed_seconds``.
    """
    if not isinstance(to_status, OrderStatusEnum):
        raise AppError(
            status_code=409,
            code="INVALID_STATE_TRANSITION",
            message="Unsupported order status transition.",
            details={},
        )
    validated_note = _validate_transition_note(note)
    fixed_now: datetime | None = None
    if now is not None:
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware.")
        fixed_now = now.astimezone(timezone.utc)

    try:
        async with session.begin():
            if expected_user_id is not None:
                await _verify_user_exists(session, expected_user_id)

            stmt = select(Order).where(Order.id == order_id)
            if expected_user_id is not None:
                stmt = stmt.where(Order.user_id == expected_user_id)
            order = (
                await session.execute(
                    stmt.with_for_update(skip_locked=skip_locked).execution_options(
                        populate_existing=True
                    )
                )
            ).scalar_one_or_none()
            if order is None:
                if skip_locked:
                    return None
                raise AppError(
                    status_code=404,
                    code="ORDER_NOT_FOUND",
                    message="Order not found.",
                    details={},
                )

            current_status = order.status
            if expected_from_status is not None and current_status != expected_from_status:
                if skip_locked:
                    return None
                raise AppError(
                    status_code=409,
                    code="INVALID_STATE_TRANSITION",
                    message=f"Cannot transition order from {current_status.value} to {to_status.value}.",
                    details={
                        "from_status": current_status.value,
                        "to_status": to_status.value,
                    },
                )
            allowed_targets = _ALLOWED_ORDER_TRANSITIONS.get(current_status, frozenset())
            if to_status not in allowed_targets:
                if skip_locked:
                    return None
                raise AppError(
                    status_code=409,
                    code="INVALID_STATE_TRANSITION",
                    message=f"Cannot transition order from {current_status.value} to {to_status.value}.",
                    details={
                        "from_status": current_status.value,
                        "to_status": to_status.value,
                    },
                )

            effective_now = fixed_now if fixed_now is not None else await _fetch_db_clock_utc(session)
            if min_elapsed_seconds is not None:
                placed_at = order.placed_at
                if placed_at.tzinfo is None:
                    placed_at = placed_at.replace(tzinfo=timezone.utc)
                if (effective_now - placed_at).total_seconds() < min_elapsed_seconds:
                    return None

            last_occurred_at = (
                await session.execute(
                    select(func.max(OrderEvent.occurred_at)).where(OrderEvent.order_id == order.id)
                )
            ).scalar_one()
            transition_ts = (
                last_occurred_at
                if last_occurred_at is not None and effective_now < last_occurred_at
                else effective_now
            )

            upd_result = await session.execute(
                update(Order)
                .where(Order.id == order.id, Order.status == current_status)
                .values(status=to_status, updated_at=transition_ts)
            )
            if upd_result.rowcount != 1:
                if skip_locked:
                    return None
                raise AppError(
                    status_code=409,
                    code="INVALID_STATE_TRANSITION",
                    message="Order status changed concurrently.",
                    details={},
                )

            session.add(
                OrderEvent(
                    order_id=order.id,
                    from_status=current_status,
                    to_status=to_status,
                    note=validated_note,
                    occurred_at=transition_ts,
                )
            )
            await session.flush()
            await session.refresh(order)
            return _order_to_out(order)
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


async def cancel_order(
    session: AsyncSession,
    user_id: UUID,
    order_id: UUID,
    payload: OrderCancelRequest | None = None,
) -> OrderCancelResponse:
    """Cancel an owned order if it is in PLACED or ACCEPTED status."""
    reason = None if payload is None else payload.reason
    order_out = await transition_order_status(
        session,
        order_id,
        OrderStatusEnum.CANCELLED,
        note=reason,
        expected_user_id=user_id,
    )
    return OrderCancelResponse(order=order_out)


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

            restaurant, validated_pairs, allergens_by_dish = (
                await _load_validated_cart_items_and_restaurant(session, cart)
            )

            created_at = await _fetch_db_clock_utc(session)
            expires_at = created_at + timedelta(seconds=ttl_seconds)
            availability_now = fixed_now if fixed_now is not None else created_at.astimezone(IST)

            _revalidate_restaurant_and_dishes(
                restaurant=restaurant,
                validated_pairs=validated_pairs,
                allergens_by_dish=allergens_by_dish,
                profile=profile,
                user_allergens=user_allergens,
                effective_now=availability_now,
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
            total_amount = _compute_validated_total(validated_pairs)
            try:
                max_prep_minutes = compute_delivery_eta_minutes(
                    0, [dish.prep_minutes for _, dish in validated_pairs]
                )
            except ValueError as exc:
                raise AppError(
                    status_code=422,
                    code="VALIDATION",
                    message="Dish preparation time is missing or invalid.",
                    details={},
                ) from exc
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
