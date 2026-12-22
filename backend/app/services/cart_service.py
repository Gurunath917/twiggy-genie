"""Transactional cart service with profile-first row locking and deterministic safety guards.

Locking strategy (shared with PATCH /api/me):
All mutating cart operations begin with the same two steps per user:
1. user_profiles (SELECT ... FOR UPDATE, populate_existing=True) — common serialization
   point shared with PATCH /api/me so same-user mutations cannot observe stale dietary
   or allergen profiles and first-cart creation races serialize cleanly.
2. carts (active row SELECT ... FOR UPDATE, populate_existing=True) — serializes all
   cart mutations for the active cart before any item or confirmation operation runs.

After acquiring user_profiles and carts, operation-specific ordering differs:
- add_to_cart (same restaurant, existing cart): reads dish/restaurant/allergens (no
  lock), locks matching cart_items row (FOR UPDATE) to validate additive quantity,
  then bulk-expires PENDING order_confirmations (scoped to user_id and cart_id),
  writes cart_items, and increments carts.version.
- add_to_cart (confirmed restaurant switch): reads dish/restaurant/allergens (no
  lock), validates availability/diet/allergens, bulk-expires PENDING order_confirmations,
  deletes all cart_items for the cart, updates carts.restaurant_id, inserts the new
  item, and increments carts.version.
- add_to_cart (no active cart): reads dish/restaurant/allergens (no lock), validates
  availability/diet/allergens, inserts carts with ON CONFLICT DO NOTHING and re-selects
  carts FOR UPDATE, bulk-expires PENDING order_confirmations, inserts cart_items, and
  increments carts.version.
- update_cart_item (quantity=0): locks cart_items row (FOR UPDATE), bulk-expires
  PENDING order_confirmations, deletes the item, counts remaining items, resets
  carts.restaurant_id to NULL if empty, and increments carts.version.
- update_cart_item (quantity>0): locks cart_items row (FOR UPDATE), reads
  dish/restaurant/allergens (no lock), validates availability/diet/allergens; only if
  quantity changes does it bulk-expire PENDING order_confirmations, update cart_items,
  and increment carts.version.
- remove_cart_item: executes DELETE ... RETURNING on cart_items first, then
  bulk-expires PENDING order_confirmations, counts remaining items, resets
  carts.restaurant_id to NULL if empty, and increments carts.version.
- clear_cart: counts cart_items (returns early without writes when already empty and
  restaurant_id is NULL), then bulk-expires PENDING order_confirmations, deletes all
  cart_items, resets carts.restaurant_id to NULL, and increments carts.version.

Because every mutating path acquires user_profiles FOR UPDATE first (and carts
FOR UPDATE second), same-user cart and profile mutations serialize before entering
the operation-specific item/confirmation steps above. Future M4 transaction writers
must follow the same user_profiles -> carts entry ordering and must not acquire
cart_items or order_confirmations row locks before holding the owning user's
user_profiles and carts locks. Global deadlock freedom is not claimed across
arbitrary future multi-row writers.

Read-only get_cart() runs inside a REPEATABLE READ READ ONLY transaction so cart
version, restaurant availability, items, price snapshots, allergens, profile
restrictions, and budget warnings all reflect one coherent PostgreSQL MVCC snapshot
with no exclusive locks.

Availability clock: when no explicit test clock (now) is passed, the IST timestamp is
captured after mutation lock acquisition and immediately before availability validation,
then reused consistently for response serialization within that operation.

Residual stale-confirmation risk: confirm_switch is a boolean contract without a
cart_version precondition. Callers (future MCP/AI layers) must obtain explicit user
approval before issuing confirm_switch=True; M4 additionally binds final order placement
to cart_version and order_fingerprint.
"""

from collections import defaultdict
from datetime import datetime
import re
from uuid import UUID

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.models.cart import Cart, CartItem
from app.models.catalog import Dish, DishAllergen, Restaurant
from app.models.enums import ConfirmationStatusEnum
from app.models.order import OrderConfirmation
from app.models.user import User, UserAllergen, UserProfile
from app.schemas.cart import (
    CartItemAddRequest,
    CartItemOut,
    CartItemUpdateRequest,
    CartResponse,
    CartRestaurantOut,
    CartViolationOut,
    CartWarningOut,
)
from app.schemas.profile import PG_INT32_MAX
from app.services.availability import is_restaurant_open, resolve_ist_now
from app.services.compatibility import evaluate_dish_violations

