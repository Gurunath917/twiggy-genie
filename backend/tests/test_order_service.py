import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import random
import socket
import sys
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg
from pydantic import ValidationError
from sqlalchemy import delete, event, exists, func, select, text, update
from sqlalchemy.dialects.postgresql import asyncpg as sa_asyncpg
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
RAW_DATASET_DIR = PROJECT_ROOT / "data" / "raw" / "twiggy_genie_v1"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.errors import AppError  # noqa: E402
from app.models import (  # noqa: E402
    Allergen,
    Cart,
    CartItem,
    ConfirmationStatusEnum,
    DietEnum,
    Dish,
    DishAllergen,
    EtaSourceEnum,
    Order,
    OrderConfirmation,
    OrderEvent,
    OrderItem,
    Restaurant,
    User,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from app.schemas.cart import CartItemAddRequest  # noqa: E402
from app.schemas.order import (  # noqa: E402
    OrderPreviewItemOut,
    OrderPreviewRequest,
    OrderPreviewResponse,
    OrderPreviewRestaurantOut,
)
from app.schemas.profile import PG_INT32_MAX, ProfileUpdateRequest  # noqa: E402
from app.services.availability import IST  # noqa: E402
from app.services.cart_service import add_to_cart  # noqa: E402
from app.services.order_service import (  # noqa: E402
    _fetch_city_centroid,
    compute_order_fingerprint,
    preview_order,
)
from app.services.profile_service import update_user_profile  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

_OPEN_DAY_IST = datetime(2026, 6, 15, 19, 30, tzinfo=IST)
_EARLY_MORNING_IST = datetime(2026, 6, 15, 5, 0, tzinfo=IST)


class _InjectedPreviewError(RuntimeError):
    """Sentinel exception for deterministic mid-transaction preview rollback tests."""


def _first_sql_keyword(statement: str) -> str:
    stripped = statement.lstrip()
    return stripped.split(None, 1)[0].upper() if stripped else ""


async def _verify_connected_test_db(conn_or_session) -> None:
    """Guard immune to python -O ensuring connections target the disposable test DB."""
    db_name = (await conn_or_session.execute(text("SELECT current_database()"))).scalar_one()
    if db_name != APPROVED_TEST_DB:
        raise RuntimeError(
            f"Unsafe target database: {db_name!r}; expected {APPROVED_TEST_DB!r}."
        )


async def _hold_event(
    sig: asyncio.Event, gate: asyncio.Event, *, timeout: float = 5.0
) -> None:
    sig.set()
    await asyncio.wait_for(gate.wait(), timeout=timeout)


async def _cleanup_tasks(
    *tasks: asyncio.Task[object], gates: tuple[asyncio.Event, ...] = ()
) -> None:
    for gate in gates:
        gate.set()
    unfinished = [t for t in tasks if not t.done()]
    for task in unfinished:
        task.cancel()
    if unfinished:
        await asyncio.gather(*unfinished, return_exceptions=True)


def _attach_pid_listener(engine, pids: list[int]) -> None:
    """Capture actual asyncpg backend PID on checkout without starting any SQL transaction."""

    def _on_checkout(dbapi_conn, _conn_record, _conn_proxy) -> None:
        driver_conn = getattr(dbapi_conn, "driver_connection", None)
        if driver_conn is not None and hasattr(driver_conn, "get_server_pid"):
            pid = int(driver_conn.get_server_pid())
            if not pids or pids[-1] != pid:
                pids.append(pid)

    event.listen(engine.sync_engine, "checkout", _on_checkout)


async def _wait_for_specific_blocking_pair(
    observer_engine,
    *,
    waiter_pids: list[int],
    holder_pids: list[int],
    timeout_seconds: float = 5.0,
) -> dict[str, object]:
    """Poll pg_locks/pg_stat_activity until the exact waiter PID is blocked by the exact holder PID."""
    stmt = text(
        "SELECT a.pid, a.datname, pg_blocking_pids(a.pid) AS blockers, l.locktype "
        "FROM pg_stat_activity a "
        "JOIN pg_locks l ON l.pid = a.pid "
        "WHERE a.datname = current_database() "
        "AND a.pid = :waiter_pid "
        "AND NOT l.granted "
        "AND :holder_pid = ANY(pg_blocking_pids(a.pid))"
    )
    async with asyncio.timeout(timeout_seconds):
        while True:
            if waiter_pids and holder_pids:
                waiter_pid = waiter_pids[-1]
                holder_pid = holder_pids[-1]
                async with observer_engine.connect() as conn:
                    row = (
                        await conn.execute(
                            stmt,
                            {"waiter_pid": waiter_pid, "holder_pid": holder_pid},
                        )
                    ).first()
                if row is not None and str(row.datname) == APPROVED_TEST_DB:
                    return {
                        "db": str(row.datname),
                        "waiter_pid": int(row.pid),
                        "holder_pid": holder_pid,
                        "blockers": [int(p) for p in row.blockers],
                        "locktype": str(row.locktype),
                    }
            await asyncio.sleep(0.02)


class _FailAfterConfirmationInsertFlush:
    """Session proxy that verifies the new OrderConfirmation INSERT flushed before raising."""

    def __init__(
        self,
        inner: AsyncSession,
        *,
        cart_id: UUID,
        orig_conf_id: UUID,
        exc: Exception,
    ) -> None:
        self._inner = inner
        self._cart_id = cart_id
        self._orig_conf_id = orig_conf_id
        self._exc = exc
        self.fired = False
        self.new_conf_id: UUID | None = None
        self.in_tx_state: dict[str, object] = {}

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def flush(self, objects=None) -> None:
        await self._inner.flush(objects)
        if self.fired:
            return
        confs = (
            await self._inner.execute(
                select(OrderConfirmation)
                .where(OrderConfirmation.cart_id == self._cart_id)
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        new_confs = [c for c in confs if c.confirmation_id != self._orig_conf_id]
        if not new_confs:
            return
        new_conf = new_confs[0]
        orig_conf = next(c for c in confs if c.confirmation_id == self._orig_conf_id)
        cart_row = (
            await self._inner.execute(
                select(Cart)
                .where(Cart.id == self._cart_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        item_rows = (
            await self._inner.execute(
                select(CartItem)
                .where(CartItem.cart_id == self._cart_id)
                .order_by(CartItem.dish_id.asc())
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        self.new_conf_id = new_conf.confirmation_id
        self.in_tx_state = {
            "conf_count": len(confs),
            "orig_status": orig_conf.status,
            "new_status": new_conf.status,
            "cart_version": int(cart_row.version),
            "items": [
                (str(i.dish_id), int(i.quantity), int(i.unit_price_snapshot))
                for i in item_rows
            ],
        }
        self.fired = True
        raise self._exc


class _PauseAfterStatementSession:
    """Minimal AsyncSession proxy pausing deterministically after a matching SQL statement."""

    def __init__(self, inner: AsyncSession, *, trigger, on_hit) -> None:
        self._inner = inner
        self._trigger = trigger
        self._on_hit = on_hit
        self._fired = False

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def execute(self, statement, *args, **kwargs):
        result = await self._inner.execute(statement, *args, **kwargs)
        if not self._fired and self._trigger(statement):
            self._fired = True
            await self._on_hit()
        return result


class _FailAfterStatementSession:
    """Minimal AsyncSession proxy raising a sentinel right after matching DML executes."""

    def __init__(self, inner: AsyncSession, *, trigger, exc: Exception) -> None:
        self._inner = inner
        self._trigger = trigger
        self._exc = exc
        self._fired = False

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def execute(self, statement, *args, **kwargs):
        result = await self._inner.execute(statement, *args, **kwargs)
        if not self._fired and self._trigger(statement):
            self._fired = True
            raise self._exc
        return result


class TestOrderUnits(unittest.TestCase):
    """Pure unit tests (no DB) for preview schemas and canonical order fingerprinting."""

    def test_01_preview_schemas_and_allowlists(self) -> None:
        self.assertIsNone(OrderPreviewRequest().budget)
        self.assertIsNone(OrderPreviewRequest(budget=None).budget)
        self.assertEqual(OrderPreviewRequest(budget=1).budget, 1)
        self.assertEqual(OrderPreviewRequest(budget=PG_INT32_MAX).budget, PG_INT32_MAX)

        for bad in (
            {"budget": True},
            {"budget": False},
            {"budget": 0},
            {"budget": -10},
            {"budget": 500.0},
            {"budget": "500"},
            {"budget": PG_INT32_MAX + 1},
            {"budget": 500, "total_amount": 1},
            {"budget": 500, "unit_price": 1},
            {"extra": 1},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad!r}"):
                OrderPreviewRequest(**bad)  # type: ignore[arg-type]

        self.assertEqual(
            set(OrderPreviewResponse.model_fields.keys()),
            {
                "confirmation_id",
                "order_fingerprint",
                "consent_url",
                "expires_at",
                "expires_in_seconds",
                "restaurant",
                "items",
                "total_amount",
                "eta_minutes",
                "eta_source",
                "eta_is_estimated",
                "requires_second_confirmation",
                "cart_version",
                "warnings",
            },
        )
        self.assertEqual(set(OrderPreviewRestaurantOut.model_fields.keys()), {"id", "name"})
        self.assertEqual(
            set(OrderPreviewItemOut.model_fields.keys()),
            {"dish_id", "name", "quantity", "unit_price"},
        )

    def test_02_fingerprint_determinism_sensitivity_and_exclusions(self) -> None:
        # Independent fixed canonical JSON reference vector (F-04)
        ref_uid = UUID("11111111-1111-4111-8111-111111111111")
        ref_cid = UUID("22222222-2222-4222-8222-222222222222")
        expected_canonical = (
            '{"cart_id":"22222222-2222-4222-8222-222222222222",'
            '"cart_version":3,'
            '"delivery":{"address":"12 MG Road","lat":12.9716,"lng":77.5946},'
            '"items":[{"dish_id":"D0001","quantity":2,"unit_price":343},'
            '{"dish_id":"D0013","quantity":1,"unit_price":286}],'
            '"profile":{"allergens":["dairy","peanut"],"budget_max":500,"city":"Bengaluru","diet":"veg"},'
            '"restaurant_id":"R001",'
            '"total_amount":972,'
            '"user_id":"11111111-1111-4111-8111-111111111111"}'
        )
        expected_ref_digest = hashlib.sha256(expected_canonical.encode("utf-8")).hexdigest()
        ref_inputs: dict[str, object] = {
            "user_id": ref_uid,
            "cart_id": ref_cid,
            "cart_version": 3,
            "restaurant_id": "R001",
            "items": [
                {"dish_id": "D0013", "quantity": 1, "unit_price": 286},
                {"dish_id": "D0001", "quantity": 2, "unit_price": 343},
            ],
            "total_amount": 2 * 343 + 1 * 286,
            "diet": DietEnum.VEG,
            "allergens": ["peanut", "dairy", "peanut"],
            "city": "Bengaluru",
            "budget_max": 500,
            "delivery_address": "12 MG Road",
            "delivery_lat": 12.9716,
            "delivery_lng": 77.5946,
        }
        actual_ref_digest = compute_order_fingerprint(**ref_inputs)  # type: ignore[arg-type]
        self.assertEqual(actual_ref_digest, expected_ref_digest)
        print(f"F-04 canonical reference sha256={expected_ref_digest} matched={actual_ref_digest == expected_ref_digest}")

        uid = uuid4()
        cid = uuid4()
        base: dict[str, object] = {
            "user_id": uid,
            "cart_id": cid,
            "cart_version": 3,
            "restaurant_id": "R001",
            "items": [
                {"dish_id": "D0013", "quantity": 1, "unit_price": 286},
                {"dish_id": "D0001", "quantity": 2, "unit_price": 343},
            ],
            "total_amount": 972,
            "diet": DietEnum.VEG,
            "allergens": ["peanut", "dairy"],
            "city": "Bengaluru",
            "budget_max": 500,
            "delivery_address": "12 MG Road",
            "delivery_lat": 12.9716,
            "delivery_lng": 77.5946,
        }
        fp_base = compute_order_fingerprint(**base)  # type: ignore[arg-type]
        self.assertEqual(len(fp_base), 64)
        self.assertEqual(fp_base, fp_base.lower())
        self.assertTrue(all(ch in "0123456789abcdef" for ch in fp_base))

        # Item ordering, allergen ordering/duplication, and -0.0 normalization yield identical digest
        alt = dict(base)
        alt["items"] = [
            {"dish_id": "D0001", "quantity": 2, "unit_price": 343},
            {"dish_id": "D0013", "quantity": 1, "unit_price": 286},
        ]
        alt["allergens"] = ["dairy", "peanut", "dairy"]
        self.assertEqual(compute_order_fingerprint(**alt), fp_base)  # type: ignore[arg-type]

        zero_pos = dict(base, delivery_lat=0.0, delivery_lng=0.0)
        zero_neg = dict(base, delivery_lat=-0.0, delivery_lng=-0.0)
        self.assertEqual(
            compute_order_fingerprint(**zero_pos),  # type: ignore[arg-type]
            compute_order_fingerprint(**zero_neg),  # type: ignore[arg-type]
        )

        # Every bound field must alter the digest
        mutations: list[tuple[str, object]] = [
            ("user_id", uuid4()),
            ("cart_id", uuid4()),
            ("cart_version", 4),
            ("restaurant_id", "R002"),
            ("items", [{"dish_id": "D0001", "quantity": 3, "unit_price": 343}, {"dish_id": "D0013", "quantity": 1, "unit_price": 286}]),
            ("items", [{"dish_id": "D0001", "quantity": 2, "unit_price": 344}, {"dish_id": "D0013", "quantity": 1, "unit_price": 286}]),
            ("items", [{"dish_id": "D0002", "quantity": 2, "unit_price": 343}, {"dish_id": "D0013", "quantity": 1, "unit_price": 286}]),
            ("total_amount", 973),
            ("diet", DietEnum.JAIN),
            ("allergens", ["peanut"]),
            ("city", "Pune"),
            ("budget_max", 600),
            ("budget_max", None),
            ("delivery_address", "99 Indiranagar"),
            ("delivery_lat", 12.9717),
            ("delivery_lng", 77.5947),
        ]
        for key, new_val in mutations:
            mutated = dict(base, **{key: new_val})
            self.assertNotEqual(
                compute_order_fingerprint(**mutated),  # type: ignore[arg-type]
                fp_base,
                f"Fingerprint did not change when {key} mutated to {new_val!r}",
            )

        # Invalid coordinate/type inputs rejected
        for bad_kw in (
            {"delivery_lat": float("nan")},
            {"delivery_lng": float("inf")},
            {"delivery_lat": 91.0},
            {"cart_version": True},
            {"total_amount": -1},
            {"budget_max": 0},
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad_kw!r}"):
                compute_order_fingerprint(**dict(base, **bad_kw))  # type: ignore[arg-type]


class TestOrderServiceIntegration(unittest.TestCase):
    """M4 Part A transactional order preview integration, rollback, and concurrency tests."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_database_url = os.environ.get("DATABASE_URL")
        cls._seeded = False
        try:
            cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
            os.environ["DATABASE_URL"] = cls.test_url
            get_settings.cache_clear()
            asyncio.run(db_session.reset_db_state_async())
            asyncio.run(cls._seed_disposable_db())
        except Exception:
            try:
                if getattr(cls, "_seeded", False):
                    asyncio.run(cls._cleanup_all_test_data())
            finally:
                cls._restore_env()
            raise

    @classmethod
    def _restore_env(cls) -> None:
        try:
            prev_url = getattr(cls, "_prev_database_url", None)
            if prev_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = prev_url
        finally:
            get_settings.cache_clear()
            asyncio.run(db_session.reset_db_state_async())

    @classmethod
    async def _seed_disposable_db(cls) -> None:
        validated_url = validate_test_database_url(cls.test_url)
        dataset = validate_dataset(RAW_DATASET_DIR, enforce_baseline=True)
        eng = create_async_engine(validated_url)
        sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                async with s.begin():
                    await _verify_connected_test_db(s)
                    await seed_catalog(s, dataset)
                    # Disjoint synthetic restaurant/dishes for prep, price, egg, and threshold tests
                    s.add(
                        Restaurant(
                            id="R950",
                            name="Synthetic Order Test Kitchen",
                            city="Bengaluru",
                            cuisine="South Indian",
                            description="Synthetic restaurant for M4 Part A order preview tests.",
                            rating=4.5,
                            price_band=2,
                            is_open=True,
                            open_hours="06:00-23:00",
                            lat=12.97,
                            lng=77.59,
                        )
                    )
                    s.add_all(
                        [
                            Dish(
                                id="D9950",
                                restaurant_id="R950",
                                name="Order Veg Control",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=1,
                                price=150,
                                prep_minutes=12,
                                rating=4.2,
                            ),
                            Dish(
                                id="D9951",
                                restaurant_id="R950",
                                name="Order High Prep Peanut",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=2,
                                price=250,
                                prep_minutes=28,
                                rating=4.4,
                            ),
                            Dish(
                                id="D9952",
                                restaurant_id="R950",
                                name="Order Veg Explicit Egg",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=1,
                                price=200,
                                prep_minutes=15,
                                rating=4.1,
                            ),
                            Dish(
                                id="D9953",
                                restaurant_id="R950",
                                name="Order Untagged Egg",
                                veg_type=VegTypeEnum.EGG,
                                jain_friendly=False,
                                spice_level=2,
                                price=180,
                                prep_minutes=10,
                                rating=4.0,
                            ),
                        ]
                    )
                    await s.flush()
                    s.add_all(
                        [
                            DishAllergen(dish_id="D9951", allergen_code="peanut"),
                            DishAllergen(dish_id="D9952", allergen_code="egg"),
                        ]
                    )
                cls._seeded = True
        finally:
            await eng.dispose()

    @classmethod
    async def _cleanup_all_test_data(cls) -> None:
        validated_url = validate_test_database_url(cls.test_url)
        eng = create_async_engine(validated_url)
        try:
            async with eng.begin() as conn:
                await _verify_connected_test_db(conn)
                await conn.execute(delete(OrderEvent))
                await conn.execute(delete(OrderItem))
                await conn.execute(update(OrderConfirmation).values(order_id=None))
                await conn.execute(delete(Order))
                await conn.execute(delete(OrderConfirmation))
                await conn.execute(delete(CartItem))
                await conn.execute(delete(Cart))
                await conn.execute(delete(UserAllergen))
                await conn.execute(delete(UserProfile))
                await conn.execute(delete(User))
                await conn.execute(delete(DishAllergen))
                await conn.execute(delete(Dish))
                await conn.execute(delete(Restaurant))
                referenced = exists(
                    select(1).where(UserAllergen.allergen_code == Allergen.code)
                )
                await conn.execute(delete(Allergen).where(~referenced))
        finally:
            await eng.dispose()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            if getattr(cls, "_seeded", False):
                asyncio.run(cls._cleanup_all_test_data())
        finally:
            cls._restore_env()

    def tearDown(self) -> None:
        asyncio.run(self._clean_user_order_and_cart_rows())

    async def _clean_user_order_and_cart_rows(self) -> None:
        validated_url = validate_test_database_url(self.test_url)
        eng = create_async_engine(validated_url)
        try:
            async with eng.begin() as conn:
                await _verify_connected_test_db(conn)
                await conn.execute(delete(OrderEvent))
                await conn.execute(delete(OrderItem))
                await conn.execute(update(OrderConfirmation).values(order_id=None))
                await conn.execute(delete(Order))
                await conn.execute(delete(OrderConfirmation))
                await conn.execute(delete(CartItem))
                await conn.execute(delete(Cart))
                await conn.execute(delete(UserAllergen))
                await conn.execute(delete(UserProfile))
                await conn.execute(delete(User))
        finally:
            await eng.dispose()

    async def _create_user(
        self,
        sf: async_sessionmaker[AsyncSession],
        *,
        diet: DietEnum = DietEnum.NONVEG,
        allergens: list[str] | None = None,
        city: str = "Bengaluru",
        budget_max: int | None = 1000,
        address_line: str | None = None,
        lat: float | None = None,
        lng: float | None = None,
    ) -> UUID:
        uid = uuid4()
        async with sf() as s:
            async with s.begin():
                await _verify_connected_test_db(s)
                s.add(
                    User(
                        id=uid,
                        username=f"ord_u_{uid.hex[:12]}",
                        password_hash="synthetic-argon2id-placeholder-hash",
                    )
                )
                s.add(
                    UserProfile(
                        user_id=uid,
                        diet=diet,
                        city=city,
                        budget_max=budget_max,
                        address_line=address_line,
                        lat=lat,
                        lng=lng,
                    )
                )
                await s.flush()
                for code in allergens or []:
                    s.add(UserAllergen(user_id=uid, allergen_code=code))
        return uid

    async def _snapshot_state(
        self, sf: async_sessionmaker[AsyncSession], user_id: UUID
    ) -> dict[str, object]:
        async with sf() as s:
            async with s.begin():
                carts = (
                    await s.execute(select(Cart).where(Cart.user_id == user_id))
                ).scalars().all()
                orders = (
                    await s.execute(select(Order).where(Order.user_id == user_id))
                ).scalars().all()
                confs = (
                    await s.execute(
                        select(OrderConfirmation)
                        .where(OrderConfirmation.user_id == user_id)
                        .order_by(OrderConfirmation.created_at.asc())
                    )
                ).scalars().all()
                items: list[tuple[str, int, int]] = []
                if carts:
                    item_rows = (
                        await s.execute(
                            select(CartItem)
                            .where(CartItem.cart_id == carts[0].id)
                            .order_by(CartItem.dish_id.asc())
                        )
                    ).scalars().all()
                    items = [
                        (str(i.dish_id), int(i.quantity), int(i.unit_price_snapshot))
                        for i in item_rows
                    ]
                return {
                    "carts": carts,
                    "items": items,
                    "orders": orders,
                    "confs": confs,
                }

    def test_01_missing_user_empty_carts_version_9_and_bad_ttl(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # Missing user -> 401 UNAUTHENTICATED
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await preview_order(s, uuid4(), now=_OPEN_DAY_IST)
                self.assertEqual(ctx.exception.status_code, 401)
                self.assertEqual(ctx.exception.code, "UNAUTHENTICATED")

                # No active cart -> 422 EMPTY_CART
                u_none = await self._create_user(sf)
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await preview_order(s, u_none, now=_OPEN_DAY_IST)
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "EMPTY_CART")

                # Existing empty ACTIVE cart at version=9 -> 422 EMPTY_CART (version preserved)
                u_v9 = await self._create_user(sf)
                async with sf() as s:
                    async with s.begin():
                        await _verify_connected_test_db(s)
                        s.add(Cart(user_id=u_v9, restaurant_id=None, status="ACTIVE", version=9))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await preview_order(s, u_v9, now=_OPEN_DAY_IST)
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "EMPTY_CART")
                snap_v9 = await self._snapshot_state(sf, u_v9)
                self.assertEqual(int(snap_v9["carts"][0].version), 9)  # type: ignore[index]
                self.assertEqual(snap_v9["confs"], [])

                # Non-null restaurant_id with zero items -> 422 EMPTY_CART
                u_zero = await self._create_user(sf)
                async with sf() as s:
                    async with s.begin():
                        await _verify_connected_test_db(s)
                        s.add(Cart(user_id=u_zero, restaurant_id="R001", status="ACTIVE", version=4))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await preview_order(s, u_zero, now=_OPEN_DAY_IST)
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "EMPTY_CART")

                # Invalid confirmation_ttl_seconds rejected cleanly without modifying config.py
                for bad_ttl in (0, -5, True, "300"):
                    fake_settings = get_settings().model_copy(
                        update={"confirmation_ttl_seconds": bad_ttl}
                    )
                    with patch("app.services.order_service.get_settings", return_value=fake_settings):
                        async with sf() as s:
                            with self.assertRaises(RuntimeError):
                                await preview_order(s, u_v9, now=_OPEN_DAY_IST)
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_02_single_multi_item_eta_delivery_and_no_order_or_consent(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # 1. Single-item R001/D0001 with Bengaluru city centroid fallback (actual ETA = 27 + 10 = 37)
                u_cen = await self._create_user(
                    sf, diet=DietEnum.VEG, city="Bengaluru", budget_max=1000, address_line=None, lat=None, lng=None
                )
                async with sf() as s:
                    await add_to_cart(s, u_cen, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p1 = await preview_order(s, u_cen, now=_OPEN_DAY_IST)

                self.assertEqual(p1.restaurant.id, "R001")
                self.assertEqual(p1.restaurant.name, "Chaat Hub 1")
                self.assertEqual(p1.total_amount, 343)
                self.assertEqual(p1.eta_minutes, 37)
                self.assertEqual(p1.eta_source, EtaSourceEnum.CITY_CENTROID)
                self.assertTrue(p1.eta_is_estimated)
                self.assertFalse(p1.requires_second_confirmation)
                self.assertEqual(p1.cart_version, 1)
                self.assertEqual(p1.expires_in_seconds, 300)
                self.assertEqual(p1.consent_url, f"/orders/confirm/{p1.confirmation_id}")
                self.assertEqual(
                    p1.expires_at,
                    _OPEN_DAY_IST.astimezone(timezone.utc) + timedelta(seconds=300),
                )
                self.assertEqual(p1.warnings, [])
                # Verify internal persistence, no orders, no consent, exact fingerprint
                s1 = await self._snapshot_state(sf, u_cen)
                self.assertEqual(s1["orders"], [])
                self.assertEqual(len(s1["items"]), 1)  # type: ignore[arg-type]
                conf1: OrderConfirmation = s1["confs"][0]  # type: ignore[index]
                self.assertEqual(conf1.status, ConfirmationStatusEnum.PENDING)
                self.assertEqual(conf1.delivery_address, "Bengaluru (centroid)")
                self.assertIsNone(conf1.first_consented_at)
                self.assertIsNone(conf1.second_consented_at)
                self.assertIsNone(conf1.consent_channel)
                self.assertIsNone(conf1.consumed_at)
                self.assertIsNone(conf1.order_id)
                # Independently compute exact mathematical Bengaluru centroid via Decimal arithmetic
                # over raw dataset JSON + synthetic R950 fixture (F-04 / F-06)
                raw_rests = json.loads((RAW_DATASET_DIR / "restaurants.json").read_text(encoding="utf-8"))
                blr_coords = [
                    (Decimal(str(r["lat"])), Decimal(str(r["lng"])))
                    for r in raw_rests
                    if r["city"] == "Bengaluru"
                ]
                blr_coords.append((Decimal("12.97"), Decimal("77.59")))  # Synthetic R950 seeded by _seed_disposable_db
                expected_blr_lat = float(sum(lat for lat, _ in blr_coords) / Decimal(len(blr_coords)))
                expected_blr_lng = float(sum(lng for _, lng in blr_coords) / Decimal(len(blr_coords)))
                actual_blr_lat = float(conf1.delivery_lat)
                actual_blr_lng = float(conf1.delivery_lng)
                self.assertEqual(actual_blr_lat, expected_blr_lat)
                self.assertEqual(actual_blr_lng, expected_blr_lng)
                expected_fp = compute_order_fingerprint(
                    user_id=u_cen,
                    cart_id=s1["carts"][0].id,  # type: ignore[index]
                    cart_version=1,
                    restaurant_id="R001",
                    items=[{"dish_id": "D0001", "quantity": 1, "unit_price": 343}],
                    total_amount=343,
                    diet=DietEnum.VEG,
                    allergens=[],
                    city="Bengaluru",
                    budget_max=1000,
                    delivery_address="Bengaluru (centroid)",
                    delivery_lat=expected_blr_lat,
                    delivery_lng=expected_blr_lng,
                )
                self.assertEqual(p1.order_fingerprint, expected_fp)
                print(
                    f"M4A R001/D0001 centroid ETA evidence: eta={p1.eta_minutes} "
                    f"source={p1.eta_source.value} est={p1.eta_is_estimated} addr={conf1.delivery_address!r}"
                )

                # 2. Multi-item on R950 with exact user coordinates + stripped address_line
                # D9950 qty 3 (prep 12, ₹150) + D9951 qty 2 (prep 28, ₹250) -> total 950, ETA = max(12,28) + 5 = 33
                u_coord = await self._create_user(
                    sf,
                    diet=DietEnum.NONVEG,
                    city="Bengaluru",
                    budget_max=2000,
                    address_line="  42 Indiranagar  ",
                    lat=12.97,
                    lng=77.59,
                )
                async with sf() as s:
                    await add_to_cart(s, u_coord, CartItemAddRequest(dish_id="D9950", quantity=3), now=_OPEN_DAY_IST)
                    await add_to_cart(s, u_coord, CartItemAddRequest(dish_id="D9951", quantity=2), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p2 = await preview_order(s, u_coord, now=_OPEN_DAY_IST)
                self.assertEqual(p2.total_amount, 950)
                self.assertEqual(p2.eta_minutes, 33)
                self.assertEqual(p2.eta_source, EtaSourceEnum.USER_COORDINATES)
                self.assertFalse(p2.eta_is_estimated)
                s2 = await self._snapshot_state(sf, u_coord)
                self.assertEqual(s2["confs"][0].delivery_address, "42 Indiranagar")  # type: ignore[index]

                # Blank address_line with user coordinates falls back to "<city> (coordinates)"
                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(
                        update(UserProfile).where(UserProfile.user_id == u_coord).values(address_line="   ")
                    )
                async with sf() as s:
                    p2_blank = await preview_order(s, u_coord, now=_OPEN_DAY_IST)
                s2b = await self._snapshot_state(sf, u_coord)
                latest_conf = next(c for c in s2b["confs"] if c.confirmation_id == p2_blank.confirmation_id)  # type: ignore[attr-defined]
                self.assertEqual(latest_conf.delivery_address, "Bengaluru (coordinates)")

                # Half-paired coords, invalid/non-finite coords, and missing city centroid -> 422 VALIDATION
                for label, upd_vals in (
                    ("half_pair", {"lat": 12.97, "lng": None}),
                    ("nan_lat", {"lat": float("nan"), "lng": 77.59}),
                    ("oob_lat", {"lat": 95.0, "lng": 77.59}),
                    ("missing_centroid", {"city": "NoSuchCity", "lat": None, "lng": None}),
                ):
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(
                            update(UserProfile).where(UserProfile.user_id == u_coord).values(**upd_vals)
                        )
                    async with sf() as s:
                        with self.assertRaises(AppError, msg=label) as ctx:
                            await preview_order(s, u_coord, now=_OPEN_DAY_IST)
                    self.assertEqual(ctx.exception.status_code, 422, label)
                    self.assertEqual(ctx.exception.code, "VALIDATION", label)
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_03_live_price_refresh_version_and_superseded_confirmations(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                u1 = await self._create_user(sf, diet=DietEnum.NONVEG, budget_max=5000)
                u2 = await self._create_user(sf, diet=DietEnum.NONVEG, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u1, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    await add_to_cart(s, u1, CartItemAddRequest(dish_id="D9951", quantity=1), now=_OPEN_DAY_IST)
                    await add_to_cart(s, u2, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)

                # Initial previews
                async with sf() as s:
                    p_u1_1 = await preview_order(s, u1, now=_OPEN_DAY_IST)
                    p_u2 = await preview_order(s, u2, now=_OPEN_DAY_IST)
                self.assertEqual(p_u1_1.cart_version, 2)
                cart_u1_before = (await self._snapshot_state(sf, u1))["carts"][0]  # type: ignore[index]
                ts_before = cart_u1_before.updated_at

                # Seed historical CONSUMED confirmation to prove preview preserves non-PENDING rows
                u1_cart = (await self._snapshot_state(sf, u1))["carts"][0]  # type: ignore[index]
                hist_consumed_id = uuid4()
                async with sf() as s:
                    async with s.begin():
                        await _verify_connected_test_db(s)
                        s.add(
                            OrderConfirmation(
                                confirmation_id=hist_consumed_id,
                                user_id=u1,
                                cart_id=u1_cart.id,
                                cart_version=1,
                                order_fingerprint="c" * 64,
                                restaurant_id="R950",
                                items_snapshot=[{"dish_id": "D9950", "name": "Order Veg Control", "quantity": 1, "unit_price": 150}],
                                total_amount=150,
                                eta_minutes=17,
                                eta_source=EtaSourceEnum.CITY_CENTROID,
                                eta_is_estimated=True,
                                delivery_address="Bengaluru (centroid)",
                                delivery_lat=12.97,
                                delivery_lng=77.59,
                                requires_second_confirmation=False,
                                first_consented_at=_OPEN_DAY_IST.astimezone(timezone.utc),
                                consent_channel="rest_consent",
                                status=ConfirmationStatusEnum.CONSUMED,
                                created_at=_OPEN_DAY_IST.astimezone(timezone.utc),
                                expires_at=_OPEN_DAY_IST.astimezone(timezone.utc) + timedelta(seconds=300),
                                consumed_at=_OPEN_DAY_IST.astimezone(timezone.utc),
                            )
                        )

                async def _assert_persisted_financials(
                    resp: OrderPreviewResponse,
                    *,
                    expected_version: int,
                    expected_p_9950: int,
                    expected_p_9951: int,
                ) -> None:
                    expected_items = [
                        {"dish_id": "D9950", "name": "Order Veg Control", "quantity": 1, "unit_price": expected_p_9950},
                        {"dish_id": "D9951", "name": "Order High Prep Peanut", "quantity": 1, "unit_price": expected_p_9951},
                    ]
                    expected_total = expected_p_9950 + expected_p_9951
                    async with sf() as check_s:
                        async with check_s.begin():
                            conf = (
                                await check_s.execute(
                                    select(OrderConfirmation).where(
                                        OrderConfirmation.confirmation_id == resp.confirmation_id
                                    )
                                )
                            ).scalar_one()
                            cart_row = (
                                await check_s.execute(select(Cart).where(Cart.user_id == u1))
                            ).scalar_one()
                            cart_item_rows = (
                                await check_s.execute(
                                    select(CartItem)
                                    .where(CartItem.cart_id == cart_row.id)
                                    .order_by(CartItem.dish_id.asc())
                                )
                            ).scalars().all()
                    self.assertEqual(conf.user_id, u1)
                    self.assertEqual(conf.cart_id, cart_row.id)
                    self.assertEqual(int(conf.cart_version), expected_version)
                    self.assertEqual(resp.cart_version, expected_version)
                    self.assertEqual(conf.restaurant_id, "R950")
                    self.assertEqual(conf.items_snapshot, expected_items)
                    self.assertEqual(conf.requires_second_confirmation, expected_total > 2000)
                    self.assertEqual(resp.requires_second_confirmation, expected_total > 2000)
                    self.assertEqual(conf.order_fingerprint, resp.order_fingerprint)
                    snap_sum = sum(int(i["quantity"]) * int(i["unit_price"]) for i in conf.items_snapshot)
                    cart_sum = sum(int(ci.quantity) * int(ci.unit_price_snapshot) for ci in cart_item_rows)
                    self.assertEqual(expected_total, resp.total_amount)
                    self.assertEqual(expected_total, int(conf.total_amount))
                    self.assertEqual(expected_total, snap_sum)
                    self.assertEqual(expected_total, cart_sum)
                    self.assertEqual(
                        [(str(ci.dish_id), int(ci.quantity), int(ci.unit_price_snapshot)) for ci in cart_item_rows],
                        [("D9950", 1, expected_p_9950), ("D9951", 1, expected_p_9951)],
                    )

                # Unchanged prices preserve cart.version and cart.updated_at while superseding prior PENDING
                async with sf() as s:
                    p_u1_2 = await preview_order(s, u1, now=_OPEN_DAY_IST + timedelta(seconds=10))
                await _assert_persisted_financials(
                    p_u1_2, expected_version=2, expected_p_9950=150, expected_p_9951=250
                )
                cart_u1_same = (await self._snapshot_state(sf, u1))["carts"][0]  # type: ignore[index]
                self.assertEqual(cart_u1_same.updated_at, ts_before)
                confs_map = {c.confirmation_id: c.status for c in (await self._snapshot_state(sf, u1))["confs"]}  # type: ignore[attr-defined]
                self.assertEqual(confs_map[p_u1_1.confirmation_id], ConfirmationStatusEnum.EXPIRED)
                self.assertEqual(confs_map[p_u1_2.confirmation_id], ConfirmationStatusEnum.PENDING)
                self.assertEqual(confs_map[hist_consumed_id], ConfirmationStatusEnum.CONSUMED)
                # Other user's PENDING confirmation untouched
                u2_confs = {c.confirmation_id: c.status for c in (await self._snapshot_state(sf, u2))["confs"]}  # type: ignore[attr-defined]
                self.assertEqual(u2_confs[p_u2.confirmation_id], ConfirmationStatusEnum.PENDING)

                try:
                    # Single price change bumps version exactly once (2 -> 3)
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=180))
                    async with sf() as s:
                        p_single = await preview_order(s, u1, now=_OPEN_DAY_IST + timedelta(seconds=20))
                    await _assert_persisted_financials(
                        p_single, expected_version=3, expected_p_9950=180, expected_p_9951=250
                    )
                    s_single = await self._snapshot_state(sf, u1)
                    self.assertGreater(s_single["carts"][0].updated_at, ts_before)  # type: ignore[index]

                    # Multiple price changes bump version EXACTLY ONCE (3 -> 4)
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=190))
                        await conn.execute(update(Dish).where(Dish.id == "D9951").values(price=275))
                    async with sf() as s:
                        p_multi = await preview_order(s, u1, now=_OPEN_DAY_IST + timedelta(seconds=30))
                    await _assert_persisted_financials(
                        p_multi, expected_version=4, expected_p_9950=190, expected_p_9951=275
                    )
                    print("F-03 financial equality verified: unchanged=400(v2) single=430(v3) multi=465(v4)")

                    # Failed preview (closed hours) preserves p_multi PENDING and price snapshots
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await preview_order(s, u1, now=_EARLY_MORNING_IST)
                    self.assertEqual(ctx.exception.status_code, 409)
                    self.assertEqual(ctx.exception.code, "RESTAURANT_CLOSED")
                    s_fail = await self._snapshot_state(sf, u1)
                    self.assertEqual(int(s_fail["carts"][0].version), 4)  # type: ignore[index]
                    fail_confs = {c.confirmation_id: c.status for c in s_fail["confs"]}  # type: ignore[attr-defined]
                    self.assertEqual(fail_confs[p_multi.confirmation_id], ConfirmationStatusEnum.PENDING)
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))
                        await conn.execute(update(Dish).where(Dish.id == "D9951").values(price=250))
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_04_guardrails_budget_and_2000_threshold(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # Closed restaurant R013
                u_closed = await self._create_user(sf)
                async with sf() as s:
                    async with s.begin():
                        await _verify_connected_test_db(s)
                        c = Cart(user_id=u_closed, restaurant_id="R013", status="ACTIVE", version=1)
                        s.add(c)
                        await s.flush()
                        s.add(CartItem(cart_id=c.id, dish_id="D0305", quantity=1, unit_price_snapshot=136))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await preview_order(s, u_closed, now=_OPEN_DAY_IST)
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(ctx.exception.code, "RESTAURANT_CLOSED")

                # Diet, allergen, explicit egg-on-veg, and untagged egg violations after profile change
                for dish_id, upd_diet, upd_alg, expected_code in (
                    ("D0002", DietEnum.VEG, [], "DIET_VIOLATION"),
                    ("D9951", DietEnum.NONVEG, ["peanut"], "ALLERGEN_VIOLATION"),
                    ("D9952", DietEnum.VEG, ["egg"], "ALLERGEN_VIOLATION"),
                    ("D9953", DietEnum.EGG, ["egg"], "ALLERGEN_VIOLATION"),
                ):
                    u_v = await self._create_user(sf, diet=DietEnum.NONVEG, allergens=[])
                    async with sf() as s:
                        await add_to_cart(s, u_v, CartItemAddRequest(dish_id=dish_id), now=_OPEN_DAY_IST)
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(
                            update(UserProfile).where(UserProfile.user_id == u_v).values(diet=upd_diet)
                        )
                        for alg in upd_alg:
                            await conn.execute(UserAllergen.__table__.insert().values(user_id=u_v, allergen_code=alg))
                    async with sf() as s:
                        with self.assertRaises(AppError, msg=dish_id) as ctx:
                            await preview_order(s, u_v, now=_OPEN_DAY_IST)
                    self.assertEqual(ctx.exception.status_code, 422, dish_id)
                    self.assertEqual(ctx.exception.code, expected_code, dish_id)

                # Soft budget warning + temporary request override (fingerprint unchanged!)
                u_b = await self._create_user(sf, budget_max=100)
                async with sf() as s:
                    await add_to_cart(s, u_b, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    pb_prof = await preview_order(s, u_b, now=_OPEN_DAY_IST)
                    pb_looser = await preview_order(
                        s, u_b, OrderPreviewRequest(budget=500), now=_OPEN_DAY_IST + timedelta(seconds=1)
                    )
                    pb_tight = await preview_order(
                        s, u_b, OrderPreviewRequest(budget=120), now=_OPEN_DAY_IST + timedelta(seconds=2)
                    )
                self.assertEqual([w.code for w in pb_prof.warnings], ["BUDGET_WARNING"])
                self.assertEqual(pb_looser.warnings, [])
                self.assertEqual([w.code for w in pb_tight.warnings], ["BUDGET_WARNING"])
                self.assertEqual(pb_prof.order_fingerprint, pb_looser.order_fingerprint)
                self.assertEqual(pb_prof.order_fingerprint, pb_tight.order_fingerprint)

                # Exact 1999, 2000, and 2001 rupee second-confirmation thresholds
                try:
                    for total_target, expected_second in (
                        (1999, False),
                        (2000, False),
                        (2001, True),
                    ):
                        async with eng.begin() as conn:
                            await _verify_connected_test_db(conn)
                            await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=total_target))
                        async with sf() as s:
                            pt = await preview_order(s, u_b, OrderPreviewRequest(budget=5000), now=_OPEN_DAY_IST)
                        self.assertEqual(pt.total_amount, total_target)
                        self.assertEqual(pt.requires_second_confirmation, expected_second)
                        st = await self._snapshot_state(sf, u_b)
                        persisted = next(c for c in st["confs"] if c.confirmation_id == pt.confirmation_id)  # type: ignore[attr-defined]
                        self.assertEqual(persisted.requires_second_confirmation, expected_second)
                        print(f"M4A threshold total={total_target} requires_second_confirmation={expected_second}")
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_05_forced_rollback_connectivity_and_cancellation(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                uid = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(s, uid, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p_init = await preview_order(s, uid, now=_OPEN_DAY_IST)

                try:
                    # Trigger live price change then fail right after UPDATE order_confirmations
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=333))
                    async with sf() as raw_s:
                        wrapped = _FailAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: _first_sql_keyword(str(stmt)) == "UPDATE"
                            and "order_confirmations" in str(stmt),
                            exc=_InjectedPreviewError("boom after expire"),
                        )
                        with self.assertRaises(_InjectedPreviewError):
                            await preview_order(wrapped, uid, now=_OPEN_DAY_IST)  # type: ignore[arg-type]

                    # Fresh session proves price snapshot, cart version, and prior PENDING confirmation rolled back
                    after = await self._snapshot_state(sf, uid)
                    self.assertEqual(int(after["carts"][0].version), 1)  # type: ignore[index]
                    self.assertEqual(after["items"], [("D9950", 1, 150)])
                    self.assertEqual(len(after["confs"]), 1)  # type: ignore[arg-type]
                    self.assertEqual(after["confs"][0].confirmation_id, p_init.confirmation_id)  # type: ignore[index]
                    self.assertEqual(after["confs"][0].status, ConfirmationStatusEnum.PENDING)  # type: ignore[index]
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                # Connectivity classification vs pass-through errors / cancellation
                driver_exc = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("connection closed")
                driver_exc.__cause__ = asyncpg.ConnectionDoesNotExistError("connection closed")
                shared_dbapi = DBAPIError("SELECT 1", {}, driver_exc)
                shared_dbapi.__cause__ = driver_exc
                op_gai = OperationalError("SELECT 1", {}, socket.gaierror(-2, "dns"))

                for conn_exc in (socket.gaierror(-2, "dns"), op_gai, shared_dbapi):
                    async with sf() as s:
                        with patch.object(s, "execute", side_effect=conn_exc):
                            with self.assertRaises(AppError) as ctx:
                                await preview_order(s, uid, now=_OPEN_DAY_IST)
                    self.assertEqual(ctx.exception.status_code, 503)
                    self.assertEqual(ctx.exception.code, "DATABASE_UNAVAILABLE")

                for passthrough in (
                    ProgrammingError("SELECT bad", {}, Exception("bad")),
                    IntegrityError("INSERT bad", {}, Exception("unique")),
                    RuntimeError("defect"),
                    asyncio.CancelledError(),
                ):
                    async with sf() as s:
                        with patch.object(s, "execute", side_effect=passthrough):
                            with self.assertRaises(type(passthrough)):
                                await preview_order(s, uid, now=_OPEN_DAY_IST)
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_06_concurrency_lock_evidence_and_fresh_readback(self) -> None:
        async def _run() -> None:
            observer_eng = create_async_engine(self.test_url, pool_size=2, max_overflow=2)
            setup_eng = create_async_engine(self.test_url, pool_size=4, max_overflow=4)
            holder_eng = create_async_engine(self.test_url, pool_size=1, max_overflow=0)
            waiter_eng = create_async_engine(self.test_url, pool_size=1, max_overflow=0)
            holder_pids: list[int] = []
            waiter_pids: list[int] = []
            _attach_pid_listener(holder_eng, holder_pids)
            _attach_pid_listener(waiter_eng, waiter_pids)
            sf = async_sessionmaker(setup_eng, class_=AsyncSession, expire_on_commit=False)
            holder_sf = async_sessionmaker(holder_eng, class_=AsyncSession, expire_on_commit=False)
            waiter_sf = async_sessionmaker(waiter_eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # 1. Concurrent previews -> exactly one PENDING confirmation remains
                u1 = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(s, u1, CartItemAddRequest(dish_id="D9950"), now=_OPEN_DAY_IST)
                b1 = asyncio.Barrier(2)

                async def _prev_race(offset_s: int) -> OrderPreviewResponse:
                    async with sf() as s:
                        await b1.wait()
                        return await preview_order(s, u1, now=_OPEN_DAY_IST + timedelta(seconds=offset_s))

                r1a, r1b = await asyncio.wait_for(
                    asyncio.gather(_prev_race(1), _prev_race(2)), timeout=10.0
                )
                self.assertNotEqual(r1a.confirmation_id, r1b.confirmation_id)
                s1 = await self._snapshot_state(sf, u1)
                pending1 = [c for c in s1["confs"] if c.status == ConfirmationStatusEnum.PENDING]  # type: ignore[attr-defined]
                expired1 = [c for c in s1["confs"] if c.status == ConfirmationStatusEnum.EXPIRED]  # type: ignore[attr-defined]
                self.assertEqual(len(pending1), 1)
                self.assertEqual(len(expired1), 1)

                # 2. Preview racing with concurrent cart mutation (participant-specific PID evidence, F-05)
                u2 = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(s, u2, CartItemAddRequest(dish_id="D9950"), now=_OPEN_DAY_IST)
                holder_pids.clear()
                waiter_pids.clear()
                p2_locked = asyncio.Event()
                p2_release = asyncio.Event()
                holder_sql_pid_2: list[int] = []

                async def _pause_and_record(raw_s: AsyncSession, sig: asyncio.Event, gate: asyncio.Event, out: list[int]) -> None:
                    out.append(int((await raw_s.execute(text("SELECT pg_backend_pid()"))).scalar_one()))
                    await _hold_event(sig, gate)

                async def _paused_preview():
                    async with holder_sf() as raw_s:
                        wrapped = _PauseAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: "FROM user_profiles" in str(stmt)
                            and "FOR UPDATE" in str(stmt).upper(),
                            on_hit=lambda: _pause_and_record(raw_s, p2_locked, p2_release, holder_sql_pid_2),
                        )
                        return await preview_order(wrapped, u2, now=_OPEN_DAY_IST)  # type: ignore[arg-type]

                async def _cart_mut():
                    await asyncio.wait_for(p2_locked.wait(), timeout=5.0)
                    async with waiter_sf() as s:
                        return await add_to_cart(
                            s, u2, CartItemAddRequest(dish_id="D9951"), now=_OPEN_DAY_IST
                        )

                tp = asyncio.create_task(_paused_preview())
                tc = asyncio.create_task(_cart_mut())
                try:
                    await asyncio.wait_for(p2_locked.wait(), timeout=5.0)
                    lock_c = await _wait_for_specific_blocking_pair(
                        observer_eng,
                        waiter_pids=waiter_pids,
                        holder_pids=holder_pids,
                        timeout_seconds=5.0,
                    )
                    self.assertEqual(holder_sql_pid_2[0], lock_c["holder_pid"])
                    print(f"F-05 preview-vs-cart exact lock: {lock_c}")
                    p2_release.set()
                    prev_resp = await asyncio.wait_for(tp, timeout=5.0)
                    cart_resp = await asyncio.wait_for(tc, timeout=5.0)
                finally:
                    await _cleanup_tasks(tp, tc, gates=(p2_release,))

                self.assertEqual(cart_resp.version, 2)
                s2 = await self._snapshot_state(sf, u2)
                self.assertEqual([i[0] for i in s2["items"]], ["D9950", "D9951"])  # type: ignore[index]
                conf_map2 = {c.confirmation_id: c.status for c in s2["confs"]}  # type: ignore[attr-defined]
                self.assertEqual(conf_map2[prev_resp.confirmation_id], ConfirmationStatusEnum.EXPIRED)

                # 3. Preview racing with concurrent profile update (participant-specific PID evidence, F-05)
                u3 = await self._create_user(sf, diet=DietEnum.NONVEG, allergens=[])
                async with sf() as s:
                    await add_to_cart(s, u3, CartItemAddRequest(dish_id="D0002"), now=_OPEN_DAY_IST)
                holder_pids.clear()
                waiter_pids.clear()
                p3_locked = asyncio.Event()
                p3_release = asyncio.Event()
                holder_sql_pid_3: list[int] = []

                async def _prof_mut():
                    async with holder_sf() as raw_s:
                        wrapped = _PauseAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: "FROM user_profiles" in str(stmt)
                            and "FOR UPDATE" in str(stmt).upper(),
                            on_hit=lambda: _pause_and_record(raw_s, p3_locked, p3_release, holder_sql_pid_3),
                        )
                        return await update_user_profile(
                            wrapped, u3, ProfileUpdateRequest(diet=DietEnum.VEG)  # type: ignore[arg-type]
                        )

                async def _prev_after_prof():
                    await asyncio.wait_for(p3_locked.wait(), timeout=5.0)
                    async with waiter_sf() as s:
                        return await preview_order(s, u3, now=_OPEN_DAY_IST)

                t_prof = asyncio.create_task(_prof_mut())
                t_prev = asyncio.create_task(_prev_after_prof())
                try:
                    await asyncio.wait_for(p3_locked.wait(), timeout=5.0)
                    lock_p = await _wait_for_specific_blocking_pair(
                        observer_eng,
                        waiter_pids=waiter_pids,
                        holder_pids=holder_pids,
                        timeout_seconds=5.0,
                    )
                    self.assertEqual(holder_sql_pid_3[0], lock_p["holder_pid"])
                    print(f"F-05 preview-vs-profile exact lock: {lock_p}")
                    p3_release.set()
                    await asyncio.wait_for(t_prof, timeout=5.0)
                    with self.assertRaises(AppError) as ctx:
                        await asyncio.wait_for(t_prev, timeout=5.0)
                finally:
                    await _cleanup_tasks(t_prof, t_prev, gates=(p3_release,))

                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "DIET_VIOLATION")
                self.assertEqual((await self._snapshot_state(sf, u3))["confs"], [])
            finally:
                await asyncio.gather(
                    waiter_eng.dispose(),
                    holder_eng.dispose(),
                    setup_eng.dispose(),
                    observer_eng.dispose(),
                    return_exceptions=True,
                )

        asyncio.run(_run())

    def test_07_post_insert_flush_rollback_restores_all_state(self) -> None:
        """F-02: Verify rollback after the actual ORM OrderConfirmation INSERT has flushed."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                uid = await self._create_user(sf, diet=DietEnum.NONVEG, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, uid, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    await add_to_cart(s, uid, CartItemAddRequest(dish_id="D9951", quantity=2), now=_OPEN_DAY_IST)
                async with sf() as s:
                    orig_preview = await preview_order(s, uid, now=_OPEN_DAY_IST)

                orig_snap = await self._snapshot_state(sf, uid)
                orig_cart: Cart = orig_snap["carts"][0]  # type: ignore[index]
                orig_version = int(orig_cart.version)
                orig_updated_at = orig_cart.updated_at
                orig_rest_id = str(orig_cart.restaurant_id)
                orig_items = list(orig_snap["items"])  # type: ignore[arg-type]
                orig_conf_id = orig_preview.confirmation_id
                orig_conf_count = len(orig_snap["confs"])  # type: ignore[arg-type]

                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=299))

                    async with sf() as raw_s:
                        proxy = _FailAfterConfirmationInsertFlush(
                            raw_s,
                            cart_id=orig_cart.id,
                            orig_conf_id=orig_conf_id,
                            exc=_InjectedPreviewError("boom after confirmation insert"),
                        )
                        with self.assertRaises(_InjectedPreviewError):
                            await preview_order(proxy, uid, now=_OPEN_DAY_IST + timedelta(seconds=5))  # type: ignore[arg-type]

                    # Confirm the INSERT genuinely executed and mutated state inside the tx before raising
                    self.assertTrue(proxy.fired)
                    self.assertIsNotNone(proxy.new_conf_id)
                    self.assertEqual(proxy.in_tx_state["conf_count"], orig_conf_count + 1)
                    self.assertEqual(proxy.in_tx_state["orig_status"], ConfirmationStatusEnum.EXPIRED)
                    self.assertEqual(proxy.in_tx_state["new_status"], ConfirmationStatusEnum.PENDING)
                    self.assertEqual(proxy.in_tx_state["cart_version"], orig_version + 1)
                    self.assertEqual(
                        proxy.in_tx_state["items"],
                        [("D9950", 1, 299), ("D9951", 2, 250)],
                    )
                    print(
                        f"F-02 in-tx post-INSERT state: conf_count={proxy.in_tx_state['conf_count']} "
                        f"orig={proxy.in_tx_state['orig_status'].value} new={proxy.in_tx_state['new_status'].value} "  # type: ignore[union-attr]
                        f"cart_v={proxy.in_tx_state['cart_version']} items={proxy.in_tx_state['items']}"
                    )

                    # Fresh independent session readback after rollback
                    after_snap = await self._snapshot_state(sf, uid)
                    after_cart: Cart = after_snap["carts"][0]  # type: ignore[index]
                    self.assertEqual(int(after_cart.version), orig_version)
                    self.assertEqual(after_cart.updated_at, orig_updated_at)
                    self.assertEqual(str(after_cart.restaurant_id), orig_rest_id)
                    self.assertEqual(after_snap["items"], orig_items)
                    self.assertEqual(len(after_snap["confs"]), orig_conf_count)  # type: ignore[arg-type]
                    self.assertEqual(after_snap["confs"][0].confirmation_id, orig_conf_id)  # type: ignore[index]
                    self.assertEqual(after_snap["confs"][0].status, ConfirmationStatusEnum.PENDING)  # type: ignore[index]
                    async with sf() as check_s:
                        absent = (
                            await check_s.execute(
                                select(OrderConfirmation).where(
                                    OrderConfirmation.confirmation_id == proxy.new_conf_id
                                )
                            )
                        ).scalar_one_or_none()
                        orders_ct = (await check_s.execute(select(func.count(Order.id)))).scalar_one()
                        order_items_ct = (await check_s.execute(select(func.count(OrderItem.id)))).scalar_one()
                        order_events_ct = (await check_s.execute(select(func.count(OrderEvent.id)))).scalar_one()
                    self.assertIsNone(absent)
                    self.assertEqual((orders_ct, order_items_ct, order_events_ct), (0, 0, 0))
                    print(
                        f"F-02 post-rollback fresh read: conf_count={len(after_snap['confs'])} "  # type: ignore[arg-type]
                        f"orig={after_snap['confs'][0].status.value} cart_v={after_cart.version} "  # type: ignore[index]
                        f"items={after_snap['items']} orders=0"
                    )
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_08_f06_deterministic_city_centroid_and_multiple_previews(self) -> None:
        """F-06: Verify exact numeric city centroid determinism, controls, and repeated previews."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            synth_city = "F06City"
            raw_rests = json.loads((RAW_DATASET_DIR / "restaurants.json").read_text(encoding="utf-8"))
            base_coords = [
                (float(r["lat"]), float(r["lng"]))
                for r in raw_rests
                if r["city"] == "Bengaluru"
            ] + [(12.97, 77.59)]
            order_variants: list[tuple[str, list[tuple[float, float]]]] = [
                ("original", list(base_coords)),
                ("reversed", list(reversed(base_coords))),
                ("shuffle_1", random.Random(101).sample(base_coords, len(base_coords))),
                ("shuffle_2", random.Random(202).sample(base_coords, len(base_coords))),
                ("shuffle_3", random.Random(303).sample(base_coords, len(base_coords))),
            ]
            fp_uid = UUID("33333333-3333-4333-8333-333333333333")
            fp_cid = UUID("44444444-4444-4444-8444-444444444444")

            def _fp_for(lat: float, lng: float, **overrides: object) -> str:
                kwargs: dict[str, object] = {
                    "user_id": fp_uid,
                    "cart_id": fp_cid,
                    "cart_version": 1,
                    "restaurant_id": "R001",
                    "items": [{"dish_id": "D0001", "quantity": 1, "unit_price": 343}],
                    "total_amount": 343,
                    "diet": DietEnum.VEG,
                    "allergens": [],
                    "city": synth_city,
                    "budget_max": 1000,
                    "delivery_address": f"{synth_city} (centroid)",
                    "delivery_lat": lat,
                    "delivery_lng": lng,
                }
                kwargs.update(overrides)
                return compute_order_fingerprint(**kwargs)  # type: ignore[arg-type]

            captured_sql: list[str] = []

            def _capture_sql(_conn, _cursor, statement, _params, _ctx, _executemany) -> None:
                if "avg(" in statement.lower() and "restaurants" in statement.lower():
                    captured_sql.append(statement)

            old_stmt = select(
                func.avg(Restaurant.lat), func.avg(Restaurant.lng)
            ).where(Restaurant.city == synth_city)
            event.listen(eng.sync_engine, "before_cursor_execute", _capture_sql)
            try:
                # Independent mathematical Decimal reference
                dec_ref_lat = sum(Decimal(str(lat)) for lat, _ in base_coords) / Decimal(len(base_coords))
                dec_ref_lng = sum(Decimal(str(lng)) for _, lng in base_coords) / Decimal(len(base_coords))
                math_ref_flt = (float(dec_ref_lat), float(dec_ref_lng))

                new_results: dict[str, tuple[tuple[float, float], str, str]] = {}
                old_results: dict[str, tuple[tuple[float, float], str]] = {}

                for label, seq in order_variants:
                    async with sf() as s:
                        async with s.begin():
                            await _verify_connected_test_db(s)
                            await s.execute(delete(Restaurant).where(Restaurant.city == synth_city))
                            for idx, (lat, lng) in enumerate(seq):
                                s.add(
                                    Restaurant(
                                        id=f"R{960 + idx}",
                                        name=f"F06 Synth {idx}",
                                        city=synth_city,
                                        cuisine="South Indian",
                                        description="Synthetic F-06 centroid fixture.",
                                        rating=4.2,
                                        price_band=2,
                                        is_open=True,
                                        open_hours="06:00-23:00",
                                        lat=lat,
                                        lng=lng,
                                    )
                                )
                    try:
                        # Fresh session resolves production centroid and old float8 control
                        async with sf() as s1:
                            captured_sql.clear()
                            prod_c1 = await _fetch_city_centroid(s1, synth_city)
                            prod_sql = list(captured_sql)
                        async with sf() as s2:
                            prod_c2 = await _fetch_city_centroid(s2, synth_city)
                        async with sf() as s_old:
                            old_row = (await s_old.execute(old_stmt)).one()
                            old_c = (float(old_row[0]), float(old_row[1]))

                        self.assertEqual(len(prod_sql), 1)
                        sql_norm = prod_sql[0].upper()
                        self.assertIn("AVG(CAST(RESTAURANTS.LAT AS NUMERIC))", sql_norm)
                        self.assertIn("AVG(CAST(RESTAURANTS.LNG AS NUMERIC))", sql_norm)
                        self.assertIsNotNone(prod_c1)
                        self.assertEqual(prod_c1, prod_c2)
                        assert prod_c1 is not None
                        self.assertAlmostEqual(prod_c1[0], math_ref_flt[0], places=12)
                        self.assertAlmostEqual(prod_c1[1], math_ref_flt[1], places=12)
                        canonical_delivery = json.dumps(
                            {
                                "address": f"{synth_city} (centroid)",
                                "lat": prod_c1[0],
                                "lng": prod_c1[1],
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        )
                        prod_fp = _fp_for(prod_c1[0], prod_c1[1])
                        old_fp = _fp_for(old_c[0], old_c[1])
                        new_results[label] = (prod_c1, canonical_delivery, prod_fp)
                        old_results[label] = (old_c, old_fp)
                        print(
                            f"F-06 order={label:9s} prod={prod_c1!r} fp={prod_fp[:16]} "
                            f"old={old_c!r} old_fp={old_fp[:16]}"
                        )
                    finally:
                        async with eng.begin() as conn:
                            await _verify_connected_test_db(conn)
                            await conn.execute(delete(Restaurant).where(Restaurant.city == synth_city))

                # Production NUMERIC centroid, canonical delivery JSON, and fingerprint must be EXACTLY identical
                self.assertEqual(len({v[0] for v in new_results.values()}), 1)
                self.assertEqual(len({v[1] for v in new_results.values()}), 1)
                self.assertEqual(len({v[2] for v in new_results.values()}), 1)
                base_centroid, _, base_fp = next(iter(new_results.values()))
                self.assertEqual(base_centroid, math_ref_flt)

                # Confirm the pre-fix AVG(float8) expression reproduces non-determinism on this exact fixture
                old_unique_centroids = {v[0] for v in old_results.values()}
                old_unique_fps = {v[1] for v in old_results.values()}
                self.assertGreater(len(old_unique_centroids), 1)
                self.assertGreater(len(old_unique_fps), 1)
                print(
                    f"F-06 summary: old_unique_centroids={len(old_unique_centroids)} "
                    f"old_unique_fps={len(old_unique_fps)} new_unique_centroids=1 new_unique_fps=1"
                )

                # Unavailable city centroid remains None
                async with sf() as s_empty:
                    self.assertIsNone(await _fetch_city_centroid(s_empty, synth_city))

                # Negative controls: meaningful centroid shift and every sensitive bound field change fingerprint
                async with sf() as s:
                    async with s.begin():
                        await _verify_connected_test_db(s)
                        for idx, (lat, lng) in enumerate(base_coords):
                            adj_lat = lat + 0.01 if idx == 0 else lat
                            s.add(
                                Restaurant(
                                    id=f"R{960 + idx}",
                                    name=f"F06 Shift {idx}",
                                    city=synth_city,
                                    cuisine="South Indian",
                                    description="Synthetic F-06 shifted centroid fixture.",
                                    rating=4.2,
                                    price_band=2,
                                    is_open=True,
                                    open_hours="06:00-23:00",
                                    lat=adj_lat,
                                    lng=lng,
                                )
                            )
                try:
                    async with sf() as s_shift:
                        shifted_c = await _fetch_city_centroid(s_shift, synth_city)
                    self.assertIsNotNone(shifted_c)
                    assert shifted_c is not None
                    self.assertNotEqual(shifted_c, base_centroid)
                    shifted_fp = _fp_for(shifted_c[0], shifted_c[1])
                    self.assertNotEqual(shifted_fp, base_fp)
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(delete(Restaurant).where(Restaurant.city == synth_city))

                neg_mutations: list[tuple[str, dict[str, object]]] = [
                    ("city_centroid_shift", {"delivery_lat": shifted_c[0], "delivery_lng": shifted_c[1]}),
                    ("delivery_lat", {"delivery_lat": base_centroid[0] + 0.001}),
                    ("delivery_lng", {"delivery_lng": base_centroid[1] + 0.001}),
                    ("delivery_address", {"delivery_address": "100 Brigade Road"}),
                    ("city", {"city": "Mumbai"}),
                    ("dish_price", {"items": [{"dish_id": "D0001", "quantity": 1, "unit_price": 344}], "total_amount": 344}),
                    ("quantity", {"items": [{"dish_id": "D0001", "quantity": 2, "unit_price": 343}], "total_amount": 686}),
                    ("cart_version", {"cart_version": 2}),
                ]
                for label, mut in neg_mutations:
                    mut_fp = _fp_for(
                        float(mut.pop("delivery_lat", base_centroid[0])),  # type: ignore[arg-type]
                        float(mut.pop("delivery_lng", base_centroid[1])),  # type: ignore[arg-type]
                        **mut,
                    )
                    self.assertNotEqual(mut_fp, base_fp, f"Negative control failed for {label}")
                print(
                    f"F-06 negative controls verified: count={len(neg_mutations)} "
                    f"shifted_centroid={shifted_c!r} shifted_fp={shifted_fp[:16]}"
                )

                # Multiple-preview integration verification on R001/D0001 (including temp budget override)
                u_multi = await self._create_user(
                    sf,
                    diet=DietEnum.VEG,
                    city="Bengaluru",
                    budget_max=1000,
                    address_line=None,
                    lat=None,
                    lng=None,
                )
                async with sf() as s:
                    await add_to_cart(s, u_multi, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST)
                cart_before = (await self._snapshot_state(sf, u_multi))["carts"][0]  # type: ignore[index]

                previews: list[OrderPreviewResponse] = []
                for req, offset in (
                    (None, 0),
                    (None, 5),
                    (OrderPreviewRequest(budget=5000), 10),
                ):
                    async with sf() as s:
                        previews.append(
                            await preview_order(
                                s, u_multi, req, now=_OPEN_DAY_IST + timedelta(seconds=offset)
                            )
                        )

                self.assertEqual(len({p.confirmation_id for p in previews}), 3)
                self.assertEqual(len({p.order_fingerprint for p in previews}), 1)
                self.assertEqual({p.cart_version for p in previews}, {1})
                self.assertEqual({p.eta_minutes for p in previews}, {37})
                self.assertEqual({p.eta_source for p in previews}, {EtaSourceEnum.CITY_CENTROID})
                self.assertEqual({p.eta_is_estimated for p in previews}, {True})

                snap_m = await self._snapshot_state(sf, u_multi)
                cart_after: Cart = snap_m["carts"][0]  # type: ignore[index]
                self.assertEqual(int(cart_after.version), 1)
                self.assertEqual(cart_after.updated_at, cart_before.updated_at)
                self.assertEqual(snap_m["orders"], [])
                confs_m: list[OrderConfirmation] = snap_m["confs"]  # type: ignore[assignment]
                self.assertEqual(len(confs_m), 3)
                self.assertEqual(len({(float(c.delivery_lat), float(c.delivery_lng)) for c in confs_m}), 1)
                self.assertEqual({c.delivery_address for c in confs_m}, {"Bengaluru (centroid)"})
                status_by_id = {c.confirmation_id: c.status for c in confs_m}
                self.assertEqual(status_by_id[previews[0].confirmation_id], ConfirmationStatusEnum.EXPIRED)
                self.assertEqual(status_by_id[previews[1].confirmation_id], ConfirmationStatusEnum.EXPIRED)
                self.assertEqual(status_by_id[previews[2].confirmation_id], ConfirmationStatusEnum.PENDING)
                for conf in confs_m:
                    self.assertIsNone(conf.first_consented_at)
                    self.assertIsNone(conf.second_consented_at)
                    self.assertIsNone(conf.consent_channel)
                    self.assertIsNone(conf.consumed_at)
                    self.assertIsNone(conf.order_id)
                async with sf() as check_s:
                    counts = (
                        (await check_s.execute(select(func.count(Order.id)))).scalar_one(),
                        (await check_s.execute(select(func.count(OrderItem.id)))).scalar_one(),
                        (await check_s.execute(select(func.count(OrderEvent.id)))).scalar_one(),
                    )
                self.assertEqual(counts, (0, 0, 0))
                print(
                    f"F-06 multi-preview: confs=3 distinct_ids=3 fp={previews[0].order_fingerprint[:16]} "
                    f"coords=({float(confs_m[0].delivery_lat)!r}, {float(confs_m[0].delivery_lng)!r}) "
                    f"eta={previews[0].eta_minutes} cart_v=1 orders=0"
                )
            finally:
                event.remove(eng.sync_engine, "before_cursor_execute", _capture_sql)
                await eng.dispose()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
