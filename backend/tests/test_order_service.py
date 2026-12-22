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
from types import SimpleNamespace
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
    OrderStatusEnum,
    Restaurant,
    User,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from app.schemas.cart import CartItemAddRequest  # noqa: E402
from app.schemas.order import (  # noqa: E402
    OrderConsentRequest,
    OrderConsentResponse,
    OrderOut,
    OrderPlaceRequest,
    OrderPlaceResponse,
    OrderPreviewItemOut,
    OrderPreviewRequest,
    OrderPreviewResponse,
    OrderPreviewRestaurantOut,
)
from app.schemas.profile import PG_INT32_MAX, ProfileUpdateRequest  # noqa: E402
from app.services.availability import IST  # noqa: E402
from app.services.cart_service import add_to_cart, clear_cart  # noqa: E402
from app.services.order_service import (  # noqa: E402
    _compute_validated_total,
    _fetch_city_centroid,
    _validate_consent_state,
    _validate_monetary_int,
    compute_order_fingerprint,
    place_order,
    preview_order,
    record_consent,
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

    def test_03_consent_and_placement_schemas_strict_validation(self) -> None:
        valid_fp = "a" * 64
        c1 = OrderConsentRequest(step=1, order_fingerprint=valid_fp, total_amount=1500)
        self.assertEqual((c1.step, c1.total_amount), (1, 1500))
        c2 = OrderConsentRequest(step=2, order_fingerprint=valid_fp, total_amount=0)
        self.assertEqual((c2.step, c2.total_amount), (2, 0))

        for bad_consent in (
            {"step": True, "order_fingerprint": valid_fp, "total_amount": 100},
            {"step": 1.0, "order_fingerprint": valid_fp, "total_amount": 100},
            {"step": "1", "order_fingerprint": valid_fp, "total_amount": 100},
            {"step": 0, "order_fingerprint": valid_fp, "total_amount": 100},
            {"step": 3, "order_fingerprint": valid_fp, "total_amount": 100},
            {"step": 1, "order_fingerprint": "A" * 64, "total_amount": 100},
            {"step": 1, "order_fingerprint": "a" * 63, "total_amount": 100},
            {"step": 1, "order_fingerprint": "g" * 64, "total_amount": 100},
            {"step": 1, "order_fingerprint": valid_fp, "total_amount": True},
            {"step": 1, "order_fingerprint": valid_fp, "total_amount": -1},
            {"step": 1, "order_fingerprint": valid_fp, "total_amount": "100"},
            {"step": 1, "order_fingerprint": valid_fp, "total_amount": PG_INT32_MAX + 1},
            {"step": 1, "order_fingerprint": valid_fp, "total_amount": 100, "consent_channel": "rest_consent"},
            {"step": 1, "order_fingerprint": valid_fp, "total_amount": 100, "user_id": str(uuid4())},
            {"step": 1, "order_fingerprint": valid_fp, "total_amount": 100, "first_consented_at": "2026-01-01T00:00:00Z"},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad_consent!r}"):
                OrderConsentRequest(**bad_consent)  # type: ignore[arg-type]

        cid = uuid4()
        p_req = OrderPlaceRequest(confirmation_id=cid)
        self.assertEqual(p_req.confirmation_id, cid)
        for bad_place in (
            {"confirmation_id": cid, "confirmed": True},
            {"confirmation_id": cid, "consent": True},
            {"confirmation_id": cid, "user_id": str(uuid4())},
            {"confirmation_id": cid, "cart_id": str(uuid4())},
            {"confirmation_id": cid, "total_amount": 100},
            {"confirmation_id": cid, "price": 100},
            {"confirmation_id": cid, "status": "PLACED"},
            {"confirmation_id": cid, "delivery_lat": 12.97, "delivery_lng": 77.59},
            {"confirmation_id": cid, "restaurant_id": "R001"},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad_place!r}"):
                OrderPlaceRequest(**bad_place)  # type: ignore[arg-type]

        self.assertEqual(
            set(OrderConsentResponse.model_fields.keys()),
            {"confirmation_id", "step", "consented", "requires_second_confirmation", "ready_to_place"},
        )
        self.assertEqual(set(OrderPlaceResponse.model_fields.keys()), {"order"})
        self.assertEqual(
            set(OrderOut.model_fields.keys()),
            {
                "id",
                "status",
                "restaurant_id",
                "total_amount",
                "eta_minutes",
                "eta_source",
                "eta_is_estimated",
                "placed_at",
            },
        )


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
                self.assertEqual(p1.warnings, [])
                # Verify internal persistence, DB-clock lifetime, no orders, no consent, exact fingerprint
                s1 = await self._snapshot_state(sf, u_cen)
                self.assertEqual(s1["orders"], [])
                self.assertEqual(len(s1["items"]), 1)  # type: ignore[arg-type]
                conf1: OrderConfirmation = s1["confs"][0]  # type: ignore[index]
                self.assertEqual(p1.expires_at, conf1.created_at + timedelta(seconds=300))
                self.assertEqual(p1.expires_at, conf1.expires_at)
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

    def test_09_consent_thresholds_validation_and_lifecycle(self) -> None:
        """M4 Part B: Consent thresholds (1999/2000/2001), step rules, duplicates, and rejections."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # 1. Thresholds: 1999, 2000 (single consent), 2001 (double consent)
                try:
                    for target_price, expected_second in ((1999, False), (2000, False), (2001, True)):
                        async with eng.begin() as conn:
                            await _verify_connected_test_db(conn)
                            await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=target_price))
                        u_t = await self._create_user(sf, budget_max=5000)
                        async with sf() as s:
                            await add_to_cart(s, u_t, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                        async with sf() as s:
                            prev = await preview_order(s, u_t, now=_OPEN_DAY_IST)

                        # Step 2 before step 1 rejected (422 VALIDATION)
                        async with sf() as s:
                            with self.assertRaises(AppError) as ctx_s2_early:
                                await record_consent(
                                    s,
                                    u_t,
                                    prev.confirmation_id,
                                    OrderConsentRequest(
                                        step=2,
                                        order_fingerprint=prev.order_fingerprint,
                                        total_amount=prev.total_amount,
                                    ),
                                    now=_OPEN_DAY_IST + timedelta(seconds=2),
                                )
                        self.assertEqual(ctx_s2_early.exception.status_code, 422)
                        self.assertEqual(ctx_s2_early.exception.code, "VALIDATION")

                        # Step 1 consent succeeds
                        async with sf() as s:
                            c1 = await record_consent(
                                s,
                                u_t,
                                prev.confirmation_id,
                                OrderConsentRequest(
                                    step=1,
                                    order_fingerprint=prev.order_fingerprint,
                                    total_amount=prev.total_amount,
                                ),
                                now=_OPEN_DAY_IST + timedelta(seconds=5),
                            )
                        self.assertEqual(c1.confirmation_id, prev.confirmation_id)
                        self.assertEqual(c1.step, 1)
                        self.assertTrue(c1.consented)
                        self.assertEqual(c1.requires_second_confirmation, expected_second)
                        self.assertEqual(c1.ready_to_place, not expected_second)

                        # Duplicate step 1 rejected (409 CONSENT_ALREADY_RECORDED), never becomes step 2
                        async with sf() as s:
                            with self.assertRaises(AppError) as ctx_dup1:
                                await record_consent(
                                    s,
                                    u_t,
                                    prev.confirmation_id,
                                    OrderConsentRequest(
                                        step=1,
                                        order_fingerprint=prev.order_fingerprint,
                                        total_amount=prev.total_amount,
                                    ),
                                    now=_OPEN_DAY_IST + timedelta(seconds=8),
                                )
                        self.assertEqual(ctx_dup1.exception.status_code, 409)
                        self.assertEqual(ctx_dup1.exception.code, "CONSENT_ALREADY_RECORDED")

                        if not expected_second:
                            # Step 2 on <= 2000 rejected (422 VALIDATION)
                            async with sf() as s:
                                with self.assertRaises(AppError) as ctx_low_s2:
                                    await record_consent(
                                        s,
                                        u_t,
                                        prev.confirmation_id,
                                        OrderConsentRequest(
                                            step=2,
                                            order_fingerprint=prev.order_fingerprint,
                                            total_amount=prev.total_amount,
                                        ),
                                        now=_OPEN_DAY_IST + timedelta(seconds=10),
                                    )
                            self.assertEqual(ctx_low_s2.exception.status_code, 422)
                            self.assertEqual(ctx_low_s2.exception.code, "VALIDATION")
                        else:
                            # Step 2 on > 2000 succeeds and marks ready_to_place=True
                            async with sf() as s:
                                c2 = await record_consent(
                                    s,
                                    u_t,
                                    prev.confirmation_id,
                                    OrderConsentRequest(
                                        step=2,
                                        order_fingerprint=prev.order_fingerprint,
                                        total_amount=prev.total_amount,
                                    ),
                                    now=_OPEN_DAY_IST + timedelta(seconds=10),
                                )
                            self.assertEqual(c2.step, 2)
                            self.assertTrue(c2.consented)
                            self.assertTrue(c2.requires_second_confirmation)
                            self.assertTrue(c2.ready_to_place)

                            # Duplicate step 2 rejected
                            async with sf() as s:
                                with self.assertRaises(AppError) as ctx_dup2:
                                    await record_consent(
                                        s,
                                        u_t,
                                        prev.confirmation_id,
                                        OrderConsentRequest(
                                            step=2,
                                            order_fingerprint=prev.order_fingerprint,
                                            total_amount=prev.total_amount,
                                        ),
                                        now=_OPEN_DAY_IST + timedelta(seconds=12),
                                    )
                            self.assertEqual(ctx_dup2.exception.status_code, 409)
                            self.assertEqual(ctx_dup2.exception.code, "CONSENT_ALREADY_RECORDED")

                        snap = await self._snapshot_state(sf, u_t)
                        self.assertEqual(snap["orders"], [])
                        conf_row: OrderConfirmation = snap["confs"][0]  # type: ignore[index]
                        self.assertEqual(conf_row.consent_channel, "rest_consent")
                        self.assertIsNotNone(conf_row.first_consented_at)
                        if expected_second:
                            self.assertIsNotNone(conf_row.second_consented_at)
                            self.assertGreaterEqual(conf_row.second_consented_at, conf_row.first_consented_at)  # type: ignore[operator]
                        else:
                            self.assertIsNone(conf_row.second_consented_at)
                        print(
                            f"M4B consent threshold={target_price} second={expected_second} "
                            f"ready={c2.ready_to_place if expected_second else c1.ready_to_place}"
                        )
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                # 2. Mismatches, unknown, cross-user, expired (no expiry extension), superseded, consumed
                u_a = await self._create_user(sf, budget_max=5000)
                u_b = await self._create_user(sf, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u_a, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p_old = await preview_order(s, u_a, now=_OPEN_DAY_IST)
                    p_cur = await preview_order(s, u_a, now=_OPEN_DAY_IST + timedelta(seconds=5))

                bad_req = OrderConsentRequest(
                    step=1,
                    order_fingerprint="0" * 64,
                    total_amount=p_cur.total_amount,
                )
                bad_amt_req = OrderConsentRequest(
                    step=1,
                    order_fingerprint=p_cur.order_fingerprint,
                    total_amount=p_cur.total_amount + 1,
                )
                good_cur_req = OrderConsentRequest(
                    step=1,
                    order_fingerprint=p_cur.order_fingerprint,
                    total_amount=p_cur.total_amount,
                )
                for label, uid_arg, cid_arg, req_arg, clock_arg, expected_code in (
                    ("wrong_fp", u_a, p_cur.confirmation_id, bad_req, _OPEN_DAY_IST + timedelta(seconds=6), "CONFIRMATION_INVALID"),
                    ("wrong_total", u_a, p_cur.confirmation_id, bad_amt_req, _OPEN_DAY_IST + timedelta(seconds=6), "CONFIRMATION_INVALID"),
                    ("unknown_cid", u_a, uuid4(), good_cur_req, _OPEN_DAY_IST + timedelta(seconds=6), "CONFIRMATION_INVALID"),
                    ("cross_user", u_b, p_cur.confirmation_id, good_cur_req, _OPEN_DAY_IST + timedelta(seconds=6), "CONFIRMATION_INVALID"),
                    (
                        "superseded",
                        u_a,
                        p_old.confirmation_id,
                        OrderConsentRequest(step=1, order_fingerprint=p_old.order_fingerprint, total_amount=p_old.total_amount),
                        _OPEN_DAY_IST + timedelta(seconds=6),
                        "CONFIRMATION_EXPIRED",
                    ),
                ):
                    async with sf() as s:
                        with self.assertRaises(AppError, msg=label) as ctx:
                            await record_consent(s, uid_arg, cid_arg, req_arg, now=clock_arg)
                    self.assertEqual(ctx.exception.status_code, 409, label)
                    self.assertEqual(ctx.exception.code, expected_code, label)

                # DB-clock expired boundary on separate confirmation (never extends expires_at)
                u_exp = await self._create_user(sf, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u_exp, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p_exp = await preview_order(s, u_exp, now=_OPEN_DAY_IST)
                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(
                        update(OrderConfirmation)
                        .where(OrderConfirmation.confirmation_id == p_exp.confirmation_id)
                        .values(expires_at=text("clock_timestamp()"))
                    )
                exp_before = (await self._snapshot_state(sf, u_exp))["confs"][0].expires_at  # type: ignore[index]
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_exp_b:
                        await record_consent(
                            s,
                            u_exp,
                            p_exp.confirmation_id,
                            OrderConsentRequest(step=1, order_fingerprint=p_exp.order_fingerprint, total_amount=p_exp.total_amount),
                            now=_OPEN_DAY_IST,
                        )
                self.assertEqual((ctx_exp_b.exception.status_code, ctx_exp_b.exception.code), (409, "CONFIRMATION_EXPIRED"))
                exp_after = (await self._snapshot_state(sf, u_exp))["confs"][0]  # type: ignore[index]
                self.assertEqual(exp_after.expires_at, exp_before)
                self.assertIsNone(exp_after.first_consented_at)
                self.assertIsNone(exp_after.consent_channel)

                # Confirm consent never extends expires_at
                async with sf() as s:
                    await record_consent(s, u_a, p_cur.confirmation_id, good_cur_req, now=_OPEN_DAY_IST + timedelta(seconds=10))
                snap_a = await self._snapshot_state(sf, u_a)
                cur_conf = next(c for c in snap_a["confs"] if c.confirmation_id == p_cur.confirmation_id)  # type: ignore[attr-defined]
                self.assertEqual(cur_conf.expires_at, p_cur.expires_at)
                self.assertLessEqual(cur_conf.created_at, cur_conf.first_consented_at)
                self.assertLess(cur_conf.first_consented_at, cur_conf.expires_at)

                # Consumed confirmation -> 409 CONFIRMATION_REPLAYED
                async with sf() as s:
                    await place_order(s, u_a, OrderPlaceRequest(confirmation_id=p_cur.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=15))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_cons:
                        await record_consent(s, u_a, p_cur.confirmation_id, good_cur_req, now=_OPEN_DAY_IST + timedelta(seconds=20))
                self.assertEqual(ctx_cons.exception.status_code, 409)
                self.assertEqual(ctx_cons.exception.code, "CONFIRMATION_REPLAYED")
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_10_placement_snapshots_reset_and_drift_rejections(self) -> None:
        """M4 Part B: Single/double placement, immutable snapshots, cart reset, and drift rejections."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # 1. Single-consent placement + historical snapshot preservation
                u1 = await self._create_user(
                    sf, diet=DietEnum.VEG, city="Bengaluru", budget_max=2000, address_line="12 MG Road", lat=12.97, lng=77.59
                )
                async with sf() as s:
                    await add_to_cart(s, u1, CartItemAddRequest(dish_id="D9950", quantity=2), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p_sup = await preview_order(s, u1, now=_OPEN_DAY_IST)
                    p1 = await preview_order(s, u1, now=_OPEN_DAY_IST + timedelta(seconds=2))

                # Placement without consent -> 409 CONSENT_REQUIRED
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_nocons:
                        await place_order(s, u1, OrderPlaceRequest(confirmation_id=p1.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))
                self.assertEqual(ctx_nocons.exception.status_code, 409)
                self.assertEqual(ctx_nocons.exception.code, "CONSENT_REQUIRED")

                # Superseded confirmation -> 409 CONFIRMATION_EXPIRED
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_sup:
                        await place_order(s, u1, OrderPlaceRequest(confirmation_id=p_sup.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))
                self.assertEqual(ctx_sup.exception.status_code, 409)
                self.assertEqual(ctx_sup.exception.code, "CONFIRMATION_EXPIRED")

                # Record consent and place
                async with sf() as s:
                    await record_consent(
                        s,
                        u1,
                        p1.confirmation_id,
                        OrderConsentRequest(step=1, order_fingerprint=p1.order_fingerprint, total_amount=p1.total_amount),
                        now=_OPEN_DAY_IST + timedelta(seconds=6),
                    )
                place_ts = _OPEN_DAY_IST + timedelta(seconds=10)
                async with sf() as s:
                    placed = await place_order(s, u1, OrderPlaceRequest(confirmation_id=p1.confirmation_id), now=place_ts)

                self.assertEqual(placed.order.status, OrderStatusEnum.PLACED)
                self.assertEqual(placed.order.restaurant_id, "R950")
                self.assertEqual(placed.order.total_amount, 300)
                self.assertEqual(placed.order.eta_minutes, 17)
                self.assertEqual(placed.order.eta_source, EtaSourceEnum.USER_COORDINATES)
                self.assertFalse(placed.order.eta_is_estimated)

                # Fresh independent readback: Order, OrderItem, OrderEvent, OrderConfirmation, Cart
                async with sf() as check_s:
                    ord_row = (await check_s.execute(select(Order).where(Order.id == placed.order.id))).scalar_one()
                    ord_items = (await check_s.execute(select(OrderItem).where(OrderItem.order_id == placed.order.id))).scalars().all()
                    ord_events = (await check_s.execute(select(OrderEvent).where(OrderEvent.order_id == placed.order.id))).scalars().all()
                    conf_row = (await check_s.execute(select(OrderConfirmation).where(OrderConfirmation.confirmation_id == p1.confirmation_id))).scalar_one()
                    cart_row = (await check_s.execute(select(Cart).where(Cart.user_id == u1))).scalar_one()
                    cart_items_left = (await check_s.execute(select(CartItem).where(CartItem.cart_id == cart_row.id))).scalars().all()

                self.assertEqual(ord_row.user_id, u1)
                self.assertEqual(ord_row.confirmation_id, p1.confirmation_id)
                self.assertEqual(ord_row.delivery_address, "12 MG Road")
                self.assertEqual((float(ord_row.delivery_lat), float(ord_row.delivery_lng)), (12.97, 77.59))
                self.assertEqual(len(ord_items), 1)
                self.assertEqual((ord_items[0].dish_id, ord_items[0].dish_name, ord_items[0].quantity, ord_items[0].unit_price), ("D9950", "Order Veg Control", 2, 150))
                self.assertEqual(sum(i.quantity * i.unit_price for i in ord_items), ord_row.total_amount)
                self.assertEqual(len(ord_events), 1)
                self.assertIsNone(ord_events[0].from_status)
                self.assertEqual(ord_events[0].to_status, OrderStatusEnum.PLACED)
                self.assertEqual(conf_row.status, ConfirmationStatusEnum.CONSUMED)
                self.assertEqual(conf_row.order_id, ord_row.id)
                self.assertIsNotNone(conf_row.consumed_at)
                self.assertLessEqual(conf_row.created_at, conf_row.first_consented_at)
                self.assertLessEqual(conf_row.first_consented_at, placed.order.placed_at)
                self.assertLessEqual(placed.order.placed_at, conf_row.consumed_at)
                self.assertLess(conf_row.consumed_at, conf_row.expires_at)
                self.assertEqual(cart_row.status, "ACTIVE")
                self.assertIsNone(cart_row.restaurant_id)
                self.assertEqual(int(cart_row.version), 2)
                self.assertEqual(cart_items_left, [])

                # Replay on consumed confirmation returns 409 CONFIRMATION_REPLAYED (not EMPTY_CART!)
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_rep:
                        await place_order(s, u1, OrderPlaceRequest(confirmation_id=p1.confirmation_id), now=place_ts + timedelta(seconds=2))
                self.assertEqual(ctx_rep.exception.status_code, 409)
                self.assertEqual(ctx_rep.exception.code, "CONFIRMATION_REPLAYED")

                # Historical order snapshot immune to subsequent catalog price & name edits
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=999, name="Mutated Dish Name"))
                    async with sf() as check_s:
                        oi_after = (await check_s.execute(select(OrderItem).where(OrderItem.order_id == placed.order.id))).scalar_one()
                    self.assertEqual((oi_after.dish_name, oi_after.unit_price), ("Order Veg Control", 150))
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150, name="Order Veg Control"))

                # 2. High-value (>2000) order placement: missing step 2 -> SECOND_CONSENT_REQUIRED, with step 2 -> PLACED
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=2001))
                    u_hi = await self._create_user(sf, budget_max=5000)
                    async with sf() as s:
                        await add_to_cart(s, u_hi, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        p_hi = await preview_order(s, u_hi, now=_OPEN_DAY_IST)
                    async with sf() as s:
                        await record_consent(
                            s,
                            u_hi,
                            p_hi.confirmation_id,
                            OrderConsentRequest(step=1, order_fingerprint=p_hi.order_fingerprint, total_amount=2001),
                            now=_OPEN_DAY_IST + timedelta(seconds=2),
                        )
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx_s2_req:
                            await place_order(s, u_hi, OrderPlaceRequest(confirmation_id=p_hi.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=4))
                    self.assertEqual(ctx_s2_req.exception.status_code, 409)
                    self.assertEqual(ctx_s2_req.exception.code, "SECOND_CONSENT_REQUIRED")

                    async with sf() as s:
                        await record_consent(
                            s,
                            u_hi,
                            p_hi.confirmation_id,
                            OrderConsentRequest(step=2, order_fingerprint=p_hi.order_fingerprint, total_amount=2001),
                            now=_OPEN_DAY_IST + timedelta(seconds=6),
                        )
                    async with sf() as s:
                        placed_hi = await place_order(s, u_hi, OrderPlaceRequest(confirmation_id=p_hi.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=8))
                    self.assertEqual(placed_hi.order.total_amount, 2001)
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                # 3. Drift rejections after consent: price, diet, allergen, city, budget, address, coords, closed, out-of-hours, cart change
                async def _prep_consented(dish_id: str = "D9950") -> tuple[UUID, OrderPreviewResponse]:
                    u_d = await self._create_user(sf, diet=DietEnum.NONVEG, city="Bengaluru", budget_max=1000, address_line="Addr 1", lat=12.97, lng=77.59)
                    async with sf() as s:
                        await add_to_cart(s, u_d, CartItemAddRequest(dish_id=dish_id, quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        pv = await preview_order(s, u_d, now=_OPEN_DAY_IST)
                    async with sf() as s:
                        await record_consent(
                            s,
                            u_d,
                            pv.confirmation_id,
                            OrderConsentRequest(step=1, order_fingerprint=pv.order_fingerprint, total_amount=pv.total_amount),
                            now=_OPEN_DAY_IST + timedelta(seconds=2),
                        )
                    return u_d, pv

                # Price drift -> CONFIRMATION_STALE
                u_pr, p_pr = await _prep_consented()
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=175))
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await place_order(s, u_pr, OrderPlaceRequest(confirmation_id=p_pr.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))
                    self.assertEqual((ctx.exception.status_code, ctx.exception.code), (409, "CONFIRMATION_STALE"))
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                # Profile/delivery drifts -> CONFIRMATION_STALE
                for label, prof_vals, add_alg in (
                    ("diet_drift", {"diet": DietEnum.VEG}, None),
                    ("allergen_drift", {}, "peanut"),
                    ("city_drift", {"city": "Mumbai"}, None),
                    ("budget_drift", {"budget_max": 500}, None),
                    ("address_drift", {"address_line": "Addr 2"}, None),
                    ("coord_drift", {"lat": 12.98, "lng": 77.60}, None),
                ):
                    u_df, p_df = await _prep_consented("D9951" if add_alg else "D9950")
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        if prof_vals:
                            await conn.execute(update(UserProfile).where(UserProfile.user_id == u_df).values(**prof_vals))
                        if add_alg:
                            await conn.execute(UserAllergen.__table__.insert().values(user_id=u_df, allergen_code=add_alg))
                    async with sf() as s:
                        with self.assertRaises(AppError, msg=label) as ctx:
                            await place_order(s, u_df, OrderPlaceRequest(confirmation_id=p_df.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))
                    self.assertEqual((ctx.exception.status_code, ctx.exception.code), (409, "CONFIRMATION_STALE"), label)

                # Closed & out-of-hours -> 409 RESTAURANT_CLOSED
                u_cl, p_cl = await _prep_consented()
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_ooh:
                        await place_order(s, u_cl, OrderPlaceRequest(confirmation_id=p_cl.confirmation_id), now=_EARLY_MORNING_IST)
                self.assertEqual((ctx_ooh.exception.status_code, ctx_ooh.exception.code), (409, "RESTAURANT_CLOSED"))
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Restaurant).where(Restaurant.id == "R950").values(is_open=False))
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx_cls:
                            await place_order(s, u_cl, OrderPlaceRequest(confirmation_id=p_cl.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))
                    self.assertEqual((ctx_cls.exception.status_code, ctx_cls.exception.code), (409, "RESTAURANT_CLOSED"))
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Restaurant).where(Restaurant.id == "R950").values(is_open=True))

                # Cart version bump, restaurant switch, cleared cart (with PENDING confirmation) -> 409 CART_CHANGED
                u_cc, p_cc = await _prep_consented()
                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(update(Cart).where(Cart.user_id == u_cc).values(version=99))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_cv:
                        await place_order(s, u_cc, OrderPlaceRequest(confirmation_id=p_cc.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))
                self.assertEqual((ctx_cv.exception.status_code, ctx_cv.exception.code), (409, "CART_CHANGED"))

                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(update(Cart).where(Cart.user_id == u_cc).values(version=1, restaurant_id="R001"))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_sw:
                        await place_order(s, u_cc, OrderPlaceRequest(confirmation_id=p_cc.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=6))
                self.assertEqual((ctx_sw.exception.status_code, ctx_sw.exception.code), (409, "CART_CHANGED"))

                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(update(Cart).where(Cart.user_id == u_cc).values(restaurant_id="R950"))
                    await conn.execute(delete(CartItem).where(CartItem.dish_id == "D9950"))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_clr:
                        await place_order(s, u_cc, OrderPlaceRequest(confirmation_id=p_cc.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=7))
                self.assertEqual((ctx_clr.exception.status_code, ctx_clr.exception.code), (409, "CART_CHANGED"))

                # Service-level clear_cart also expires PENDING confirmations -> 409 CONFIRMATION_EXPIRED
                u_clr2, p_clr2 = await _prep_consented()
                async with sf() as s:
                    await clear_cart(s, u_clr2)
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_clr2:
                        await place_order(s, u_clr2, OrderPlaceRequest(confirmation_id=p_clr2.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=8))
                self.assertEqual((ctx_clr2.exception.status_code, ctx_clr2.exception.code), (409, "CONFIRMATION_EXPIRED"))

                # Dish compatibility change after preview (without profile change) -> 422 ALLERGEN_VIOLATION
                u_dc, p_dc = await self._create_user(sf, diet=DietEnum.NONVEG, allergens=["peanut"], budget_max=5000), None
                async with sf() as s:
                    await add_to_cart(s, u_dc, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p_dc = await preview_order(s, u_dc, now=_OPEN_DAY_IST)
                async with sf() as s:
                    await record_consent(
                        s,
                        u_dc,
                        p_dc.confirmation_id,
                        OrderConsentRequest(step=1, order_fingerprint=p_dc.order_fingerprint, total_amount=p_dc.total_amount),
                        now=_OPEN_DAY_IST + timedelta(seconds=2),
                    )
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(DishAllergen.__table__.insert().values(dish_id="D9950", allergen_code="peanut"))
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx_alg:
                            await place_order(s, u_dc, OrderPlaceRequest(confirmation_id=p_dc.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))
                    self.assertEqual((ctx_alg.exception.status_code, ctx_alg.exception.code), (422, "ALLERGEN_VIOLATION"))
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(delete(DishAllergen).where(DishAllergen.dish_id == "D9950", DishAllergen.allergen_code == "peanut"))

                # Missing user (401), connectivity errors (503 DATABASE_UNAVAILABLE),
                # and exact propagation of ProgrammingError, IntegrityError, RuntimeError, CancelledError (F-07)
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_mu:
                        await place_order(s, uuid4(), OrderPlaceRequest(confirmation_id=uuid4()), now=_OPEN_DAY_IST)
                self.assertEqual((ctx_mu.exception.status_code, ctx_mu.exception.code), (401, "UNAUTHENTICATED"))

                driver_exc = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("connection closed")
                driver_exc.__cause__ = asyncpg.ConnectionDoesNotExistError("connection closed")
                shared_dbapi = DBAPIError("SELECT 1", {}, driver_exc)
                shared_dbapi.__cause__ = driver_exc
                op_gai = OperationalError("SELECT 1", {}, socket.gaierror(-2, "dns"))
                for conn_exc in (socket.gaierror(-2, "dns"), op_gai, shared_dbapi):
                    async with sf() as s:
                        with patch.object(s, "execute", side_effect=conn_exc):
                            with self.assertRaises(AppError) as ctx_conn:
                                await place_order(s, u1, OrderPlaceRequest(confirmation_id=p1.confirmation_id), now=_OPEN_DAY_IST)
                    self.assertEqual((ctx_conn.exception.status_code, ctx_conn.exception.code), (503, "DATABASE_UNAVAILABLE"))

                for exc_obj in (
                    ProgrammingError("bad", {}, Exception("bad")),
                    IntegrityError("dup", {}, Exception("unique")),
                    RuntimeError("unexpected defect"),
                    asyncio.CancelledError(),
                ):
                    async with sf() as s:
                        with patch.object(s, "execute", side_effect=exc_obj):
                            with self.assertRaises(type(exc_obj)):
                                await place_order(s, u1, OrderPlaceRequest(confirmation_id=p1.confirmation_id), now=_OPEN_DAY_IST)
                print("F-07 error classification verified: 3 connectivity->503, 4 non-connectivity propagated")
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_11_placement_rollback_all_six_injection_points(self) -> None:
        """M4 Part B (F-05): Full atomic rollback after each of 6 SQL statements + cross-user preservation."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                uid = await self._create_user(sf, diet=DietEnum.NONVEG, budget_max=5000)
                u_other = await self._create_user(sf, diet=DietEnum.VEG, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, uid, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    await add_to_cart(s, uid, CartItemAddRequest(dish_id="D9951", quantity=1), now=_OPEN_DAY_IST)
                    await add_to_cart(s, u_other, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    prev = await preview_order(s, uid, now=_OPEN_DAY_IST)
                    other_prev = await preview_order(s, u_other, now=_OPEN_DAY_IST)
                async with sf() as s:
                    await record_consent(
                        s,
                        uid,
                        prev.confirmation_id,
                        OrderConsentRequest(step=1, order_fingerprint=prev.order_fingerprint, total_amount=prev.total_amount),
                        now=_OPEN_DAY_IST + timedelta(seconds=2),
                    )

                before = await self._snapshot_state(sf, uid)
                before_cart: Cart = before["carts"][0]  # type: ignore[index]
                before_conf: OrderConfirmation = before["confs"][0]  # type: ignore[index]
                other_before = await self._snapshot_state(sf, u_other)
                other_before_cart: Cart = other_before["carts"][0]  # type: ignore[index]
                other_before_conf: OrderConfirmation = other_before["confs"][0]  # type: ignore[index]

                injection_points = [
                    ("order_insert", lambda sql: _first_sql_keyword(sql) == "INSERT" and "INTO orders" in sql),
                    ("order_item_insert", lambda sql: _first_sql_keyword(sql) == "INSERT" and "INTO order_items" in sql),
                    ("order_event_insert", lambda sql: _first_sql_keyword(sql) == "INSERT" and "INTO order_events" in sql),
                    (
                        "confirmation_claim_update",
                        lambda sql: "WITH CLK AS MATERIALIZED" in sql.upper()
                        and "UPDATE ORDER_CONFIRMATIONS" in sql.upper(),
                    ),
                    ("cart_item_delete", lambda sql: _first_sql_keyword(sql) == "DELETE" and "FROM cart_items" in sql),
                    ("cart_reset_update", lambda sql: _first_sql_keyword(sql) == "UPDATE" and "carts" in sql),
                ]

                for label, pred in injection_points:
                    fired = False

                    def _on_after_cursor(_conn, _cursor, statement, _params, _ctx, _execmany) -> None:
                        nonlocal fired
                        if not fired and pred(statement):
                            fired = True
                            raise _InjectedPreviewError(f"boom after {label}")

                    event.listen(eng.sync_engine, "after_cursor_execute", _on_after_cursor)
                    try:
                        async with sf() as s:
                            with self.assertRaises(Exception, msg=label) as ctx_inj:
                                await place_order(
                                    s,
                                    uid,
                                    OrderPlaceRequest(confirmation_id=prev.confirmation_id),
                                    now=_OPEN_DAY_IST + timedelta(seconds=5),
                                )
                        self.assertTrue(fired, f"Fault trigger did not fire for {label}")
                        self.assertIn(f"boom after {label}", str(ctx_inj.exception))
                    finally:
                        event.remove(eng.sync_engine, "after_cursor_execute", _on_after_cursor)

                    after = await self._snapshot_state(sf, uid)
                    after_cart: Cart = after["carts"][0]  # type: ignore[index]
                    after_conf: OrderConfirmation = after["confs"][0]  # type: ignore[index]
                    self.assertEqual(after["orders"], [], label)
                    self.assertEqual(after["items"], before["items"], label)
                    self.assertEqual(after_cart.restaurant_id, before_cart.restaurant_id, label)
                    self.assertEqual(int(after_cart.version), int(before_cart.version), label)
                    self.assertEqual(after_cart.updated_at, before_cart.updated_at, label)
                    self.assertEqual(after_conf.confirmation_id, before_conf.confirmation_id, label)
                    self.assertEqual(after_conf.status, ConfirmationStatusEnum.PENDING, label)
                    self.assertEqual(after_conf.consent_channel, before_conf.consent_channel, label)
                    self.assertEqual(after_conf.expires_at, before_conf.expires_at, label)
                    self.assertIsNone(after_conf.order_id, label)
                    self.assertIsNone(after_conf.consumed_at, label)
                    self.assertEqual(after_conf.first_consented_at, before_conf.first_consented_at, label)
                    self.assertIsNone(after_conf.second_consented_at, label)
                    other_after = await self._snapshot_state(sf, u_other)
                    self.assertEqual(other_after["items"], other_before["items"], label)
                    self.assertEqual(other_after["carts"][0].version, other_before_cart.version, label)  # type: ignore[index]
                    self.assertEqual(other_after["carts"][0].updated_at, other_before_cart.updated_at, label)  # type: ignore[index]
                    self.assertEqual(other_after["confs"][0].confirmation_id, other_prev.confirmation_id, label)  # type: ignore[index]
                    self.assertEqual(other_after["confs"][0].status, other_before_conf.status, label)  # type: ignore[index]
                    async with sf() as check_s:
                        self.assertEqual((await check_s.execute(select(func.count(Order.id)))).scalar_one(), 0, label)
                        self.assertEqual((await check_s.execute(select(func.count(OrderItem.id)))).scalar_one(), 0, label)
                        self.assertEqual((await check_s.execute(select(func.count(OrderEvent.id)))).scalar_one(), 0, label)
                    print(f"M4B rollback point={label} verified_clean=True cross_user_preserved=True")

                # High-value double-consent rollback preserves BOTH consent timestamps and channel
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=2001))
                    u_hi = await self._create_user(sf, diet=DietEnum.NONVEG, budget_max=5000)
                    async with sf() as s:
                        await add_to_cart(s, u_hi, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        p_hi = await preview_order(s, u_hi, now=_OPEN_DAY_IST)
                    async with sf() as s:
                        await record_consent(s, u_hi, p_hi.confirmation_id, OrderConsentRequest(step=1, order_fingerprint=p_hi.order_fingerprint, total_amount=2001), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        await record_consent(s, u_hi, p_hi.confirmation_id, OrderConsentRequest(step=2, order_fingerprint=p_hi.order_fingerprint, total_amount=2001), now=_OPEN_DAY_IST)
                    hi_before_conf: OrderConfirmation = (await self._snapshot_state(sf, u_hi))["confs"][0]  # type: ignore[index]
                    fired_hi = False

                    def _on_hi_claim(_conn, _cursor, statement, _params, _ctx, _execmany) -> None:
                        nonlocal fired_hi
                        if not fired_hi and "WITH CLK AS MATERIALIZED" in statement.upper() and "UPDATE ORDER_CONFIRMATIONS" in statement.upper():
                            fired_hi = True
                            raise _InjectedPreviewError("boom hi claim")

                    event.listen(eng.sync_engine, "after_cursor_execute", _on_hi_claim)
                    try:
                        async with sf() as s:
                            with self.assertRaises(Exception) as ctx_hi:
                                await place_order(s, u_hi, OrderPlaceRequest(confirmation_id=p_hi.confirmation_id), now=_OPEN_DAY_IST)
                        self.assertTrue(fired_hi)
                        self.assertIn("boom hi claim", str(ctx_hi.exception))
                    finally:
                        event.remove(eng.sync_engine, "after_cursor_execute", _on_hi_claim)
                    hi_after_conf: OrderConfirmation = (await self._snapshot_state(sf, u_hi))["confs"][0]  # type: ignore[index]
                    self.assertEqual(hi_after_conf.status, ConfirmationStatusEnum.PENDING)
                    self.assertEqual(hi_after_conf.consent_channel, "rest_consent")
                    self.assertEqual(hi_after_conf.first_consented_at, hi_before_conf.first_consented_at)
                    self.assertEqual(hi_after_conf.second_consented_at, hi_before_conf.second_consented_at)
                    self.assertEqual(hi_after_conf.expires_at, hi_before_conf.expires_at)
                    print("M4B rollback point=high_value_double_consent_claim verified_clean=True")
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_12_consent_and_placement_concurrency_with_pid_locks(self) -> None:
        """M4 Part B: Concurrent placement, consent races, lock PID evidence, and expiry-under-lock."""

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
                # 1. Two simultaneous place_order calls -> 1 succeeds, 1 CONFIRMATION_REPLAYED, 1 Order
                u1 = await self._create_user(sf, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u1, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p1 = await preview_order(s, u1, now=_OPEN_DAY_IST)
                async with sf() as s:
                    await record_consent(
                        s, u1, p1.confirmation_id,
                        OrderConsentRequest(step=1, order_fingerprint=p1.order_fingerprint, total_amount=p1.total_amount),
                        now=_OPEN_DAY_IST + timedelta(seconds=2),
                    )
                b1 = asyncio.Barrier(2)

                async def _race_place() -> OrderPlaceResponse | AppError:
                    async with sf() as s:
                        await b1.wait()
                        try:
                            return await place_order(s, u1, OrderPlaceRequest(confirmation_id=p1.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))
                        except AppError as exc:
                            return exc

                r1a, r1b = await asyncio.wait_for(asyncio.gather(_race_place(), _race_place()), timeout=10.0)
                oks1 = [r for r in (r1a, r1b) if isinstance(r, OrderPlaceResponse)]
                errs1 = [r for r in (r1a, r1b) if isinstance(r, AppError)]
                self.assertEqual((len(oks1), len(errs1)), (1, 1))
                self.assertEqual((errs1[0].status_code, errs1[0].code), (409, "CONFIRMATION_REPLAYED"))
                snap1 = await self._snapshot_state(sf, u1)
                self.assertEqual(len(snap1["orders"]), 1)  # type: ignore[arg-type]
                self.assertEqual(snap1["confs"][0].status, ConfirmationStatusEnum.CONSUMED)  # type: ignore[index]
                async with sf() as check_s:
                    ev_ct = (await check_s.execute(select(func.count(OrderEvent.id)).where(OrderEvent.order_id == oks1[0].order.id))).scalar_one()
                self.assertEqual(ev_ct, 1)
                print(f"M4B concurrent place: winner_order={oks1[0].order.id} loser_code={errs1[0].code} events=1")

                # 2. Two simultaneous step-1 and two simultaneous step-2 consents on > 2000 order
                try:
                    async with eng_upd_conn(setup_eng) as conn:
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=2001))
                    u2 = await self._create_user(sf, budget_max=5000)
                    async with sf() as s:
                        await add_to_cart(s, u2, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        p2 = await preview_order(s, u2, now=_OPEN_DAY_IST)

                    b2a = asyncio.Barrier(2)

                    async def _race_c(step: int, b: asyncio.Barrier) -> OrderConsentResponse | AppError:
                        async with sf() as s:
                            await b.wait()
                            try:
                                return await record_consent(
                                    s, u2, p2.confirmation_id,
                                    OrderConsentRequest(step=step, order_fingerprint=p2.order_fingerprint, total_amount=2001),
                                    now=_OPEN_DAY_IST + timedelta(seconds=2 + step),
                                )
                            except AppError as exc:
                                return exc

                    c1a, c1b = await asyncio.wait_for(asyncio.gather(_race_c(1, b2a), _race_c(1, b2a)), timeout=10.0)
                    self.assertEqual(sum(1 for r in (c1a, c1b) if isinstance(r, OrderConsentResponse)), 1)
                    self.assertEqual([r.code for r in (c1a, c1b) if isinstance(r, AppError)], ["CONSENT_ALREADY_RECORDED"])
                    snap2_mid = await self._snapshot_state(sf, u2)
                    self.assertIsNone(snap2_mid["confs"][0].second_consented_at)  # type: ignore[index]

                    b2b = asyncio.Barrier(2)
                    c2a, c2b = await asyncio.wait_for(asyncio.gather(_race_c(2, b2b), _race_c(2, b2b)), timeout=10.0)
                    self.assertEqual(sum(1 for r in (c2a, c2b) if isinstance(r, OrderConsentResponse)), 1)
                    self.assertEqual([r.code for r in (c2a, c2b) if isinstance(r, AppError)], ["CONSENT_ALREADY_RECORDED"])
                finally:
                    async with eng_upd_conn(setup_eng) as conn:
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                # 3. Placement vs Cart Mutation with participant-specific PID lock evidence
                u3 = await self._create_user(sf, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u3, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p3 = await preview_order(s, u3, now=_OPEN_DAY_IST)
                async with sf() as s:
                    await record_consent(
                        s, u3, p3.confirmation_id,
                        OrderConsentRequest(step=1, order_fingerprint=p3.order_fingerprint, total_amount=p3.total_amount),
                        now=_OPEN_DAY_IST + timedelta(seconds=2),
                    )
                holder_pids.clear()
                waiter_pids.clear()
                p3_locked = asyncio.Event()
                p3_release = asyncio.Event()
                holder_sql_3: list[int] = []

                async def _pause_rec(raw_s: AsyncSession, sig: asyncio.Event, gate: asyncio.Event, out: list[int]) -> None:
                    out.append(int((await raw_s.execute(text("SELECT pg_backend_pid()"))).scalar_one()))
                    await _hold_event(sig, gate)

                async def _paused_place():
                    async with holder_sf() as raw_s:
                        wrapped = _PauseAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: "FROM user_profiles" in str(stmt) and "FOR UPDATE" in str(stmt).upper(),
                            on_hit=lambda: _pause_rec(raw_s, p3_locked, p3_release, holder_sql_3),
                        )
                        return await place_order(wrapped, u3, OrderPlaceRequest(confirmation_id=p3.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))  # type: ignore[arg-type]

                async def _cart_after_place():
                    await asyncio.wait_for(p3_locked.wait(), timeout=5.0)
                    async with waiter_sf() as s:
                        return await add_to_cart(s, u3, CartItemAddRequest(dish_id="D9951", quantity=1), now=_OPEN_DAY_IST + timedelta(seconds=6))

                t_pl = asyncio.create_task(_paused_place())
                t_ca = asyncio.create_task(_cart_after_place())
                try:
                    await asyncio.wait_for(p3_locked.wait(), timeout=5.0)
                    lock_pc = await _wait_for_specific_blocking_pair(
                        observer_eng, waiter_pids=waiter_pids, holder_pids=holder_pids, timeout_seconds=5.0
                    )
                    self.assertEqual(holder_sql_3[0], lock_pc["holder_pid"])
                    print(f"M4B place-vs-cart exact lock: {lock_pc}")
                    p3_release.set()
                    placed3 = await asyncio.wait_for(t_pl, timeout=5.0)
                    cart3 = await asyncio.wait_for(t_ca, timeout=5.0)
                finally:
                    await _cleanup_tasks(t_pl, t_ca, gates=(p3_release,))
                self.assertEqual(placed3.order.total_amount, 150)
                self.assertEqual(cart3.version, 3)

                # 4. Placement vs Profile Update with participant-specific PID lock evidence
                u4 = await self._create_user(sf, diet=DietEnum.NONVEG, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u4, CartItemAddRequest(dish_id="D0002", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p4 = await preview_order(s, u4, now=_OPEN_DAY_IST)
                async with sf() as s:
                    await record_consent(
                        s, u4, p4.confirmation_id,
                        OrderConsentRequest(step=1, order_fingerprint=p4.order_fingerprint, total_amount=p4.total_amount),
                        now=_OPEN_DAY_IST + timedelta(seconds=2),
                    )
                holder_pids.clear()
                waiter_pids.clear()
                p4_locked = asyncio.Event()
                p4_release = asyncio.Event()
                holder_sql_4: list[int] = []

                async def _prof_hold():
                    async with holder_sf() as raw_s:
                        wrapped = _PauseAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: "FROM user_profiles" in str(stmt) and "FOR UPDATE" in str(stmt).upper(),
                            on_hit=lambda: _pause_rec(raw_s, p4_locked, p4_release, holder_sql_4),
                        )
                        return await update_user_profile(wrapped, u4, ProfileUpdateRequest(diet=DietEnum.VEG))  # type: ignore[arg-type]

                async def _place_wait():
                    await asyncio.wait_for(p4_locked.wait(), timeout=5.0)
                    async with waiter_sf() as s:
                        return await place_order(s, u4, OrderPlaceRequest(confirmation_id=p4.confirmation_id), now=_OPEN_DAY_IST + timedelta(seconds=5))

                t_pf = asyncio.create_task(_prof_hold())
                t_pw = asyncio.create_task(_place_wait())
                try:
                    await asyncio.wait_for(p4_locked.wait(), timeout=5.0)
                    lock_pp = await _wait_for_specific_blocking_pair(
                        observer_eng, waiter_pids=waiter_pids, holder_pids=holder_pids, timeout_seconds=5.0
                    )
                    self.assertEqual(holder_sql_4[0], lock_pp["holder_pid"])
                    print(f"M4B place-vs-profile exact lock: {lock_pp}")
                    p4_release.set()
                    await asyncio.wait_for(t_pf, timeout=5.0)
                    with self.assertRaises(AppError) as ctx_pp:
                        await asyncio.wait_for(t_pw, timeout=5.0)
                finally:
                    await _cleanup_tasks(t_pf, t_pw, gates=(p4_release,))
                self.assertEqual((ctx_pp.exception.status_code, ctx_pp.exception.code), (409, "CONFIRMATION_STALE"))

                # 5. Concurrent step 1 vs step 2 on high-value (2001) order
                try:
                    async with eng_upd_conn(setup_eng) as conn:
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=2001))
                    u_s12 = await self._create_user(sf, budget_max=5000)
                    async with sf() as s:
                        await add_to_cart(s, u_s12, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        p_s12 = await preview_order(s, u_s12, now=_OPEN_DAY_IST)
                    b_s12 = asyncio.Barrier(2)

                    async def _race_s12(step: int) -> OrderConsentResponse | AppError:
                        async with sf() as s:
                            await b_s12.wait()
                            try:
                                return await record_consent(
                                    s, u_s12, p_s12.confirmation_id,
                                    OrderConsentRequest(step=step, order_fingerprint=p_s12.order_fingerprint, total_amount=2001),
                                    now=_OPEN_DAY_IST,
                                )
                            except AppError as exc:
                                return exc

                    rs1, rs2 = await asyncio.wait_for(asyncio.gather(_race_s12(1), _race_s12(2)), timeout=10.0)
                    self.assertIsInstance(rs1, OrderConsentResponse)
                    self.assertTrue(
                        isinstance(rs2, OrderConsentResponse)
                        or (isinstance(rs2, AppError) and rs2.status_code == 422 and rs2.code == "VALIDATION")
                    )
                    s12_conf: OrderConfirmation = (await self._snapshot_state(sf, u_s12))["confs"][0]  # type: ignore[index]
                    self.assertIsNotNone(s12_conf.first_consented_at)
                    self.assertEqual(s12_conf.consent_channel, "rest_consent")
                    if isinstance(rs2, OrderConsentResponse):
                        self.assertIsNotNone(s12_conf.second_consented_at)
                        self.assertGreaterEqual(s12_conf.second_consented_at, s12_conf.first_consented_at)  # type: ignore[operator]
                    else:
                        self.assertIsNone(s12_conf.second_consented_at)
                    print(f"F-03 step1-vs-step2 outcome: step1=OK step2={'OK' if isinstance(rs2, OrderConsentResponse) else rs2.code}")
                finally:
                    async with eng_upd_conn(setup_eng) as conn:
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                # 6. Consent vs Placement race (Barrier)
                u5 = await self._create_user(sf, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u5, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p5 = await preview_order(s, u5, now=_OPEN_DAY_IST)
                b5 = asyncio.Barrier(2)

                async def _do_c():
                    async with sf() as s:
                        await b5.wait()
                        return await record_consent(
                            s, u5, p5.confirmation_id,
                            OrderConsentRequest(step=1, order_fingerprint=p5.order_fingerprint, total_amount=p5.total_amount),
                            now=_OPEN_DAY_IST,
                        )

                async def _do_p():
                    async with sf() as s:
                        await b5.wait()
                        try:
                            return await place_order(s, u5, OrderPlaceRequest(confirmation_id=p5.confirmation_id), now=_OPEN_DAY_IST)
                        except AppError as exc:
                            return exc

                rc5, rp5 = await asyncio.wait_for(asyncio.gather(_do_c(), _do_p()), timeout=10.0)
                self.assertIsInstance(rc5, OrderConsentResponse)
                self.assertTrue(isinstance(rp5, OrderPlaceResponse) or (isinstance(rp5, AppError) and rp5.code == "CONSENT_REQUIRED"))

                # 7. Concurrent Placement vs New Preview (participant-specific PID lock evidence, both schedules)
                async def _run_place_vs_preview(preview_first: bool) -> None:
                    u_pp = await self._create_user(sf, budget_max=5000)
                    async with sf() as s:
                        await add_to_cart(s, u_pp, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        p_orig = await preview_order(s, u_pp, now=_OPEN_DAY_IST)
                    async with sf() as s:
                        await record_consent(
                            s, u_pp, p_orig.confirmation_id,
                            OrderConsentRequest(step=1, order_fingerprint=p_orig.order_fingerprint, total_amount=p_orig.total_amount),
                            now=_OPEN_DAY_IST,
                        )
                    holder_pids.clear()
                    waiter_pids.clear()
                    locked_ev = asyncio.Event()
                    rel_ev = asyncio.Event()
                    h_sql: list[int] = []

                    async def _holder_task():
                        async with holder_sf() as raw_s:
                            wrapped = _PauseAfterStatementSession(
                                raw_s,
                                trigger=lambda stmt: "FROM user_profiles" in str(stmt) and "FOR UPDATE" in str(stmt).upper(),
                                on_hit=lambda: _pause_rec(raw_s, locked_ev, rel_ev, h_sql),
                            )
                            if preview_first:
                                return await preview_order(wrapped, u_pp, now=_OPEN_DAY_IST)  # type: ignore[arg-type]
                            return await place_order(wrapped, u_pp, OrderPlaceRequest(confirmation_id=p_orig.confirmation_id), now=_OPEN_DAY_IST)  # type: ignore[arg-type]

                    async def _waiter_task():
                        await asyncio.wait_for(locked_ev.wait(), timeout=5.0)
                        async with waiter_sf() as s:
                            try:
                                if preview_first:
                                    return await place_order(s, u_pp, OrderPlaceRequest(confirmation_id=p_orig.confirmation_id), now=_OPEN_DAY_IST)
                                return await preview_order(s, u_pp, now=_OPEN_DAY_IST)
                            except AppError as exc:
                                return exc

                    th = asyncio.create_task(_holder_task())
                    tw = asyncio.create_task(_waiter_task())
                    try:
                        await asyncio.wait_for(locked_ev.wait(), timeout=5.0)
                        lk = await _wait_for_specific_blocking_pair(
                            observer_eng, waiter_pids=waiter_pids, holder_pids=holder_pids, timeout_seconds=5.0
                        )
                        self.assertEqual(h_sql[0], lk["holder_pid"])
                        print(f"F-03 place-vs-preview (preview_first={preview_first}) lock: {lk}")
                        rel_ev.set()
                        res_h = await asyncio.wait_for(th, timeout=5.0)
                        res_w = await asyncio.wait_for(tw, timeout=5.0)
                    finally:
                        await _cleanup_tasks(th, tw, gates=(rel_ev,))

                    snap_pp = await self._snapshot_state(sf, u_pp)
                    if preview_first:
                        self.assertIsInstance(res_h, OrderPreviewResponse)
                        self.assertIsInstance(res_w, AppError)
                        self.assertEqual((res_w.status_code, res_w.code), (409, "CONFIRMATION_EXPIRED"))  # type: ignore[union-attr]
                        self.assertEqual(snap_pp["orders"], [])
                    else:
                        self.assertIsInstance(res_h, OrderPlaceResponse)
                        self.assertIsInstance(res_w, AppError)
                        self.assertEqual((res_w.status_code, res_w.code), (422, "EMPTY_CART"))  # type: ignore[union-attr]
                        self.assertEqual(len(snap_pp["orders"]), 1)  # type: ignore[arg-type]

                await _run_place_vs_preview(preview_first=True)
                await _run_place_vs_preview(preview_first=False)

                # 8. Expiry while waiting on held profile, cart, and confirmation locks (participant PID evidence)
                for lock_label, lock_sql in (
                    ("profile_lock", "SELECT user_id FROM user_profiles WHERE user_id = :id FOR UPDATE"),
                    ("cart_lock", "SELECT id FROM carts WHERE user_id = :id AND status = 'ACTIVE' FOR UPDATE"),
                    ("confirmation_lock", "SELECT confirmation_id FROM order_confirmations WHERE confirmation_id = :id FOR UPDATE"),
                ):
                    u_lk = await self._create_user(sf, budget_max=5000)
                    async with sf() as s:
                        await add_to_cart(s, u_lk, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        p_lk = await preview_order(s, u_lk, now=_OPEN_DAY_IST)
                    async with sf() as s:
                        await record_consent(
                            s, u_lk, p_lk.confirmation_id,
                            OrderConsentRequest(step=1, order_fingerprint=p_lk.order_fingerprint, total_amount=p_lk.total_amount),
                            now=_OPEN_DAY_IST,
                        )
                    # Set expiry slightly in the future so it is valid while holder holds lock, then wait for DB clock to pass it
                    async with eng_upd_conn(setup_eng) as conn:
                        await conn.execute(
                            update(OrderConfirmation)
                            .where(OrderConfirmation.confirmation_id == p_lk.confirmation_id)
                            .values(expires_at=text("clock_timestamp() + INTERVAL '80 milliseconds'"))
                        )
                    holder_pids.clear()
                    waiter_pids.clear()
                    held_ev = asyncio.Event()
                    rel_lk_ev = asyncio.Event()
                    target_id = p_lk.confirmation_id if lock_label == "confirmation_lock" else u_lk

                    async def _hold_row_lock():
                        async with holder_sf() as raw_s:
                            async with raw_s.begin():
                                await raw_s.execute(text(lock_sql), {"id": target_id})
                                held_ev.set()
                                # Keep holding until PostgreSQL clock_timestamp() crosses expires_at
                                async with asyncio.timeout(5.0):
                                    while True:
                                        crossed = (
                                            await raw_s.execute(
                                                text(
                                                    "SELECT clock_timestamp() >= expires_at "
                                                    "FROM order_confirmations WHERE confirmation_id = :cid"
                                                ),
                                                {"cid": p_lk.confirmation_id},
                                            )
                                        ).scalar_one()
                                        if crossed:
                                            break
                                        await asyncio.sleep(0.01)
                                await asyncio.wait_for(rel_lk_ev.wait(), timeout=5.0)

                    async def _wait_place_expire():
                        await asyncio.wait_for(held_ev.wait(), timeout=5.0)
                        async with waiter_sf() as s:
                            return await place_order(s, u_lk, OrderPlaceRequest(confirmation_id=p_lk.confirmation_id), now=_OPEN_DAY_IST)

                    t_hd = asyncio.create_task(_hold_row_lock())
                    t_wt = asyncio.create_task(_wait_place_expire())
                    try:
                        await asyncio.wait_for(held_ev.wait(), timeout=5.0)
                        lk_exp = await _wait_for_specific_blocking_pair(
                            observer_eng, waiter_pids=waiter_pids, holder_pids=holder_pids, timeout_seconds=5.0
                        )
                        print(f"F-03 expiry-under-{lock_label} exact lock: {lk_exp}")
                        rel_lk_ev.set()
                        await asyncio.wait_for(t_hd, timeout=5.0)
                        with self.assertRaises(AppError, msg=lock_label) as ctx_exp_lk:
                            await asyncio.wait_for(t_wt, timeout=5.0)
                    finally:
                        await _cleanup_tasks(t_hd, t_wt, gates=(rel_lk_ev,))
                    self.assertEqual((ctx_exp_lk.exception.status_code, ctx_exp_lk.exception.code), (409, "CONFIRMATION_EXPIRED"), lock_label)
                    self.assertEqual((await self._snapshot_state(sf, u_lk))["orders"], [], lock_label)
            finally:
                await asyncio.gather(
                    waiter_eng.dispose(),
                    holder_eng.dispose(),
                    setup_eng.dispose(),
                    observer_eng.dispose(),
                    return_exceptions=True,
                )

        asyncio.run(_run())

    def test_13_f01_write_time_expiry_placement_and_consents(self) -> None:
        """F-01: Verify PostgreSQL clock_timestamp() CTE rejects expired placement, step-1, and step-2 writes."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url, pool_size=3, max_overflow=2)
            obs_eng = create_async_engine(self.test_url, pool_size=1, max_overflow=0)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            captured_cte_sql: list[str] = []

            def _capture_cte(_conn, _cursor, statement, _params, _ctx, _execmany) -> None:
                if "WITH CLK AS MATERIALIZED" in statement.upper():
                    captured_cte_sql.append(" ".join(statement.split()))

            async def _wait_until_db_expired(cid: UUID) -> None:
                async with asyncio.timeout(5.0):
                    while True:
                        async with obs_eng.connect() as c:
                            crossed = (
                                await c.execute(
                                    text(
                                        "SELECT clock_timestamp() >= expires_at "
                                        "FROM order_confirmations WHERE confirmation_id = :cid"
                                    ),
                                    {"cid": cid},
                                )
                            ).scalar_one()
                        if crossed:
                            return
                        await asyncio.sleep(0.01)

            event.listen(eng.sync_engine, "before_cursor_execute", _capture_cte)
            try:
                u_other = await self._create_user(sf, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u_other, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    other_prev = await preview_order(s, u_other, now=_OPEN_DAY_IST)
                other_before = await self._snapshot_state(sf, u_other)

                # Test A: Placement expires AFTER validation & Order/OrderItem/OrderEvent INSERT, before claim UPDATE
                u_a = await self._create_user(sf, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u_a, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p_a = await preview_order(s, u_a, now=_OPEN_DAY_IST)
                async with sf() as s:
                    await record_consent(
                        s, u_a, p_a.confirmation_id,
                        OrderConsentRequest(step=1, order_fingerprint=p_a.order_fingerprint, total_amount=p_a.total_amount),
                        now=_OPEN_DAY_IST,
                    )
                before_a = await self._snapshot_state(sf, u_a)
                async with eng_upd_conn(eng) as conn:
                    await conn.execute(
                        update(OrderConfirmation)
                        .where(OrderConfirmation.confirmation_id == p_a.confirmation_id)
                        .values(expires_at=text("clock_timestamp() + INTERVAL '100 milliseconds'"))
                    )
                exp_a = (await self._snapshot_state(sf, u_a))["confs"][0].expires_at  # type: ignore[index]

                class _PauseBeforeGuardedClaim:
                    def __init__(self, inner: AsyncSession) -> None:
                        self._inner = inner
                        self.paused = False

                    def __getattr__(self, name: str):
                        return getattr(self._inner, name)

                    async def execute(self, statement, *args, **kwargs):
                        if not self.paused and "WITH CLK AS MATERIALIZED" in str(statement).upper():
                            self.paused = True
                            # Verify Order/OrderItem/OrderEvent genuinely flushed inside the tx before claim
                            cnt_o = (await self._inner.execute(select(func.count(Order.id)).where(Order.confirmation_id == p_a.confirmation_id))).scalar_one()
                            cnt_i = (await self._inner.execute(select(func.count(OrderItem.id)))).scalar_one()
                            cnt_e = (await self._inner.execute(select(func.count(OrderEvent.id)))).scalar_one()
                            if (cnt_o, cnt_i, cnt_e) != (1, 1, 1):
                                raise AssertionError(f"Expected in-tx (1,1,1) before claim, got {(cnt_o, cnt_i, cnt_e)}")
                            await _wait_until_db_expired(p_a.confirmation_id)
                        return await self._inner.execute(statement, *args, **kwargs)

                captured_cte_sql.clear()
                async with sf() as raw_s:
                    proxy_a = _PauseBeforeGuardedClaim(raw_s)
                    with self.assertRaises(AppError) as ctx_a:
                        await place_order(proxy_a, u_a, OrderPlaceRequest(confirmation_id=p_a.confirmation_id), now=_OPEN_DAY_IST)  # type: ignore[arg-type]
                self.assertTrue(proxy_a.paused)
                self.assertEqual((ctx_a.exception.status_code, ctx_a.exception.code), (409, "CONFIRMATION_EXPIRED"))
                after_a = await self._snapshot_state(sf, u_a)
                self.assertEqual(after_a["orders"], [])
                self.assertEqual(after_a["items"], before_a["items"])
                self.assertEqual(after_a["carts"][0].version, before_a["carts"][0].version)  # type: ignore[index]
                self.assertEqual(after_a["carts"][0].updated_at, before_a["carts"][0].updated_at)  # type: ignore[index]
                self.assertEqual(after_a["carts"][0].restaurant_id, before_a["carts"][0].restaurant_id)  # type: ignore[index]
                conf_a: OrderConfirmation = after_a["confs"][0]  # type: ignore[index]
                self.assertEqual(conf_a.status, ConfirmationStatusEnum.PENDING)
                self.assertEqual(conf_a.first_consented_at, before_a["confs"][0].first_consented_at)  # type: ignore[index]
                self.assertEqual(conf_a.consent_channel, "rest_consent")
                self.assertEqual(conf_a.expires_at, exp_a)
                self.assertIsNone(conf_a.consumed_at)
                self.assertIsNone(conf_a.order_id)
                print(f"F-01 Test A placement expiry rolled back; SQL={captured_cte_sql[-1]}")

                # Test B: First consent expires AFTER validation, before guarded step-1 UPDATE
                u_b = await self._create_user(sf, budget_max=5000)
                async with sf() as s:
                    await add_to_cart(s, u_b, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                async with sf() as s:
                    p_b = await preview_order(s, u_b, now=_OPEN_DAY_IST)
                async with eng_upd_conn(eng) as conn:
                    await conn.execute(
                        update(OrderConfirmation)
                        .where(OrderConfirmation.confirmation_id == p_b.confirmation_id)
                        .values(expires_at=text("clock_timestamp() + INTERVAL '100 milliseconds'"))
                    )
                exp_b = (await self._snapshot_state(sf, u_b))["confs"][0].expires_at  # type: ignore[index]

                class _PauseBeforeGuardedConsent:
                    def __init__(self, inner: AsyncSession, cid: UUID) -> None:
                        self._inner = inner
                        self._cid = cid
                        self.paused = False

                    def __getattr__(self, name: str):
                        return getattr(self._inner, name)

                    async def execute(self, statement, *args, **kwargs):
                        if not self.paused and "WITH CLK AS MATERIALIZED" in str(statement).upper():
                            self.paused = True
                            await _wait_until_db_expired(self._cid)
                        return await self._inner.execute(statement, *args, **kwargs)

                captured_cte_sql.clear()
                async with sf() as raw_s:
                    proxy_b = _PauseBeforeGuardedConsent(raw_s, p_b.confirmation_id)
                    with self.assertRaises(AppError) as ctx_b:
                        await record_consent(
                            proxy_b, u_b, p_b.confirmation_id,  # type: ignore[arg-type]
                            OrderConsentRequest(step=1, order_fingerprint=p_b.order_fingerprint, total_amount=p_b.total_amount),
                            now=_OPEN_DAY_IST,
                        )
                self.assertTrue(proxy_b.paused)
                self.assertEqual((ctx_b.exception.status_code, ctx_b.exception.code), (409, "CONFIRMATION_EXPIRED"))
                after_b = await self._snapshot_state(sf, u_b)
                conf_b: OrderConfirmation = after_b["confs"][0]  # type: ignore[index]
                self.assertIsNone(conf_b.first_consented_at)
                self.assertIsNone(conf_b.consent_channel)
                self.assertEqual(conf_b.expires_at, exp_b)
                self.assertEqual(after_b["orders"], [])
                print(f"F-01 Test B step-1 expiry rejected; SQL={captured_cte_sql[-1]}")

                # Test C: Second consent on high-value (2001) expires AFTER validation, before guarded step-2 UPDATE
                try:
                    async with eng_upd_conn(eng) as conn:
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=2001))
                    u_c = await self._create_user(sf, budget_max=5000)
                    async with sf() as s:
                        await add_to_cart(s, u_c, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        p_c = await preview_order(s, u_c, now=_OPEN_DAY_IST)
                    async with sf() as s:
                        await record_consent(
                            s, u_c, p_c.confirmation_id,
                            OrderConsentRequest(step=1, order_fingerprint=p_c.order_fingerprint, total_amount=2001),
                            now=_OPEN_DAY_IST,
                        )
                    first_c = (await self._snapshot_state(sf, u_c))["confs"][0].first_consented_at  # type: ignore[index]
                    async with eng_upd_conn(eng) as conn:
                        await conn.execute(
                            update(OrderConfirmation)
                            .where(OrderConfirmation.confirmation_id == p_c.confirmation_id)
                            .values(expires_at=text("clock_timestamp() + INTERVAL '100 milliseconds'"))
                        )
                    exp_c = (await self._snapshot_state(sf, u_c))["confs"][0].expires_at  # type: ignore[index]
                    captured_cte_sql.clear()
                    async with sf() as raw_s:
                        proxy_c = _PauseBeforeGuardedConsent(raw_s, p_c.confirmation_id)
                        with self.assertRaises(AppError) as ctx_c:
                            await record_consent(
                                proxy_c, u_c, p_c.confirmation_id,  # type: ignore[arg-type]
                                OrderConsentRequest(step=2, order_fingerprint=p_c.order_fingerprint, total_amount=2001),
                                now=_OPEN_DAY_IST,
                            )
                    self.assertTrue(proxy_c.paused)
                    self.assertEqual((ctx_c.exception.status_code, ctx_c.exception.code), (409, "CONFIRMATION_EXPIRED"))
                    after_c = await self._snapshot_state(sf, u_c)
                    conf_c: OrderConfirmation = after_c["confs"][0]  # type: ignore[index]
                    self.assertEqual(conf_c.first_consented_at, first_c)
                    self.assertEqual(conf_c.consent_channel, "rest_consent")
                    self.assertIsNone(conf_c.second_consented_at)
                    self.assertEqual(conf_c.expires_at, exp_c)
                    self.assertEqual(after_c["orders"], [])
                    print(f"F-01 Test C step-2 expiry rejected; SQL={captured_cte_sql[-1]}")
                finally:
                    async with eng_upd_conn(eng) as conn:
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                # Confirm zero orders/items/events and cross-user state untouched
                async with sf() as check_s:
                    counts = (
                        (await check_s.execute(select(func.count(Order.id)))).scalar_one(),
                        (await check_s.execute(select(func.count(OrderItem.id)))).scalar_one(),
                        (await check_s.execute(select(func.count(OrderEvent.id)))).scalar_one(),
                    )
                self.assertEqual(counts, (0, 0, 0))
                other_after = await self._snapshot_state(sf, u_other)
                self.assertEqual(other_after["items"], other_before["items"])
                self.assertEqual(other_after["confs"][0].confirmation_id, other_prev.confirmation_id)  # type: ignore[index]
                self.assertEqual(other_after["confs"][0].status, ConfirmationStatusEnum.PENDING)  # type: ignore[index]
            finally:
                event.remove(eng.sync_engine, "before_cursor_execute", _capture_cte)
                await asyncio.gather(obs_eng.dispose(), eng.dispose(), return_exceptions=True)

        asyncio.run(_run())

    def test_14_f02_consent_state_integrity_f04_snapshot_and_f06_monetary(self) -> None:
        """F-02, F-04, F-06: Invalid consent states, snapshot tampering, and monetary integer bounds."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async def _prep(price: int = 150) -> tuple[UUID, OrderPreviewResponse]:
                    if price != 150:
                        async with eng_upd_conn(eng) as conn:
                            await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=price))
                    uid = await self._create_user(sf, budget_max=5000)
                    async with sf() as s:
                        await add_to_cart(s, uid, CartItemAddRequest(dish_id="D9950", quantity=1), now=_OPEN_DAY_IST)
                    async with sf() as s:
                        pv = await preview_order(s, uid, now=_OPEN_DAY_IST)
                    return uid, pv

                # 1. F-02 DB-permitted inconsistent states rejected with 409 CONFIRMATION_INVALID (no mutation!)
                f02_cases: list[tuple[str, dict[str, object], int]] = [
                    ("null_channel_with_first", {"first_consented_at": text("created_at + INTERVAL '1 second'"), "consent_channel": None}, 150),
                    ("unknown_channel_with_first", {"first_consented_at": text("created_at + INTERVAL '1 second'"), "consent_channel": "llm_auto"}, 150),
                    ("channel_without_first", {"first_consented_at": None, "consent_channel": "rest_consent"}, 150),
                    ("first_before_created", {"first_consented_at": text("created_at - INTERVAL '1 second'"), "consent_channel": "rest_consent"}, 150),
                    ("first_at_expiry", {"first_consented_at": text("expires_at"), "consent_channel": "rest_consent"}, 150),
                    ("first_after_expiry", {"first_consented_at": text("expires_at + INTERVAL '1 second'"), "consent_channel": "rest_consent"}, 150),
                    ("future_first", {"first_consented_at": text("clock_timestamp() + INTERVAL '60 seconds'"), "consent_channel": "rest_consent"}, 150),
                    ("pending_with_consumed_at", {"consumed_at": text("clock_timestamp()")}, 150),
                    ("future_second", {"first_consented_at": text("created_at"), "second_consented_at": text("clock_timestamp() + INTERVAL '60 seconds'"), "consent_channel": "rest_consent"}, 2001),
                ]
                try:
                    for label, vals, price in f02_cases:
                        uid, pv = await _prep(price)
                        async with eng_upd_conn(eng) as conn:
                            await conn.execute(
                                update(OrderConfirmation)
                                .where(OrderConfirmation.confirmation_id == pv.confirmation_id)
                                .values(**vals)
                            )
                        before_conf = (await self._snapshot_state(sf, uid))["confs"][0]  # type: ignore[index]
                        async with sf() as s:
                            with self.assertRaises(AppError, msg=label) as ctx:
                                await place_order(s, uid, OrderPlaceRequest(confirmation_id=pv.confirmation_id), now=_OPEN_DAY_IST)
                        self.assertEqual((ctx.exception.status_code, ctx.exception.code), (409, "CONFIRMATION_INVALID"), label)
                        after_snap = await self._snapshot_state(sf, uid)
                        self.assertEqual(after_snap["orders"], [], label)
                        after_conf = after_snap["confs"][0]  # type: ignore[index]
                        self.assertEqual(after_conf.consent_channel, before_conf.consent_channel, label)
                        self.assertEqual(after_conf.first_consented_at, before_conf.first_consented_at, label)
                        if price != 150:
                            async with eng_upd_conn(eng) as conn:
                                await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                    # Invalid existing first consent during step 2 must NOT silently overwrite invalid channel
                    uid_s2, pv_s2 = await _prep(2001)
                    async with eng_upd_conn(eng) as conn:
                        await conn.execute(
                            update(OrderConfirmation)
                            .where(OrderConfirmation.confirmation_id == pv_s2.confirmation_id)
                            .values(first_consented_at=text("created_at"), consent_channel="untrusted_channel")
                        )
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx_s2_inv:
                            await record_consent(
                                s, uid_s2, pv_s2.confirmation_id,
                                OrderConsentRequest(step=2, order_fingerprint=pv_s2.order_fingerprint, total_amount=2001),
                                now=_OPEN_DAY_IST,
                            )
                    self.assertEqual((ctx_s2_inv.exception.status_code, ctx_s2_inv.exception.code), (409, "CONFIRMATION_INVALID"))
                    s2_conf: OrderConfirmation = (await self._snapshot_state(sf, uid_s2))["confs"][0]  # type: ignore[index]
                    self.assertEqual(s2_conf.consent_channel, "untrusted_channel")
                    self.assertIsNone(s2_conf.second_consented_at)
                finally:
                    async with eng_upd_conn(eng) as conn:
                        await conn.execute(update(Dish).where(Dish.id == "D9950").values(price=150))

                # Helper-level validation for DB-constraint-blocked impossible states
                now_ref = datetime.now(timezone.utc)
                base_ns = dict(
                    consumed_at=None, order_id=None, total_amount=150,
                    requires_second_confirmation=False,
                    created_at=now_ref - timedelta(seconds=10),
                    expires_at=now_ref + timedelta(seconds=100),
                    first_consented_at=None, second_consented_at=None, consent_channel=None,
                )
                for label, overrides in (
                    ("inconsistent_flag", {"total_amount": 2001, "requires_second_confirmation": False}),
                    ("second_without_first", {"total_amount": 2001, "requires_second_confirmation": True, "second_consented_at": now_ref}),
                    ("second_on_low_value", {"first_consented_at": now_ref, "second_consented_at": now_ref, "consent_channel": "rest_consent"}),
                    ("second_before_first", {"total_amount": 2001, "requires_second_confirmation": True, "first_consented_at": now_ref, "second_consented_at": now_ref - timedelta(seconds=1), "consent_channel": "rest_consent"}),
                    ("pending_with_order_id", {"order_id": uuid4()}),
                ):
                    ns = SimpleNamespace(**dict(base_ns, **overrides))
                    with self.assertRaises(AppError, msg=label) as ctx_h:
                        _validate_consent_state(ns, authoritative_now=now_ref)  # type: ignore[arg-type]
                    self.assertEqual((ctx_h.exception.status_code, ctx_h.exception.code), (409, "CONFIRMATION_INVALID"), label)
                print(f"F-02 verified: db_cases={len(f02_cases) + 1} helper_cases=5 all->409 CONFIRMATION_INVALID")

                # 2. F-04 snapshot reconciliation tampering cases
                snap_cases: list[tuple[str, dict[str, object]]] = [
                    ("empty_snapshot", {"items_snapshot": []}),
                    ("bad_keys", {"items_snapshot": [{"dish_id": "D9950", "name": "Order Veg Control", "quantity": 1}]}),
                    ("wrong_qty", {"items_snapshot": [{"dish_id": "D9950", "name": "Order Veg Control", "quantity": 2, "unit_price": 150}]}),
                    ("wrong_price", {"items_snapshot": [{"dish_id": "D9950", "name": "Order Veg Control", "quantity": 1, "unit_price": 149}]}),
                    ("duplicate_dish", {"items_snapshot": [{"dish_id": "D9950", "name": "Order Veg Control", "quantity": 1, "unit_price": 150}, {"dish_id": "D9950", "name": "Order Veg Control", "quantity": 1, "unit_price": 150}]}),
                    ("wrong_delivery_address", {"delivery_address": "Tampered Address"}),
                ]
                for label, mut in snap_cases:
                    u_sn, p_sn = await _prep(150)
                    async with sf() as s:
                        await record_consent(
                            s, u_sn, p_sn.confirmation_id,
                            OrderConsentRequest(step=1, order_fingerprint=p_sn.order_fingerprint, total_amount=150),
                            now=_OPEN_DAY_IST,
                        )
                    async with eng_upd_conn(eng) as conn:
                        await conn.execute(
                            update(OrderConfirmation)
                            .where(OrderConfirmation.confirmation_id == p_sn.confirmation_id)
                            .values(**mut)
                        )
                    async with sf() as s:
                        with self.assertRaises(AppError, msg=label) as ctx_sn:
                            await place_order(s, u_sn, OrderPlaceRequest(confirmation_id=p_sn.confirmation_id), now=_OPEN_DAY_IST)
                    self.assertEqual((ctx_sn.exception.status_code, ctx_sn.exception.code), (409, "CONFIRMATION_INVALID"), label)
                    self.assertEqual((await self._snapshot_state(sf, u_sn))["orders"], [], label)
                print(f"F-04 snapshot reconciliation verified: cases={len(snap_cases)} all->409 CONFIRMATION_INVALID")

                # 3. F-06 monetary range bounds (zero catalog edits)
                self.assertEqual(_validate_monetary_int(1, name="unit_price"), 1)
                self.assertEqual(_validate_monetary_int(PG_INT32_MAX, name="total_amount"), PG_INT32_MAX)
                for bad_m in (0, -1, True, False, "100", 1.5, PG_INT32_MAX + 1):
                    with self.assertRaises(AppError, msg=f"bad_m={bad_m!r}") as ctx_m:
                        _validate_monetary_int(bad_m, name="total_amount")
                    self.assertEqual((ctx_m.exception.status_code, ctx_m.exception.code), (422, "VALIDATION"))
                # Line/cumulative overflow via _compute_validated_total
                overflow_pair = (SimpleNamespace(quantity=2), SimpleNamespace(id="D_OVF", price=PG_INT32_MAX))
                with self.assertRaises(AppError) as ctx_ovf:
                    _compute_validated_total([overflow_pair])  # type: ignore[list-item]
                self.assertEqual((ctx_ovf.exception.status_code, ctx_ovf.exception.code), (422, "VALIDATION"))
                print(f"F-06 monetary bounds verified: max={PG_INT32_MAX} overflow_rejected=True")
            finally:
                await eng.dispose()

        asyncio.run(_run())


def eng_upd_conn(eng):
    class _Ctx:
        async def __aenter__(self_inner):
            self_inner.cm = eng.begin()
            conn = await self_inner.cm.__aenter__()
            await _verify_connected_test_db(conn)
            return conn

        async def __aexit__(self_inner, exc_type, exc, tb):
            return await self_inner.cm.__aexit__(exc_type, exc, tb)

    return _Ctx()


if __name__ == "__main__":
    unittest.main()