_ACTIVE_CART_STATUS = "ACTIVE"
_MAX_ITEM_QUANTITY = 50
_DISH_ID_RE = re.compile(r"^D\d{4}$")


def _validate_path_dish_id(dish_id: str) -> None:
    if (
        not isinstance(dish_id, str)
        or "\x00" in dish_id
        or not _DISH_ID_RE.fullmatch(dish_id)
    ):
        raise AppError(
            status_code=404,
            code="DISH_NOT_FOUND",
            message="Dish not found.",
            details={},
        )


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


def _compute_budget_warnings(
    subtotal: int, *, request_budget: int | None, profile_budget: int | None
) -> list[CartWarningOut]:
    effective_budget = request_budget if request_budget is not None else profile_budget
    if effective_budget is not None and subtotal > effective_budget:
        return [
            CartWarningOut(
                code="BUDGET_WARNING",
                message=f"Cart subtotal ({subtotal}) exceeds effective budget ({effective_budget}).",
            )
        ]
    return []


def _empty_cart_response(version: int = 0) -> CartResponse:
    return CartResponse(
        restaurant=None,
        items=[],
        subtotal=0,
        warnings=[],
        version=version,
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


async def _lock_active_cart(session: AsyncSession, user_id: UUID) -> Cart | None:
    return (
        await session.execute(
            select(Cart)
            .where(Cart.user_id == user_id, Cart.status == _ACTIVE_CART_STATUS)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _ensure_locked_active_cart(
    session: AsyncSession, user_id: UUID, restaurant_id: str
) -> Cart:
    insert_stmt = (
        pg_insert(Cart)
        .values(
            user_id=user_id,
            restaurant_id=restaurant_id,
            status=_ACTIVE_CART_STATUS,
            version=0,
        )
        .on_conflict_do_nothing(
            index_elements=[Cart.user_id],
            index_where=text("status = 'ACTIVE'"),
        )
    )
    await session.execute(insert_stmt)
    cart = await _lock_active_cart(session, user_id)
    if cart is None:
        raise RuntimeError("Failed to create or lock active cart row.")
    return cart


async def _load_dish_with_restaurant_and_allergens(
    session: AsyncSession, dish_id: str
) -> tuple[Dish, Restaurant, list[str]]:
    row = (
        await session.execute(
            select(Dish, Restaurant)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(Dish.id == dish_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise AppError(
            status_code=404,
            code="DISH_NOT_FOUND",
            message="Dish not found.",
            details={"dish_id": dish_id},
        )
    dish, restaurant = row
    allergens = list(
        (
            await session.execute(
                select(DishAllergen.allergen_code)
                .where(DishAllergen.dish_id == dish_id)
                .order_by(DishAllergen.allergen_code.asc())
            )
        )
        .scalars()
        .all()
    )
    return dish, restaurant, allergens


async def _expire_pending_confirmations(
    session: AsyncSession, *, user_id: UUID, cart_id: UUID
) -> None:
    await session.execute(
        update(OrderConfirmation)
        .where(
            OrderConfirmation.cart_id == cart_id,
            OrderConfirmation.user_id == user_id,
            OrderConfirmation.status == ConfirmationStatusEnum.PENDING,
        )
        .values(status=ConfirmationStatusEnum.EXPIRED)
    )


async def _build_cart_response(
    session: AsyncSession,
    *,
    cart: Cart | None,
    profile: UserProfile,
    user_allergens: set[str],
    request_budget: int | None,
    effective_now: datetime,
) -> CartResponse:
    if cart is None:
        return _empty_cart_response(version=0)

    item_rows = (
        await session.execute(
            select(CartItem, Dish)
            .join(Dish, CartItem.dish_id == Dish.id)
            .where(CartItem.cart_id == cart.id)
            .order_by(CartItem.dish_id.asc())
            .execution_options(populate_existing=True)
        )
    ).all()

    if not item_rows:
        return _empty_cart_response(version=int(cart.version))

    rest_row = (
        await session.execute(
            select(
                Restaurant.id,
                Restaurant.name,
                Restaurant.is_open,
                Restaurant.open_hours,
            ).where(Restaurant.id == cart.restaurant_id)
        )
    ).one_or_none()

    restaurant_out: CartRestaurantOut | None = None
    if rest_row is not None:
        restaurant_out = CartRestaurantOut(
            id=str(rest_row.id),
            name=str(rest_row.name),
            is_open=is_restaurant_open(
                bool(rest_row.is_open), str(rest_row.open_hours), now=effective_now
            ),
        )

    dish_ids = [str(dish.id) for _, dish in item_rows]
    allergens_by_dish: dict[str, list[str]] = defaultdict(list)
    for dish_id, allergen_code in (
        await session.execute(
            select(DishAllergen.dish_id, DishAllergen.allergen_code)
            .where(DishAllergen.dish_id.in_(dish_ids))
            .order_by(DishAllergen.dish_id.asc(), DishAllergen.allergen_code.asc())
        )
    ).all():
        allergens_by_dish[str(dish_id)].append(str(allergen_code))

    items_out: list[CartItemOut] = []
    subtotal = 0
    for cart_item, dish in item_rows:
        did = str(dish.id)
        dish_allergens = allergens_by_dish.get(did, [])
        violations = [
            CartViolationOut(code=v.code, message=v.message, details=v.details)
            for v in evaluate_dish_violations(
                dish_id=did,
                dish_veg_type=dish.veg_type,
                dish_jain_friendly=bool(dish.jain_friendly),
                dish_allergens=dish_allergens,
                diet=profile.diet,
                user_allergens=user_allergens,
            )
        ]
        qty = int(cart_item.quantity)
        unit_price = int(cart_item.unit_price_snapshot)
        subtotal += qty * unit_price
        items_out.append(
            CartItemOut(
                dish_id=did,
                name=str(dish.name),
                quantity=qty,
                unit_price=unit_price,
                veg_type=dish.veg_type,
                allergens=dish_allergens,
                violations=violations,
            )
        )

    warnings = _compute_budget_warnings(
        subtotal, request_budget=request_budget, profile_budget=profile.budget_max
    )
    return CartResponse(
        restaurant=restaurant_out,
        items=items_out,
        subtotal=subtotal,
        warnings=warnings,
        version=int(cart.version),
    )


def _validate_dish_for_mutation(
    *,
    dish: Dish,
    restaurant: Restaurant,
    dish_allergens: list[str],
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

    violations = evaluate_dish_violations(
        dish_id=str(dish.id),
        dish_veg_type=dish.veg_type,
        dish_jain_friendly=bool(dish.jain_friendly),
        dish_allergens=dish_allergens,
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


def _handle_service_exception(exc: Exception) -> None:
    if is_db_connectivity_error(exc):
        raise AppError(
            status_code=503,
            code="DATABASE_UNAVAILABLE",
            message="Database connectivity check failed.",
            details={},
        ) from exc


async def get_cart(
    session: AsyncSession,
    user_id: UUID,
    *,
    budget: int | None = None,
    now: datetime | None = None,
) -> CartResponse:
    """Return the authenticated user's cart from a REPEATABLE READ READ ONLY MVCC snapshot."""
    validated_budget = _validate_optional_budget(budget)
    fixed_now = resolve_ist_now(now) if now is not None else None

    try:
        async with session.begin():
            await session.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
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
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if profile is None:
                raise RuntimeError("Authenticated user profile record is missing.")

            user_allergens = set(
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
            cart = (
                await session.execute(
                    select(Cart)
                    .where(Cart.user_id == user_id, Cart.status == _ACTIVE_CART_STATUS)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()

            effective_now = fixed_now if fixed_now is not None else resolve_ist_now(None)
            return await _build_cart_response(
                session,
                cart=cart,
                profile=profile,
                user_allergens=user_allergens,
                request_budget=validated_budget,
                effective_now=effective_now,
            )
    except AppError:
        raise
    except Exception as exc:
        _handle_service_exception(exc)
        raise


async def add_to_cart(
    session: AsyncSession,
    user_id: UUID,
    payload: CartItemAddRequest,
    *,
    now: datetime | None = None,
) -> CartResponse:
    """Add a dish (additive on duplicate dish_id) under profile-first row locking."""
    validated_budget = _validate_optional_budget(payload.budget)
    fixed_now = resolve_ist_now(now) if now is not None else None

    try:
        async with session.begin():
            profile, user_allergens = await _verify_user_and_lock_profile(session, user_id)
            cart = await _lock_active_cart(session, user_id)

            dish, restaurant, dish_allergens = (
                await _load_dish_with_restaurant_and_allergens(session, payload.dish_id)
            )

            switching = (
                cart is not None
                and cart.restaurant_id is not None
                and cart.restaurant_id != dish.restaurant_id
            )
            if switching and not payload.confirm_switch:
                raise AppError(
                    status_code=409,
                    code="CART_RESTAURANT_MISMATCH",
                    message="Cart already contains items from another restaurant.",
                    details={
                        "current_restaurant_id": str(cart.restaurant_id),  # type: ignore[union-attr]
                        "requested_restaurant_id": str(dish.restaurant_id),
                    },
                )

            effective_now = fixed_now if fixed_now is not None else resolve_ist_now(None)
            _validate_dish_for_mutation(
                dish=dish,
                restaurant=restaurant,
                dish_allergens=dish_allergens,
                profile=profile,
                user_allergens=user_allergens,
                effective_now=effective_now,
            )

            existing_item: CartItem | None = None
            if cart is not None and not switching:
                existing_item = (
                    await session.execute(
                        select(CartItem)
                        .where(CartItem.cart_id == cart.id, CartItem.dish_id == dish.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()

            if existing_item is not None:
                new_qty = int(existing_item.quantity) + int(payload.quantity)
                if new_qty > _MAX_ITEM_QUANTITY:
                    raise AppError(
                        status_code=422,
                        code="QUANTITY_LIMIT",
                        message=f"Quantity for dish {dish.id} cannot exceed {_MAX_ITEM_QUANTITY}.",
                        details={
                            "dish_id": str(dish.id),
                            "max_quantity": _MAX_ITEM_QUANTITY,
                            "requested_quantity": new_qty,
                        },
                    )
            else:
                new_qty = int(payload.quantity)

            if cart is None:
                cart = await _ensure_locked_active_cart(
                    session, user_id, str(dish.restaurant_id)
                )

            await _expire_pending_confirmations(
                session, user_id=user_id, cart_id=cart.id
            )

            if switching:
                await session.execute(
                    delete(CartItem).where(CartItem.cart_id == cart.id)
                )
                cart.restaurant_id = str(dish.restaurant_id)
                session.add(
                    CartItem(
                        cart_id=cart.id,
                        dish_id=str(dish.id),
                        quantity=new_qty,
                        unit_price_snapshot=int(dish.price),
                    )
                )
            elif existing_item is not None:
                existing_item.quantity = new_qty
                existing_item.updated_at = func.clock_timestamp()
            else:
                if cart.restaurant_id is None:
                    cart.restaurant_id = str(dish.restaurant_id)
                session.add(
                    CartItem(
                        cart_id=cart.id,
                        dish_id=str(dish.id),
                        quantity=new_qty,
                        unit_price_snapshot=int(dish.price),
                    )
                )

            cart.version = Cart.version + 1
            cart.updated_at = func.clock_timestamp()
            await session.flush()
            await session.refresh(cart)

            return await _build_cart_response(
                session,
                cart=cart,
                profile=profile,
                user_allergens=user_allergens,
                request_budget=validated_budget,
                effective_now=effective_now,
            )
    except AppError:
        raise
    except Exception as exc:
        _handle_service_exception(exc)
        raise


async def update_cart_item(
    session: AsyncSession,
    user_id: UUID,
    dish_id: str,
    payload: CartItemUpdateRequest,
    *,
    budget: int | None = None,
    now: datetime | None = None,
) -> CartResponse:
    """Replace an item's quantity (0 removes it; >0 revalidates availability, diet, and allergens)."""
    validated_budget = _validate_optional_budget(budget)
    fixed_now = resolve_ist_now(now) if now is not None else None
    _validate_path_dish_id(dish_id)

    try:
        async with session.begin():
            profile, user_allergens = await _verify_user_and_lock_profile(session, user_id)
            cart = await _lock_active_cart(session, user_id)
            if cart is None:
                raise AppError(
                    status_code=404,
                    code="DISH_NOT_FOUND",
                    message="Dish not found in cart.",
                    details={"dish_id": dish_id},
                )

            existing_item = (
                await session.execute(
                    select(CartItem)
                    .where(CartItem.cart_id == cart.id, CartItem.dish_id == dish_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if existing_item is None:
                raise AppError(
                    status_code=404,
                    code="DISH_NOT_FOUND",
                    message="Dish not found in cart.",
                    details={"dish_id": dish_id},
                )

            if payload.quantity == 0:
                await _expire_pending_confirmations(
                    session, user_id=user_id, cart_id=cart.id
                )
                await session.delete(existing_item)
                await session.flush()
                remaining = (
                    await session.execute(
                        select(func.count(CartItem.id)).where(
                            CartItem.cart_id == cart.id
                        )
                    )
                ).scalar_one()
                if remaining == 0:
                    cart.restaurant_id = None
                cart.version = Cart.version + 1
                cart.updated_at = func.clock_timestamp()
                await session.flush()
                await session.refresh(cart)
                effective_now = fixed_now if fixed_now is not None else resolve_ist_now(None)
            else:
                dish, restaurant, dish_allergens = (
                    await _load_dish_with_restaurant_and_allergens(session, dish_id)
                )
                effective_now = fixed_now if fixed_now is not None else resolve_ist_now(None)
                _validate_dish_for_mutation(
                    dish=dish,
                    restaurant=restaurant,
                    dish_allergens=dish_allergens,
                    profile=profile,
                    user_allergens=user_allergens,
                    effective_now=effective_now,
                )
                if payload.quantity != int(existing_item.quantity):
                    await _expire_pending_confirmations(
                        session, user_id=user_id, cart_id=cart.id
                    )
                    existing_item.quantity = int(payload.quantity)
                    existing_item.updated_at = func.clock_timestamp()
                    cart.version = Cart.version + 1
                    cart.updated_at = func.clock_timestamp()
                    await session.flush()
                    await session.refresh(cart)

            return await _build_cart_response(
                session,
                cart=cart,
                profile=profile,
                user_allergens=user_allergens,
                request_budget=validated_budget,
                effective_now=effective_now,
            )
    except AppError:
        raise
    except Exception as exc:
        _handle_service_exception(exc)
        raise


async def remove_cart_item(
    session: AsyncSession,
    user_id: UUID,
    dish_id: str,
) -> None:
    """Remove a single dish from the user's cart (allowed even if closed or incompatible)."""
    _validate_path_dish_id(dish_id)

    try:
        async with session.begin():
            await _verify_user_and_lock_profile(session, user_id)
            cart = await _lock_active_cart(session, user_id)
            if cart is None:
                raise AppError(
                    status_code=404,
                    code="DISH_NOT_FOUND",
                    message="Dish not found in cart.",
                    details={"dish_id": dish_id},
                )

            deleted_id = (
                await session.execute(
                    delete(CartItem)
                    .where(CartItem.cart_id == cart.id, CartItem.dish_id == dish_id)
                    .returning(CartItem.id)
                )
            ).scalar_one_or_none()
            if deleted_id is None:
                raise AppError(
                    status_code=404,
                    code="DISH_NOT_FOUND",
                    message="Dish not found in cart.",
                    details={"dish_id": dish_id},
                )

            await _expire_pending_confirmations(
                session, user_id=user_id, cart_id=cart.id
            )
            remaining = (
                await session.execute(
                    select(func.count(CartItem.id)).where(CartItem.cart_id == cart.id)
                )
            ).scalar_one()
            if remaining == 0:
                cart.restaurant_id = None
            cart.version = Cart.version + 1
            cart.updated_at = func.clock_timestamp()
            await session.flush()
    except AppError:
        raise
    except Exception as exc:
        _handle_service_exception(exc)
        raise


async def clear_cart(
    session: AsyncSession,
    user_id: UUID,
) -> None:
    """Idempotently clear the user's active cart, reset restaurant_id, and expire confirmations."""
    try:
        async with session.begin():
            await _verify_user_and_lock_profile(session, user_id)
            cart = await _lock_active_cart(session, user_id)
            if cart is None:
                return

            item_count = (
                await session.execute(
                    select(func.count(CartItem.id)).where(CartItem.cart_id == cart.id)
                )
            ).scalar_one()
            if item_count == 0 and cart.restaurant_id is None:
                return

            await _expire_pending_confirmations(
                session, user_id=user_id, cart_id=cart.id
            )
            await session.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
            cart.restaurant_id = None
            cart.version = Cart.version + 1
            cart.updated_at = func.clock_timestamp()
            await session.flush()
    except AppError:
        raise
    except Exception as exc:
        _handle_service_exception(exc)
        raise
