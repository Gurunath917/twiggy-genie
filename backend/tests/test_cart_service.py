import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg
from pydantic import ValidationError
from sqlalchemy import delete, event, exists, select, text, update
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
    OrderConfirmation,
    Restaurant,
    User,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from app.schemas.cart import (  # noqa: E402
    CartItemAddRequest,
    CartItemOut,
    CartItemUpdateRequest,
    CartResponse,
    CartRestaurantOut,
    CartViolationOut,
    CartWarningOut,
)
from app.schemas.profile import PG_INT32_MAX, ProfileUpdateRequest  # noqa: E402
from app.services.availability import IST  # noqa: E402
from app.services.cart_service import (  # noqa: E402
    add_to_cart,
    clear_cart,
    get_cart,
    remove_cart_item,
    update_cart_item,
)
from app.services.compatibility import (  # noqa: E402
    DishViolation,
    evaluate_dish_violations,
    is_dish_compatible,
    resolve_compatibility_policy,
)
from app.services.profile_service import update_user_profile  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

_OPEN_DAY_IST = datetime(2026, 6, 15, 19, 30, tzinfo=IST)  # 19:30 IST (R001/R002/R010 open)
_EARLY_MORNING_IST = datetime(2026, 6, 15, 5, 0, tzinfo=IST)  # 05:00 IST (R001/R002 closed)
_OVERNIGHT_LATE_IST = datetime(2026, 6, 15, 23, 0, tzinfo=IST)  # R010 18:00-02:00 open
_OVERNIGHT_EARLY_IST = datetime(2026, 6, 16, 1, 0, tzinfo=IST)  # R010 18:00-02:00 open
_OVERNIGHT_CLOSED_IST = datetime(2026, 6, 16, 2, 0, tzinfo=IST)  # R010 closed (exclusive end)

_WRITE_SQL_KEYWORDS = frozenset(
    {"INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE", "ALTER", "DROP", "CREATE"}
)


class _InjectedRollbackError(RuntimeError):
    """Sentinel exception for verifying atomic mid-transaction rollbacks."""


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


async def _wait_for_blocking_pair(
    engine, timeout_seconds: float = 5.0
) -> list[tuple[int, list[int], str]]:
    """Poll pg_locks/pg_stat_activity until a real backend block appears on current_database()."""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    stmt = text(
        "SELECT a.pid, pg_blocking_pids(a.pid) AS blockers, l.locktype "
        "FROM pg_stat_activity a "
        "JOIN pg_locks l ON l.pid = a.pid "
        "WHERE a.datname = current_database() "
        "AND NOT l.granted "
        "AND cardinality(pg_blocking_pids(a.pid)) > 0"
    )
    while asyncio.get_running_loop().time() < deadline:
        async with engine.connect() as conn:
            rows = [
                (int(r.pid), [int(p) for p in r.blockers], str(r.locktype))
                for r in (await conn.execute(stmt)).all()
            ]
        if rows:
            return rows
        await asyncio.sleep(0.02)
    raise AssertionError("Timed out waiting for PostgreSQL lock contention in pg_locks.")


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


class _PauseAfterStatementSession:
    """Minimal proxy wrapping an AsyncSession to pause deterministically after a matching SQL event."""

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
    """Minimal proxy wrapping an AsyncSession to inject a failure right after matching DML executes."""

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


class TestCartUnits(unittest.TestCase):
    """Pure unit tests (no DB) for structured violations and strict cart request/response schemas."""

    def test_01_evaluate_dish_violations_matrix_and_parity(self) -> None:
        allergen_cases = (
            [],
            ["peanut"],
            ["egg"],
            ["gluten", "peanut", "tree_nut"],
            ["tree_nut", "gluten", "peanut"],
        )
        user_allergen_cases = (
            set(),
            {"peanut"},
            {"egg"},
            {"tree_nut", "peanut", "gluten"},
        )
        for diet in DietEnum:
            for veg_type in VegTypeEnum:
                for jain_friendly in (False, True):
                    for dish_allergens in allergen_cases:
                        for user_allergens in user_allergen_cases:
                            violations = evaluate_dish_violations(
                                dish_id="D9930",
                                dish_veg_type=veg_type,
                                dish_jain_friendly=jain_friendly,
                                dish_allergens=dish_allergens,
                                diet=diet,
                                user_allergens=user_allergens,
                            )
                            policy = resolve_compatibility_policy(
                                diet=diet, profile_allergens=user_allergens
                            )
                            expected_ok = is_dish_compatible(
                                veg_type, jain_friendly, dish_allergens, policy
                            )
                            self.assertEqual(
                                len(violations) == 0,
                                expected_ok,
                                f"Parity mismatch: diet={diet} veg={veg_type} "
                                f"jain={jain_friendly} dish_a={dish_allergens} user_a={user_allergens}",
                            )
                            if len(violations) == 2:
                                self.assertEqual(
                                    [v.code for v in violations],
                                    ["DIET_VIOLATION", "ALLERGEN_VIOLATION"],
                                )

        # Multiple allergens: singular 'allergen' + complete sorted 'allergens' list
        multi = evaluate_dish_violations(
            dish_id="D9933",
            dish_veg_type=VegTypeEnum.VEG,
            dish_jain_friendly=False,
            dish_allergens=["tree_nut", "peanut", "gluten"],
            diet=DietEnum.NONVEG,
            user_allergens={"tree_nut", "gluten", "peanut"},
        )
        self.assertEqual(len(multi), 1)
        self.assertIsInstance(multi[0], DishViolation)
        self.assertEqual(multi[0].code, "ALLERGEN_VIOLATION")
        self.assertEqual(multi[0].details["allergen"], "gluten")
        self.assertEqual(
            multi[0].details["allergens"], ["gluten", "peanut", "tree_nut"]
        )

        # Conservative egg-category exclusion without explicit dish_allergens tag
        untagged_egg = evaluate_dish_violations(
            dish_id="D9931",
            dish_veg_type=VegTypeEnum.EGG,
            dish_jain_friendly=False,
            dish_allergens=[],
            diet=DietEnum.EGG,
            user_allergens={"egg"},
        )
        self.assertEqual(len(untagged_egg), 1)
        self.assertEqual(untagged_egg[0].code, "ALLERGEN_VIOLATION")
        self.assertEqual(untagged_egg[0].details["allergen"], "egg")
        self.assertEqual(untagged_egg[0].details["allergens"], ["egg"])

        # Explicit egg allergen on a veg dish vs clean veg control
        explicit_egg_on_veg = evaluate_dish_violations(
            dish_id="D9932",
            dish_veg_type=VegTypeEnum.VEG,
            dish_jain_friendly=False,
            dish_allergens=["egg"],
            diet=DietEnum.VEG,
            user_allergens={"egg"},
        )
        self.assertEqual([v.code for v in explicit_egg_on_veg], ["ALLERGEN_VIOLATION"])
        self.assertEqual(explicit_egg_on_veg[0].details["allergens"], ["egg"])

        clean_veg = evaluate_dish_violations(
            dish_id="D9930",
            dish_veg_type=VegTypeEnum.VEG,
            dish_jain_friendly=False,
            dish_allergens=[],
            diet=DietEnum.VEG,
            user_allergens={"egg"},
        )
        self.assertEqual(clean_veg, [])

        # Combined diet + allergen violation deterministic ordering
        both = evaluate_dish_violations(
            dish_id="D9934",
            dish_veg_type=VegTypeEnum.NONVEG,
            dish_jain_friendly=False,
            dish_allergens=["tree_nut", "peanut"],
            diet=DietEnum.JAIN,
            user_allergens={"peanut", "tree_nut"},
        )
        self.assertEqual([v.code for v in both], ["DIET_VIOLATION", "ALLERGEN_VIOLATION"])
        self.assertEqual(both[1].details["allergen"], "peanut")
        self.assertEqual(both[1].details["allergens"], ["peanut", "tree_nut"])

    def test_02_cart_request_and_response_schemas_strict_validation(self) -> None:
        # Valid CartItemAddRequest defaults and boundaries
        req_default = CartItemAddRequest(dish_id="D0001")
        self.assertEqual(req_default.dish_id, "D0001")
        self.assertEqual(req_default.quantity, 1)
        self.assertIsNone(req_default.budget)
        self.assertFalse(req_default.confirm_switch)

        req_max = CartItemAddRequest(
            dish_id="D9999", quantity=50, budget=PG_INT32_MAX, confirm_switch=True
        )
        self.assertEqual(req_max.quantity, 50)
        self.assertEqual(req_max.budget, PG_INT32_MAX)
        self.assertTrue(req_max.confirm_switch)

        # Invalid CartItemAddRequest cases including extra="forbid"
        for bad_payload in (
            {"dish_id": "d0001"},
            {"dish_id": "D001"},
            {"dish_id": "D00001"},
            {"dish_id": "D0001\x00"},
            {"dish_id": "R001"},
            {"dish_id": ""},
            {"dish_id": 123},
            {"dish_id": "D0001", "quantity": 0},
            {"dish_id": "D0001", "quantity": -1},
            {"dish_id": "D0001", "quantity": 51},
            {"dish_id": "D0001", "quantity": True},
            {"dish_id": "D0001", "quantity": False},
            {"dish_id": "D0001", "quantity": "2"},
            {"dish_id": "D0001", "quantity": 2.0},
            {"dish_id": "D0001", "quantity": None},
            {"dish_id": "D0001", "budget": 0},
            {"dish_id": "D0001", "budget": -10},
            {"dish_id": "D0001", "budget": PG_INT32_MAX + 1},
            {"dish_id": "D0001", "budget": True},
            {"dish_id": "D0001", "budget": False},
            {"dish_id": "D0001", "budget": "300"},
            {"dish_id": "D0001", "budget": 300.0},
            {"dish_id": "D0001", "confirm_switch": "true"},
            {"dish_id": "D0001", "confirm_switch": 1},
            {"dish_id": "D0001", "confirm_switch": 0},
            {"dish_id": "D0001", "confirm_switch": None},
            {"dish_id": "D0001", "user_id": str(uuid4())},
            {"dish_id": "D0001", "cart_id": str(uuid4())},
            {"dish_id": "D0001", "restaurant_id": "R001"},
            {"dish_id": "D0001", "unit_price": 1},
            {"dish_id": "D0001", "unit_price_snapshot": 1},
            {"dish_id": "D0001", "subtotal": 1},
            {"dish_id": "D0001", "version": 99},
            {"dish_id": "D0001", "warnings": []},
            {"dish_id": "D0001", "violations": []},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad_payload}"):
                CartItemAddRequest(**bad_payload)  # type: ignore[arg-type]

        # Valid and invalid CartItemUpdateRequest
        for ok_qty in (0, 1, 50):
            self.assertEqual(CartItemUpdateRequest(quantity=ok_qty).quantity, ok_qty)

        for bad_update in (
            {"quantity": -1},
            {"quantity": 51},
            {"quantity": True},
            {"quantity": False},
            {"quantity": "1"},
            {"quantity": 1.0},
            {"quantity": None},
            {"quantity": 2, "unit_price": 1},
            {"quantity": 2, "version": 1},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad_update}"):
                CartItemUpdateRequest(**bad_update)  # type: ignore[arg-type]

        # Explicit response schema field allowlists
        self.assertEqual(
            set(CartResponse.model_fields.keys()),
            {"restaurant", "items", "subtotal", "warnings", "version"},
        )
        self.assertEqual(
            set(CartRestaurantOut.model_fields.keys()),
            {"id", "name", "is_open"},
        )
        self.assertEqual(
            set(CartItemOut.model_fields.keys()),
            {"dish_id", "name", "quantity", "unit_price", "veg_type", "allergens", "violations"},
        )
        self.assertEqual(
            set(CartViolationOut.model_fields.keys()),
            {"code", "message", "details"},
        )
        self.assertEqual(
            set(CartWarningOut.model_fields.keys()),
            {"code", "message"},
        )


class TestCartServiceIntegration(unittest.TestCase):
    """M3 Part A transactional cart service integration, rollback, error, and concurrency tests."""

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
                    # Disjoint synthetic restaurant/dishes for egg, multi-allergen, and mutation tests
                    s.add(
                        Restaurant(
                            id="R930",
                            name="Synthetic Cart Test Kitchen",
                            city="Bengaluru",
                            cuisine="South Indian",
                            description="Synthetic restaurant for M3 cart tests.",
                            rating=4.5,
                            price_band=2,
                            is_open=True,
                            open_hours="06:00-23:00",
                            lat=12.9716,
                            lng=77.5946,
                        )
                    )
                    s.add_all(
                        [
                            Dish(
                                id="D9930",
                                restaurant_id="R930",
                                name="Clean Veg Control",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=1,
                                price=150,
                                prep_minutes=10,
                                rating=4.2,
                            ),
                            Dish(
                                id="D9931",
                                restaurant_id="R930",
                                name="Untagged Egg Dish",
                                veg_type=VegTypeEnum.EGG,
                                jain_friendly=False,
                                spice_level=2,
                                price=180,
                                prep_minutes=12,
                                rating=4.0,
                            ),
                            Dish(
                                id="D9932",
                                restaurant_id="R930",
                                name="Veg Dish With Explicit Egg",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=1,
                                price=200,
                                prep_minutes=12,
                                rating=4.1,
                            ),
                            Dish(
                                id="D9933",
                                restaurant_id="R930",
                                name="Multi Allergen Veg Dish",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=2,
                                price=220,
                                prep_minutes=15,
                                rating=4.3,
                            ),
                            Dish(
                                id="D9934",
                                restaurant_id="R930",
                                name="Nonveg Peanut TreeNut Dish",
                                veg_type=VegTypeEnum.NONVEG,
                                jain_friendly=False,
                                spice_level=3,
                                price=250,
                                prep_minutes=18,
                                rating=4.4,
                            ),
                            Dish(
                                id="D9935",
                                restaurant_id="R930",
                                name="Clean Jain Control",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=True,
                                spice_level=0,
                                price=190,
                                prep_minutes=10,
                                rating=4.6,
                            ),
                        ]
                    )
                    await s.flush()
                    s.add_all(
                        [
                            DishAllergen(dish_id="D9932", allergen_code="egg"),
                            DishAllergen(dish_id="D9933", allergen_code="peanut"),
                            DishAllergen(dish_id="D9933", allergen_code="gluten"),
                            DishAllergen(dish_id="D9934", allergen_code="peanut"),
                            DishAllergen(dish_id="D9934", allergen_code="tree_nut"),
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
        asyncio.run(self._clean_user_and_cart_rows())

    async def _clean_user_and_cart_rows(self) -> None:
        validated_url = validate_test_database_url(self.test_url)
        eng = create_async_engine(validated_url)
        try:
            async with eng.begin() as conn:
                await _verify_connected_test_db(conn)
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
    ) -> UUID:
        uid = uuid4()
        async with sf() as s:
            async with s.begin():
                await _verify_connected_test_db(s)
                s.add(
                    User(
                        id=uid,
                        username=f"cart_u_{uid.hex[:12]}",
                        password_hash="synthetic-argon2id-placeholder-hash",
                    )
                )
                s.add(
                    UserProfile(
                        user_id=uid,
                        diet=diet,
                        city=city,
                        budget_max=budget_max,
                        address_line="12 MG Road",
                        lat=12.97,
                        lng=77.59,
                    )
                )
                await s.flush()
                for code in allergens or []:
                    s.add(UserAllergen(user_id=uid, allergen_code=code))
        return uid

    async def _insert_confirmation(
        self,
        sf: async_sessionmaker[AsyncSession],
        *,
        user_id: UUID,
        cart_id: UUID,
        cart_version: int,
        restaurant_id: str,
        status: ConfirmationStatusEnum,
    ) -> UUID:
        cid = uuid4()
        now = datetime.now(timezone.utc)
        async with sf() as s:
            async with s.begin():
                await _verify_connected_test_db(s)
                s.add(
                    OrderConfirmation(
                        confirmation_id=cid,
                        user_id=user_id,
                        cart_id=cart_id,
                        cart_version=cart_version,
                        order_fingerprint="a" * 64,
                        restaurant_id=restaurant_id,
                        items_snapshot=[
                            {
                                "dish_id": "D0001",
                                "name": "Mysore Masala Dosa",
                                "quantity": 1,
                                "unit_price": 343,
                            }
                        ],
                        total_amount=343,
                        eta_minutes=25,
                        eta_source=EtaSourceEnum.CITY_CENTROID,
                        eta_is_estimated=True,
                        delivery_address="12 MG Road",
                        delivery_lat=12.97,
                        delivery_lng=77.59,
                        requires_second_confirmation=False,
                        status=status,
                        expires_at=now + timedelta(minutes=10),
                        consumed_at=now if status == ConfirmationStatusEnum.CONSUMED else None,
                    )
                )
        return cid

    async def _snapshot_cart_db(
        self, sf: async_sessionmaker[AsyncSession], user_id: UUID
    ) -> dict[str, object]:
        async with sf() as s:
            async with s.begin():
                carts = (
                    await s.execute(select(Cart).where(Cart.user_id == user_id))
                ).scalars().all()
                if not carts:
                    return {"carts": [], "items": [], "confirmations": {}}
                cart = carts[0]
                items = (
                    await s.execute(
                        select(CartItem)
                        .where(CartItem.cart_id == cart.id)
                        .order_by(CartItem.dish_id.asc())
                    )
                ).scalars().all()
                confs = (
                    await s.execute(
                        select(OrderConfirmation).where(
                            OrderConfirmation.cart_id == cart.id
                        )
                    )
                ).scalars().all()
                return {
                    "carts": [
                        {
                            "id": c.id,
                            "restaurant_id": c.restaurant_id,
                            "status": c.status,
                            "version": int(c.version),
                        }
                        for c in carts
                    ],
                    "items": [
                        (str(i.dish_id), int(i.quantity), int(i.unit_price_snapshot))
                        for i in items
                    ],
                    "confirmations": {c.confirmation_id: c.status for c in confs},
                }

    def test_01_normal_lifecycle_duplicates_snapshots_and_budget(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                uid = await self._create_user(sf, diet=DietEnum.NONVEG, budget_max=1000)

                # Absent cart returns empty payload with version=0 and creates no row
                async with sf() as s:
                    empty = await get_cart(s, uid, now=_OPEN_DAY_IST)
                self.assertEqual(
                    empty.model_dump(),
                    {
                        "restaurant": None,
                        "items": [],
                        "subtotal": 0,
                        "warnings": [],
                        "version": 0,
                    },
                )
                self.assertEqual((await self._snapshot_cart_db(sf, uid))["carts"], [])

                # First add creates cart with version=1
                async with sf() as s:
                    c1 = await add_to_cart(
                        s, uid, CartItemAddRequest(dish_id="D0001", quantity=2), now=_OPEN_DAY_IST
                    )
                self.assertEqual(c1.version, 1)
                self.assertEqual(c1.restaurant.id, "R001")  # type: ignore[union-attr]
                self.assertTrue(c1.restaurant.is_open)  # type: ignore[union-attr]
                self.assertEqual(c1.subtotal, 686)
                self.assertEqual(c1.warnings, [])
                self.assertEqual([(i.dish_id, i.quantity, i.unit_price) for i in c1.items], [("D0001", 2, 343)])

                # Duplicate POST is additive (2 + 3 = 5), triggers soft BUDGET_WARNING (>1000)
                async with sf() as s:
                    c2 = await add_to_cart(
                        s, uid, CartItemAddRequest(dish_id="D0001", quantity=3), now=_OPEN_DAY_IST
                    )
                self.assertEqual(c2.version, 2)
                self.assertEqual(c2.subtotal, 1715)
                self.assertEqual(c2.items[0].quantity, 5)
                self.assertEqual([w.code for w in c2.warnings], ["BUDGET_WARNING"])

                # Request budget override (looser than subtotal -> clears warning; tighter -> adds warning)
                async with sf() as s:
                    c_looser = await get_cart(s, uid, budget=2000, now=_OPEN_DAY_IST)
                    c_tight = await add_to_cart(
                        s,
                        uid,
                        CartItemAddRequest(dish_id="D0001", quantity=1, budget=1500),
                        now=_OPEN_DAY_IST,
                    )
                self.assertEqual(c_looser.warnings, [])
                self.assertEqual([w.code for w in c_tight.warnings], ["BUDGET_WARNING"])
                self.assertIn("1500", c_tight.warnings[0].message)
                self.assertEqual(c_tight.version, 3)
                self.assertEqual(c_tight.items[0].quantity, 6)

                # Invalid service-layer budget override rejected cleanly
                for bad_budget in (0, -5, True, "100"):
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await get_cart(s, uid, budget=bad_budget, now=_OPEN_DAY_IST)  # type: ignore[arg-type]
                    self.assertEqual(ctx.exception.status_code, 422)
                    self.assertEqual(ctx.exception.code, "VALIDATION")

                # Max additive quantity 50 enforced (6 + 44 = 50 OK; +1 rejected without version bump)
                async with sf() as s:
                    c_50 = await add_to_cart(
                        s, uid, CartItemAddRequest(dish_id="D0001", quantity=44), now=_OPEN_DAY_IST
                    )
                self.assertEqual(c_50.items[0].quantity, 50)
                self.assertEqual(c_50.version, 4)

                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, uid, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                        )
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "QUANTITY_LIMIT")
                snap = await self._snapshot_cart_db(sf, uid)
                self.assertEqual(snap["carts"][0]["version"], 4)  # type: ignore[index]
                self.assertEqual(snap["items"], [("D0001", 50, 343)])

                # Distinct duplicate-name dishes stay separate by dish_id (D0014 & D0016, D0015 & D0024)
                for did in ("D0014", "D0016", "D0015", "D0024"):
                    async with sf() as s:
                        await add_to_cart(
                            s, uid, CartItemAddRequest(dish_id=did, quantity=1), now=_OPEN_DAY_IST
                        )
                async with sf() as s:
                    c_dup_names = await get_cart(s, uid, now=_OPEN_DAY_IST)
                self.assertEqual(
                    [i.dish_id for i in c_dup_names.items],
                    ["D0001", "D0014", "D0015", "D0016", "D0024"],
                )
                self.assertEqual(c_dup_names.version, 8)
                self.assertEqual(
                    c_dup_names.subtotal,
                    50 * 343 + 343 + 286 + 286 + 343,
                )

                # Identical PATCH quantity is a no-op (preserves version and PENDING confirmation)
                cart_id = snap["carts"][0]["id"]  # type: ignore[index]
                pending_cid = await self._insert_confirmation(
                    sf,
                    user_id=uid,
                    cart_id=cart_id,
                    cart_version=8,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.PENDING,
                )
                async with sf() as s:
                    c_noop = await update_cart_item(
                        s, uid, "D0014", CartItemUpdateRequest(quantity=1), now=_OPEN_DAY_IST
                    )
                self.assertEqual(c_noop.version, 8)
                self.assertEqual(
                    (await self._snapshot_cart_db(sf, uid))["confirmations"][pending_cid],  # type: ignore[index]
                    ConfirmationStatusEnum.PENDING,
                )

                # PATCH replaces quantity and expires PENDING confirmation
                async with sf() as s:
                    c_upd = await update_cart_item(
                        s, uid, "D0014", CartItemUpdateRequest(quantity=3), now=_OPEN_DAY_IST
                    )
                self.assertEqual(c_upd.version, 9)
                self.assertEqual(
                    next(i.quantity for i in c_upd.items if i.dish_id == "D0014"), 3
                )
                self.assertEqual(
                    (await self._snapshot_cart_db(sf, uid))["confirmations"][pending_cid],  # type: ignore[index]
                    ConfirmationStatusEnum.EXPIRED,
                )

                # Clear cart resets restaurant_id=NULL, preserves cart row & version, expires PENDING; repeat clear is no-op
                clear_pend = await self._insert_confirmation(
                    sf,
                    user_id=uid,
                    cart_id=cart_id,
                    cart_version=9,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.PENDING,
                )
                async with sf() as s:
                    await clear_cart(s, uid)
                cleared = await self._snapshot_cart_db(sf, uid)
                self.assertIsNone(cleared["carts"][0]["restaurant_id"])  # type: ignore[index]
                self.assertEqual(cleared["carts"][0]["version"], 10)  # type: ignore[index]
                self.assertEqual(cleared["items"], [])
                self.assertEqual(
                    cleared["confirmations"][clear_pend],  # type: ignore[index]
                    ConfirmationStatusEnum.EXPIRED,
                )

                async with sf() as s:
                    empty_persisted = await get_cart(s, uid, now=_OPEN_DAY_IST)
                self.assertEqual(empty_persisted.version, 10)
                self.assertIsNone(empty_persisted.restaurant)

                async with sf() as s:
                    await clear_cart(s, uid)
                self.assertEqual(
                    (await self._snapshot_cart_db(sf, uid))["carts"][0]["version"],  # type: ignore[index]
                    10,
                )

                # Removing final item via PATCH quantity=0 and via remove_cart_item resets restaurant_id=NULL
                async with sf() as s:
                    await add_to_cart(
                        s, uid, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                    )
                    c_zero = await update_cart_item(
                        s, uid, "D0001", CartItemUpdateRequest(quantity=0), now=_OPEN_DAY_IST
                    )
                self.assertEqual(c_zero.version, 12)
                self.assertEqual(c_zero.items, [])
                self.assertIsNone(c_zero.restaurant)
                self.assertIsNone(
                    (await self._snapshot_cart_db(sf, uid))["carts"][0]["restaurant_id"]  # type: ignore[index]
                )

                async with sf() as s:
                    await add_to_cart(
                        s, uid, CartItemAddRequest(dish_id="D9930", quantity=1), now=_OPEN_DAY_IST
                    )
                # Mutate live price of synthetic D9930 and prove unit_price_snapshot stays 150
                dup_pend = await self._insert_confirmation(
                    sf,
                    user_id=uid,
                    cart_id=cart_id,
                    cart_version=13,
                    restaurant_id="R930",
                    status=ConfirmationStatusEnum.PENDING,
                )
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(
                            update(Dish).where(Dish.id == "D9930").values(price=999)
                        )
                    async with sf() as s:
                        c_dup_snap = await add_to_cart(
                            s, uid, CartItemAddRequest(dish_id="D9930", quantity=2), now=_OPEN_DAY_IST
                        )
                    self.assertEqual(c_dup_snap.items[0].unit_price, 150)
                    self.assertEqual(c_dup_snap.subtotal, 450)
                    self.assertEqual(
                        (await self._snapshot_cart_db(sf, uid))["confirmations"][dup_pend],  # type: ignore[index]
                        ConfirmationStatusEnum.EXPIRED,
                    )
                    async with sf() as s:
                        c_patch_snap = await update_cart_item(
                            s, uid, "D9930", CartItemUpdateRequest(quantity=4), now=_OPEN_DAY_IST
                        )
                    self.assertEqual(c_patch_snap.items[0].unit_price, 150)
                    self.assertEqual(c_patch_snap.subtotal, 600)
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(
                            update(Dish).where(Dish.id == "D9930").values(price=150)
                        )

                rem_pend = await self._insert_confirmation(
                    sf,
                    user_id=uid,
                    cart_id=cart_id,
                    cart_version=15,
                    restaurant_id="R930",
                    status=ConfirmationStatusEnum.PENDING,
                )
                async with sf() as s:
                    await remove_cart_item(s, uid, "D9930")
                after_del = await self._snapshot_cart_db(sf, uid)
                self.assertIsNone(after_del["carts"][0]["restaurant_id"])  # type: ignore[index]
                self.assertEqual(after_del["carts"][0]["version"], 16)  # type: ignore[index]
                self.assertEqual(after_del["items"], [])
                self.assertEqual(
                    after_del["confirmations"][rem_pend],  # type: ignore[index]
                    ConfirmationStatusEnum.EXPIRED,
                )

                # Clear cart on a user with no cart row creates no row
                uid_absent = await self._create_user(sf)
                async with sf() as s:
                    await clear_cart(s, uid_absent)
                self.assertEqual((await self._snapshot_cart_db(sf, uid_absent))["carts"], [])
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_02_safety_ownership_revalidation_and_live_violations(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                user_a = await self._create_user(sf, diet=DietEnum.NONVEG, allergens=[])
                user_b = await self._create_user(sf, diet=DietEnum.VEG, allergens=["peanut"])
                user_egg = await self._create_user(sf, diet=DietEnum.EGG, allergens=["egg"])
                user_multi = await self._create_user(
                    sf, diet=DietEnum.NONVEG, allergens=["peanut", "gluten"]
                )
                user_jain = await self._create_user(
                    sf, diet=DietEnum.JAIN, allergens=["peanut", "tree_nut"]
                )
                ghost_uid = uuid4()

                # Nonexistent user -> 401 across all 5 service methods
                for coro in (
                    lambda s: get_cart(s, ghost_uid, now=_OPEN_DAY_IST),
                    lambda s: add_to_cart(s, ghost_uid, CartItemAddRequest(dish_id="D0001"), now=_OPEN_DAY_IST),
                    lambda s: update_cart_item(s, ghost_uid, "D0001", CartItemUpdateRequest(quantity=1), now=_OPEN_DAY_IST),
                    lambda s: remove_cart_item(s, ghost_uid, "D0001"),
                    lambda s: clear_cart(s, ghost_uid),
                ):
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await coro(s)
                    self.assertEqual(ctx.exception.status_code, 401)
                    self.assertEqual(ctx.exception.code, "UNAUTHENTICATED")

                # Unknown and malformed dish_id -> 404
                for bad_id in ("D9999", "bad-id", "D0001\x00"):
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await update_cart_item(
                                s, user_a, bad_id, CartItemUpdateRequest(quantity=1), now=_OPEN_DAY_IST
                            )
                    self.assertEqual(ctx.exception.status_code, 404)
                    self.assertEqual(ctx.exception.code, "DISH_NOT_FOUND")
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await remove_cart_item(s, user_a, bad_id)
                    self.assertEqual(ctx.exception.status_code, 404)
                    self.assertEqual(ctx.exception.code, "DISH_NOT_FOUND")

                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, user_a, CartItemAddRequest(dish_id="D9999"), now=_OPEN_DAY_IST
                        )
                self.assertEqual(ctx.exception.status_code, 404)
                self.assertEqual(ctx.exception.code, "DISH_NOT_FOUND")

                # Closed restaurant R013 and R001 at 05:00 IST -> 409 RESTAURANT_CLOSED
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, user_a, CartItemAddRequest(dish_id="D0305"), now=_OPEN_DAY_IST
                        )
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(ctx.exception.code, "RESTAURANT_CLOSED")

                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, user_a, CartItemAddRequest(dish_id="D0001"), now=_EARLY_MORNING_IST
                        )
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(ctx.exception.code, "RESTAURANT_CLOSED")

                # Overnight R010 (18:00-02:00): 23:00 and 01:00 open, 02:00 closed
                async with sf() as s:
                    c_night = await add_to_cart(
                        s, user_a, CartItemAddRequest(dish_id="D0226"), now=_OVERNIGHT_LATE_IST
                    )
                    c_night_2 = await add_to_cart(
                        s, user_a, CartItemAddRequest(dish_id="D0226"), now=_OVERNIGHT_EARLY_IST
                    )
                self.assertEqual(c_night.version, 1)
                self.assertEqual(c_night_2.items[0].quantity, 2)
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, user_a, CartItemAddRequest(dish_id="D0226"), now=_OVERNIGHT_CLOSED_IST
                        )
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(ctx.exception.code, "RESTAURANT_CLOSED")

                # Cross-user isolation: user_b cannot modify/remove user_a's D0226
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await update_cart_item(
                            s, user_b, "D0226", CartItemUpdateRequest(quantity=1), now=_OVERNIGHT_LATE_IST
                        )
                self.assertEqual(ctx.exception.status_code, 404)
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await remove_cart_item(s, user_b, "D0226")
                self.assertEqual(ctx.exception.status_code, 404)
                async with sf() as s:
                    b_cart = await get_cart(s, user_b, now=_OPEN_DAY_IST)
                self.assertEqual(b_cart.version, 0)
                self.assertEqual(b_cart.items, [])

                # Diet & allergen rejections
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, user_b, CartItemAddRequest(dish_id="D0002"), now=_OPEN_DAY_IST
                        )
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "DIET_VIOLATION")

                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, user_b, CartItemAddRequest(dish_id="D0010"), now=_OPEN_DAY_IST
                        )
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "ALLERGEN_VIOLATION")
                self.assertEqual(ctx.exception.details["allergen"], "peanut")
                self.assertEqual(ctx.exception.details["allergens"], ["peanut"])

                # Untagged egg dish and explicit-egg veg dish both blocked for egg-allergic user
                for egg_dish in ("D9931", "D9932"):
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await add_to_cart(
                                s, user_egg, CartItemAddRequest(dish_id=egg_dish), now=_OPEN_DAY_IST
                            )
                    self.assertEqual(ctx.exception.status_code, 422)
                    self.assertEqual(ctx.exception.code, "ALLERGEN_VIOLATION")
                    self.assertEqual(ctx.exception.details["allergens"], ["egg"])

                # Multiple matching allergens preserve singular key + complete sorted list
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, user_multi, CartItemAddRequest(dish_id="D9933"), now=_OPEN_DAY_IST
                        )
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "ALLERGEN_VIOLATION")
                self.assertEqual(ctx.exception.details["allergen"], "gluten")
                self.assertEqual(ctx.exception.details["allergens"], ["gluten", "peanut"])

                # Combined diet + allergen violation reports DIET_VIOLATION deterministically first
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s, user_jain, CartItemAddRequest(dish_id="D9934"), now=_OPEN_DAY_IST
                        )
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.code, "DIET_VIOLATION")

                # Add D9930 (clean veg) then mutate profile + catalog allergen; verify live warnings
                async with sf() as s:
                    await add_to_cart(
                        s, user_egg, CartItemAddRequest(dish_id="D9930", quantity=1), now=_OPEN_DAY_IST
                    )
                egg_snap_before = await self._snapshot_cart_db(sf, user_egg)
                egg_pending = await self._insert_confirmation(
                    sf,
                    user_id=user_egg,
                    cart_id=egg_snap_before["carts"][0]["id"],  # type: ignore[index]
                    cart_version=1,
                    restaurant_id="R930",
                    status=ConfirmationStatusEnum.PENDING,
                )
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(
                            update(UserProfile)
                            .where(UserProfile.user_id == user_egg)
                            .values(diet=DietEnum.JAIN)
                        )
                        await conn.execute(
                            DishAllergen.__table__.insert().values(
                                dish_id="D9930", allergen_code="egg"
                            )
                        )
                    # get_cart surfaces BOTH violations without deleting item
                    async with sf() as s:
                        live = await get_cart(s, user_egg, now=_OPEN_DAY_IST)
                    self.assertEqual(len(live.items), 1)
                    self.assertEqual(
                        [v.code for v in live.items[0].violations],
                        ["DIET_VIOLATION", "ALLERGEN_VIOLATION"],
                    )
                    # Positive PATCH revalidation blocks both incompatibility and closed hours
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await update_cart_item(
                                s, user_egg, "D9930", CartItemUpdateRequest(quantity=2), now=_OPEN_DAY_IST
                            )
                    self.assertEqual(ctx.exception.status_code, 422)
                    self.assertEqual(ctx.exception.code, "DIET_VIOLATION")

                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await update_cart_item(
                                s, user_egg, "D9930", CartItemUpdateRequest(quantity=2), now=_EARLY_MORNING_IST
                            )
                    self.assertEqual(ctx.exception.status_code, 409)
                    self.assertEqual(ctx.exception.code, "RESTAURANT_CLOSED")

                    # Rejected mutations leave version and PENDING confirmation intact
                    egg_after_reject = await self._snapshot_cart_db(sf, user_egg)
                    self.assertEqual(egg_after_reject["carts"][0]["version"], 1)  # type: ignore[index]
                    self.assertEqual(
                        egg_after_reject["confirmations"][egg_pending],  # type: ignore[index]
                        ConfirmationStatusEnum.PENDING,
                    )

                    # Removal via quantity=0, remove_cart_item, and clear_cart ALWAYS succeed when closed/incompatible
                    async with sf() as s:
                        c_rem = await update_cart_item(
                            s, user_egg, "D9930", CartItemUpdateRequest(quantity=0), now=_EARLY_MORNING_IST
                        )
                    self.assertEqual(c_rem.items, [])
                    self.assertEqual(c_rem.version, 2)
                    self.assertEqual(
                        (await self._snapshot_cart_db(sf, user_egg))["confirmations"][egg_pending],  # type: ignore[index]
                        ConfirmationStatusEnum.EXPIRED,
                    )

                    # Also verify remove_cart_item and clear_cart succeed directly when closed/incompatible
                    user_rm = await self._create_user(sf, diet=DietEnum.NONVEG, allergens=[])
                    async with sf() as s:
                        await add_to_cart(
                            s, user_rm, CartItemAddRequest(dish_id="D9935", quantity=1), now=_OPEN_DAY_IST
                        )
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(
                            update(Restaurant).where(Restaurant.id == "R930").values(is_open=False)
                        )
                    try:
                        async with sf() as s:
                            await remove_cart_item(s, user_rm, "D9935")
                    finally:
                        async with eng.begin() as conn:
                            await _verify_connected_test_db(conn)
                            await conn.execute(
                                update(Restaurant).where(Restaurant.id == "R930").values(is_open=True)
                            )
                    async with sf() as s:
                        await add_to_cart(
                            s, user_rm, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                        )
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(
                            update(UserProfile)
                            .where(UserProfile.user_id == user_rm)
                            .values(diet=DietEnum.JAIN)
                        )
                    async with sf() as s:
                        await clear_cart(s, user_rm)
                    self.assertEqual((await self._snapshot_cart_db(sf, user_rm))["items"], [])
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(
                            delete(DishAllergen).where(
                                DishAllergen.dish_id == "D9930",
                                DishAllergen.allergen_code == "egg",
                            )
                        )
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_03_restaurant_switching_confirmation_invalidation_and_rollback(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                user_a = await self._create_user(sf, diet=DietEnum.VEG, allergens=["peanut"])
                user_b = await self._create_user(sf, diet=DietEnum.NONVEG, allergens=[])

                async with sf() as s:
                    c1 = await add_to_cart(
                        s, user_a, CartItemAddRequest(dish_id="D0001", quantity=2), now=_OPEN_DAY_IST
                    )
                    cb = await add_to_cart(
                        s, user_b, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                    )
                self.assertEqual(c1.version, 1)
                self.assertEqual(cb.version, 1)

                snap_a = await self._snapshot_cart_db(sf, user_a)
                snap_b = await self._snapshot_cart_db(sf, user_b)
                cart_a_id = snap_a["carts"][0]["id"]  # type: ignore[index]
                cart_b_id = snap_b["carts"][0]["id"]  # type: ignore[index]

                pend_a = await self._insert_confirmation(
                    sf,
                    user_id=user_a,
                    cart_id=cart_a_id,
                    cart_version=1,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.PENDING,
                )
                exp_a = await self._insert_confirmation(
                    sf,
                    user_id=user_a,
                    cart_id=cart_a_id,
                    cart_version=1,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.EXPIRED,
                )
                cons_a = await self._insert_confirmation(
                    sf,
                    user_id=user_a,
                    cart_id=cart_a_id,
                    cart_version=1,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.CONSUMED,
                )
                pend_b = await self._insert_confirmation(
                    sf,
                    user_id=user_b,
                    cart_id=cart_b_id,
                    cart_version=1,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.PENDING,
                )

                # confirm_switch=False -> 409 CART_RESTAURANT_MISMATCH, everything preserved
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx:
                        await add_to_cart(
                            s,
                            user_a,
                            CartItemAddRequest(dish_id="D0027", confirm_switch=False),
                            now=_OPEN_DAY_IST,
                        )
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(ctx.exception.code, "CART_RESTAURANT_MISMATCH")
                self.assertEqual(ctx.exception.details["current_restaurant_id"], "R001")
                self.assertEqual(ctx.exception.details["requested_restaurant_id"], "R002")

                # confirm_switch=True with closed/diet/allergen invalid dishes rolls back cleanly
                # Independently verify D0026 belongs to open R002 and violates VEG diet
                async with sf() as check_s:
                    d26_row = (
                        await check_s.execute(
                            select(Dish, Restaurant)
                            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                            .where(Dish.id == "D0026")
                        )
                    ).one()
                    d26, r02 = d26_row
                    self.assertEqual(d26.restaurant_id, "R002")
                    self.assertEqual(d26.veg_type, VegTypeEnum.NONVEG)
                    self.assertTrue(r02.is_open)
                    pre_snap = await self._snapshot_cart_db(sf, user_a)
                    self.assertEqual(pre_snap["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]

                for bad_dish, expected_status, expected_code in (
                    ("D0305", 409, "RESTAURANT_CLOSED"),
                    ("D0026", 422, "DIET_VIOLATION"),
                    ("D0031", 422, "ALLERGEN_VIOLATION"),
                ):
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx:
                            await add_to_cart(
                                s,
                                user_a,
                                CartItemAddRequest(dish_id=bad_dish, confirm_switch=True),
                                now=_OPEN_DAY_IST,
                            )
                    self.assertEqual(ctx.exception.status_code, expected_status)
                    self.assertEqual(ctx.exception.code, expected_code)
                    check = await self._snapshot_cart_db(sf, user_a)
                    self.assertEqual(len(check["carts"]), 1)  # type: ignore[arg-type]
                    self.assertEqual(check["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                    self.assertEqual(check["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]
                    self.assertEqual(check["carts"][0]["version"], 1)  # type: ignore[index]
                    self.assertEqual(check["items"], [("D0001", 2, 343)])
                    self.assertEqual(
                        check["confirmations"][pend_a],  # type: ignore[index]
                        ConfirmationStatusEnum.PENDING,
                    )

                # Mid-transaction injected failure AFTER real DELETE cart_items executes
                async with sf() as raw_s:
                    wrapped = _FailAfterStatementSession(
                        raw_s,
                        trigger=lambda stmt: _first_sql_keyword(str(stmt)) == "DELETE"
                        and "cart_items" in str(stmt),
                        exc=_InjectedRollbackError("boom after delete"),
                    )
                    with self.assertRaises(_InjectedRollbackError):
                        await add_to_cart(
                            wrapped,  # type: ignore[arg-type]
                            user_a,
                            CartItemAddRequest(dish_id="D0027", confirm_switch=True),
                            now=_OPEN_DAY_IST,
                        )
                after_boom = await self._snapshot_cart_db(sf, user_a)
                self.assertEqual(after_boom["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]
                self.assertEqual(after_boom["carts"][0]["version"], 1)  # type: ignore[index]
                self.assertEqual(after_boom["items"], [("D0001", 2, 343)])
                self.assertEqual(
                    after_boom["confirmations"][pend_a],  # type: ignore[index]
                    ConfirmationStatusEnum.PENDING,
                )

                # Valid confirm_switch=True succeeds atomically, bumps version once, expires only PENDING
                async with sf() as s:
                    switched = await add_to_cart(
                        s,
                        user_a,
                        CartItemAddRequest(dish_id="D0027", quantity=1, confirm_switch=True),
                        now=_OPEN_DAY_IST,
                    )
                self.assertEqual(switched.restaurant.id, "R002")  # type: ignore[union-attr]
                self.assertEqual(switched.version, 2)
                self.assertEqual([(i.dish_id, i.quantity) for i in switched.items], [("D0027", 1)])
                final_a = await self._snapshot_cart_db(sf, user_a)
                self.assertEqual(final_a["confirmations"][pend_a], ConfirmationStatusEnum.EXPIRED)  # type: ignore[index]
                self.assertEqual(final_a["confirmations"][exp_a], ConfirmationStatusEnum.EXPIRED)  # type: ignore[index]
                self.assertEqual(final_a["confirmations"][cons_a], ConfirmationStatusEnum.CONSUMED)  # type: ignore[index]
                # Other user's confirmation is untouched
                self.assertEqual(
                    (await self._snapshot_cart_db(sf, user_b))["confirmations"][pend_b],  # type: ignore[index]
                    ConfirmationStatusEnum.PENDING,
                )

                # confirm_switch=True on the SAME restaurant behaves as additive add (no clear)
                async with sf() as s:
                    same_rest = await add_to_cart(
                        s,
                        user_a,
                        CartItemAddRequest(dish_id="D0030", quantity=1, confirm_switch=True),
                        now=_OPEN_DAY_IST,
                    )
                self.assertEqual([i.dish_id for i in same_rest.items], ["D0027", "D0030"])
                self.assertEqual(same_rest.version, 3)
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_04_concurrency_and_snapshot_consistency(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url, pool_size=10, max_overflow=10)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # 1. Simultaneous first-cart creation (same restaurant, different dishes)
                u1 = await self._create_user(sf)
                b1 = asyncio.Barrier(2)

                async def _first_add(did: str) -> CartResponse:
                    async with sf() as s:
                        await b1.wait()
                        return await add_to_cart(
                            s, u1, CartItemAddRequest(dish_id=did, quantity=1), now=_OPEN_DAY_IST
                        )

                r1a, r1b = await asyncio.wait_for(
                    asyncio.gather(_first_add("D0001"), _first_add("D0013")), timeout=10.0
                )
                s1 = await self._snapshot_cart_db(sf, u1)
                self.assertEqual(len(s1["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(s1["carts"][0]["version"], 2)  # type: ignore[index]
                self.assertEqual(sorted(i[0] for i in s1["items"]), ["D0001", "D0013"])  # type: ignore[index]
                self.assertEqual(sorted([r1a.version, r1b.version]), [1, 2])

                # 2. Concurrent additions of the same dish (summed, no lost updates)
                u2 = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(
                        s, u2, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                    )
                b2 = asyncio.Barrier(2)

                async def _same_add(qty: int) -> CartResponse:
                    async with sf() as s:
                        await b2.wait()
                        return await add_to_cart(
                            s, u2, CartItemAddRequest(dish_id="D0001", quantity=qty), now=_OPEN_DAY_IST
                        )

                await asyncio.wait_for(
                    asyncio.gather(_same_add(2), _same_add(3)), timeout=10.0
                )
                s2 = await self._snapshot_cart_db(sf, u2)
                self.assertEqual(s2["items"], [("D0001", 6, 343)])
                self.assertEqual(s2["carts"][0]["version"], 3)  # type: ignore[index]

                # 3. Concurrent additions exceeding max quantity 50
                u3 = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(
                        s, u3, CartItemAddRequest(dish_id="D0001", quantity=40), now=_OPEN_DAY_IST
                    )
                b3 = asyncio.Barrier(2)

                async def _limit_add() -> CartResponse | AppError:
                    async with sf() as s:
                        await b3.wait()
                        try:
                            return await add_to_cart(
                                s, u3, CartItemAddRequest(dish_id="D0001", quantity=8), now=_OPEN_DAY_IST
                            )
                        except AppError as exc:
                            return exc

                res3 = await asyncio.wait_for(
                    asyncio.gather(_limit_add(), _limit_add()), timeout=10.0
                )
                oks3 = [r for r in res3 if isinstance(r, CartResponse)]
                errs3 = [r for r in res3 if isinstance(r, AppError)]
                self.assertEqual(len(oks3), 1)
                self.assertEqual(len(errs3), 1)
                self.assertEqual(errs3[0].status_code, 422)
                self.assertEqual(errs3[0].code, "QUANTITY_LIMIT")
                s3 = await self._snapshot_cart_db(sf, u3)
                self.assertEqual(s3["items"], [("D0001", 48, 343)])
                self.assertEqual(s3["carts"][0]["version"], 2)  # type: ignore[index]

                # 4. Concurrent additions from different restaurants (confirm_switch=False)
                u4 = await self._create_user(sf)
                b4 = asyncio.Barrier(2)

                async def _diff_add(did: str) -> CartResponse | AppError:
                    async with sf() as s:
                        await b4.wait()
                        try:
                            return await add_to_cart(
                                s, u4, CartItemAddRequest(dish_id=did, quantity=1), now=_OPEN_DAY_IST
                            )
                        except AppError as exc:
                            return exc

                res_r1, res_r2 = await asyncio.wait_for(
                    asyncio.gather(_diff_add("D0001"), _diff_add("D0027")), timeout=10.0
                )
                s4 = await self._snapshot_cart_db(sf, u4)
                self.assertEqual(len(s4["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(s4["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                self.assertEqual(s4["carts"][0]["version"], 1)  # type: ignore[index]
                if isinstance(res_r1, CartResponse):
                    self.assertIsInstance(res_r2, AppError)
                    self.assertEqual(res_r2.status_code, 409)  # type: ignore[union-attr]
                    self.assertEqual(res_r2.code, "CART_RESTAURANT_MISMATCH")  # type: ignore[union-attr]
                    self.assertEqual(res_r1.restaurant.id, "R001")  # type: ignore[union-attr]
                    self.assertEqual(res_r1.version, 1)
                    self.assertEqual(s4["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]
                    self.assertEqual(s4["items"], [("D0001", 1, 343)])
                else:
                    self.assertIsInstance(res_r1, AppError)
                    self.assertIsInstance(res_r2, CartResponse)
                    self.assertEqual(res_r1.status_code, 409)
                    self.assertEqual(res_r1.code, "CART_RESTAURANT_MISMATCH")
                    self.assertEqual(res_r2.restaurant.id, "R002")  # type: ignore[union-attr]
                    self.assertEqual(res_r2.version, 1)
                    self.assertEqual(s4["carts"][0]["restaurant_id"], "R002")  # type: ignore[index]
                    self.assertEqual(s4["items"], [("D0027", 1, 341)])

                # 5. Confirmed switch racing with same-restaurant addition (F-01 corrected)
                u5 = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(
                        s, u5, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                    )
                s5_init = await self._snapshot_cart_db(sf, u5)
                p5 = await self._insert_confirmation(
                    sf,
                    user_id=u5,
                    cart_id=s5_init["carts"][0]["id"],  # type: ignore[index]
                    cart_version=1,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.PENDING,
                )
                b5 = asyncio.Barrier(2)

                async def _switch_race(did: str, sw: bool) -> CartResponse | AppError:
                    async with sf() as s:
                        await b5.wait()
                        try:
                            return await add_to_cart(
                                s,
                                u5,
                                CartItemAddRequest(dish_id=did, quantity=1, confirm_switch=sw),
                                now=_OPEN_DAY_IST,
                            )
                        except AppError as exc:
                            return exc

                res_switch, res_add = await asyncio.wait_for(
                    asyncio.gather(
                        _switch_race("D0027", True),
                        _switch_race("D0013", False),
                    ),
                    timeout=10.0,
                )
                # Final persisted cart must ALWAYS be R002 with exactly D0027
                s5 = await self._snapshot_cart_db(sf, u5)
                self.assertEqual(len(s5["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(s5["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                self.assertEqual(s5["carts"][0]["restaurant_id"], "R002")  # type: ignore[index]
                self.assertEqual(s5["items"], [("D0027", 1, 341)])
                self.assertEqual(s5["confirmations"][p5], ConfirmationStatusEnum.EXPIRED)  # type: ignore[index]
                self.assertIsInstance(res_switch, CartResponse)
                self.assertEqual(res_switch.restaurant.id, "R002")  # type: ignore[union-attr]
                self.assertEqual(
                    [(i.dish_id, i.quantity, i.unit_price) for i in res_switch.items],
                    [("D0027", 1, 341)],
                )
                if isinstance(res_add, AppError):
                    # Outcome A: switch won first
                    self.assertEqual(res_add.status_code, 409)
                    self.assertEqual(res_add.code, "CART_RESTAURANT_MISMATCH")
                    self.assertEqual(res_switch.version, 2)
                    self.assertEqual(s5["carts"][0]["version"], 2)  # type: ignore[index]
                else:
                    # Outcome B: ordinary addition won first
                    self.assertIsInstance(res_add, CartResponse)
                    self.assertEqual(res_add.version, 2)
                    self.assertEqual(res_add.restaurant.id, "R001")  # type: ignore[union-attr]
                    self.assertEqual(
                        [(i.dish_id, i.quantity, i.unit_price) for i in res_add.items],
                        [("D0001", 1, 343), ("D0013", 1, 286)],
                    )
                    self.assertEqual(res_switch.version, 3)
                    self.assertEqual(s5["carts"][0]["version"], 3)  # type: ignore[index]

                # 6. clear_cart racing with add_to_cart
                u6 = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(
                        s, u6, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                    )
                b6 = asyncio.Barrier(2)

                async def _clear_r() -> None:
                    async with sf() as s:
                        await b6.wait()
                        await clear_cart(s, u6)

                async def _add_r() -> CartResponse:
                    async with sf() as s:
                        await b6.wait()
                        return await add_to_cart(
                            s, u6, CartItemAddRequest(dish_id="D0013", quantity=1), now=_OPEN_DAY_IST
                        )

                await asyncio.wait_for(asyncio.gather(_clear_r(), _add_r()), timeout=10.0)
                s6 = await self._snapshot_cart_db(sf, u6)
                rest6 = s6["carts"][0]["restaurant_id"]  # type: ignore[index]
                items6 = [i[0] for i in s6["items"]]  # type: ignore[index]
                self.assertTrue(
                    (rest6 is None and items6 == [])
                    or (rest6 == "R001" and items6 == ["D0013"]),
                    f"Unexpected clear/add outcome: rest={rest6} items={items6}",
                )
                self.assertEqual(s6["carts"][0]["version"], 3)  # type: ignore[index]

                # 7. update_cart_item racing with remove_cart_item
                u7 = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(
                        s, u7, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                    )
                b7 = asyncio.Barrier(2)

                async def _upd_r() -> CartResponse | AppError:
                    async with sf() as s:
                        await b7.wait()
                        try:
                            return await update_cart_item(
                                s, u7, "D0001", CartItemUpdateRequest(quantity=4), now=_OPEN_DAY_IST
                            )
                        except AppError as exc:
                            return exc

                async def _rem_r() -> None:
                    async with sf() as s:
                        await b7.wait()
                        await remove_cart_item(s, u7, "D0001")

                u7_res, _ = await asyncio.wait_for(
                    asyncio.gather(_upd_r(), _rem_r()), timeout=10.0
                )
                s7 = await self._snapshot_cart_db(sf, u7)
                self.assertIsNone(s7["carts"][0]["restaurant_id"])  # type: ignore[index]
                self.assertEqual(s7["items"], [])
                if isinstance(u7_res, AppError):
                    self.assertEqual(u7_res.status_code, 404)
                    self.assertEqual(s7["carts"][0]["version"], 2)  # type: ignore[index]
                else:
                    self.assertEqual(s7["carts"][0]["version"], 3)  # type: ignore[index]

                # 8. PATCH /api/me (diet nonveg->veg) racing with add_to_cart(nonveg D0002)
                # Prove real pg_locks blocking on user_profiles row lock and zero stale-profile bypass!
                u8 = await self._create_user(sf, diet=DietEnum.NONVEG, allergens=[])
                profile_locked = asyncio.Event()
                release_profile = asyncio.Event()

                async def _profile_updater():
                    async with sf() as raw_s:
                        wrapped = _PauseAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: "FROM user_profiles" in str(stmt)
                            and "FOR UPDATE" in str(stmt).upper(),
                            on_hit=lambda: _hold_event(profile_locked, release_profile),
                        )
                        return await update_user_profile(
                            wrapped,  # type: ignore[arg-type]
                            u8,
                            ProfileUpdateRequest(diet=DietEnum.VEG),
                        )

                async def _hold_event(sig: asyncio.Event, gate: asyncio.Event) -> None:
                    sig.set()
                    await gate.wait()

                async def _add_nonveg():
                    await asyncio.wait_for(profile_locked.wait(), timeout=5.0)
                    async with sf() as s:
                        return await add_to_cart(
                            s, u8, CartItemAddRequest(dish_id="D0002"), now=_OPEN_DAY_IST
                        )

                t_prof = asyncio.create_task(_profile_updater())
                t_add = asyncio.create_task(_add_nonveg())
                try:
                    await asyncio.wait_for(profile_locked.wait(), timeout=5.0)
                    blocking_rows = await _wait_for_blocking_pair(eng, timeout_seconds=5.0)
                    print(f"M3 profile-race pg_locks evidence: {blocking_rows}")
                    release_profile.set()
                    await asyncio.wait_for(t_prof, timeout=5.0)
                    with self.assertRaises(AppError) as ctx:
                        await asyncio.wait_for(t_add, timeout=5.0)
                    self.assertEqual(ctx.exception.status_code, 422)
                    self.assertEqual(ctx.exception.code, "DIET_VIOLATION")
                finally:
                    await _cleanup_tasks(t_prof, t_add, gates=(release_profile,))
                self.assertEqual((await self._snapshot_cart_db(sf, u8))["items"], [])

                # 9. Independent users operate concurrently without leakage or contention
                ua = await self._create_user(sf)
                ub = await self._create_user(sf)
                ca, cb = await asyncio.wait_for(
                    asyncio.gather(
                        self._add_helper(sf, ua, "D0001", 2),
                        self._add_helper(sf, ub, "D0027", 3),
                    ),
                    timeout=10.0,
                )
                self.assertEqual(ca.restaurant.id, "R001")  # type: ignore[union-attr]
                self.assertEqual(cb.restaurant.id, "R002")  # type: ignore[union-attr]
                self.assertEqual(ca.subtotal, 686)
                self.assertEqual(cb.subtotal, 1023)
                self.assertEqual(ca.version, 1)
                self.assertEqual(cb.version, 1)
                sa = await self._snapshot_cart_db(sf, ua)
                sb = await self._snapshot_cart_db(sf, ub)
                self.assertEqual(len(sa["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(len(sb["carts"]), 1)  # type: ignore[arg-type]
                self.assertNotEqual(sa["carts"][0]["id"], sb["carts"][0]["id"])  # type: ignore[index]
                self.assertEqual(sa["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]
                self.assertEqual(sb["carts"][0]["restaurant_id"], "R002")  # type: ignore[index]
                self.assertEqual(sa["carts"][0]["version"], 1)  # type: ignore[index]
                self.assertEqual(sb["carts"][0]["version"], 1)  # type: ignore[index]
                self.assertEqual(sa["items"], [("D0001", 2, 343)])
                self.assertEqual(sb["items"], [("D0027", 3, 341)])

                # 10. Consistent get_cart() REPEATABLE READ READ ONLY snapshot during concurrent switch (F-05)
                u10 = await self._create_user(sf)
                async with sf() as s:
                    await add_to_cart(
                        s, u10, CartItemAddRequest(dish_id="D0001", quantity=2), now=_OPEN_DAY_IST
                    )
                read_started = asyncio.Event()
                allow_read_finish = asyncio.Event()

                async def _paused_get_cart() -> CartResponse:
                    async with sf() as raw_s:
                        wrapped = _PauseAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: "FROM carts" in str(stmt),
                            on_hit=lambda: _hold_event(read_started, allow_read_finish),
                        )
                        return await get_cart(wrapped, u10, now=_OPEN_DAY_IST)  # type: ignore[arg-type]

                async def _switch_writer() -> CartResponse:
                    async with sf() as s:
                        return await add_to_cart(
                            s,
                            u10,
                            CartItemAddRequest(dish_id="D0027", quantity=1, confirm_switch=True),
                            now=_OPEN_DAY_IST,
                        )

                t_read = asyncio.create_task(_paused_get_cart())
                t_write: asyncio.Task[CartResponse] | None = None
                try:
                    await asyncio.wait_for(read_started.wait(), timeout=5.0)
                    t_write = asyncio.create_task(_switch_writer())
                    committed_switch = await asyncio.wait_for(t_write, timeout=5.0)
                    self.assertEqual(committed_switch.version, 2)
                    self.assertEqual(committed_switch.restaurant.id, "R002")  # type: ignore[union-attr]
                    allow_read_finish.set()
                    snap_resp = await asyncio.wait_for(t_read, timeout=5.0)
                    # Snapshot must see cohesive pre-switch version=1, R001, D0001, subtotal=686
                    self.assertEqual(snap_resp.version, 1)
                    self.assertEqual(snap_resp.restaurant.id, "R001")  # type: ignore[union-attr]
                    self.assertEqual([(i.dish_id, i.quantity) for i in snap_resp.items], [("D0001", 2)])
                    self.assertEqual(snap_resp.subtotal, 686)
                finally:
                    to_clean = (t_read, t_write) if t_write is not None else (t_read,)
                    await _cleanup_tasks(*to_clean, gates=(allow_read_finish,))

                # Fresh subsequent read must observe committed new cart
                async with sf() as s:
                    fresh_after = await get_cart(s, u10, now=_OPEN_DAY_IST)
                self.assertEqual(fresh_after.version, 2)
                self.assertEqual(fresh_after.restaurant.id, "R002")  # type: ignore[union-attr]
                self.assertEqual(
                    [(i.dish_id, i.quantity, i.unit_price) for i in fresh_after.items],
                    [("D0027", 1, 341)],
                )
                self.assertEqual(fresh_after.subtotal, 341)
            finally:
                await eng.dispose()

        asyncio.run(_run())

    async def _add_helper(
        self, sf: async_sessionmaker[AsyncSession], uid: UUID, did: str, qty: int
    ) -> CartResponse:
        async with sf() as s:
            return await add_to_cart(
                s, uid, CartItemAddRequest(dish_id=did, quantity=qty), now=_OPEN_DAY_IST
            )

    def test_05_error_handling_connectivity_and_get_cart_query_count(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                uid = await self._create_user(sf)
                # Shared-object DBAPIError wrapping ConnectionDoesNotExistError
                driver_exc = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error(
                    "connection closed"
                )
                driver_exc.__cause__ = asyncpg.ConnectionDoesNotExistError(
                    "connection closed"
                )
                shared_dbapi = DBAPIError("SELECT 1", {}, driver_exc)
                shared_dbapi.__cause__ = driver_exc
                assert shared_dbapi.orig is shared_dbapi.__cause__

                op_gai = OperationalError("SELECT 1", {}, socket.gaierror(-2, "dns"))

                for conn_exc in (socket.gaierror(-2, "dns"), op_gai, shared_dbapi):
                    async with sf() as s:
                        with patch.object(s, "execute", side_effect=conn_exc):
                            with self.assertRaises(AppError) as ctx:
                                await get_cart(s, uid, now=_OPEN_DAY_IST)
                    self.assertEqual(ctx.exception.status_code, 503)
                    self.assertEqual(ctx.exception.code, "DATABASE_UNAVAILABLE")

                # Non-connectivity DB errors and cancellation propagate unchanged
                prog = ProgrammingError("SELECT bad", {}, Exception("bad"))
                integ = IntegrityError("INSERT bad", {}, Exception("unique"))
                for passthrough in (prog, integ, RuntimeError("defect"), asyncio.CancelledError()):
                    async with sf() as s:
                        with patch.object(s, "execute", side_effect=passthrough):
                            with self.assertRaises(type(passthrough)):
                                await get_cart(s, uid, now=_OPEN_DAY_IST)

                # Query-count & zero-write verification for 1 item vs 5 items (no N+1)
                async with sf() as s:
                    await add_to_cart(
                        s, uid, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                    )

                captured_sql: list[str] = []

                def _record_sql(_conn, _cursor, statement, _params, _ctx, _many) -> None:
                    captured_sql.append(statement)

                event.listen(eng.sync_engine, "before_cursor_execute", _record_sql)
                try:
                    captured_sql.clear()
                    async with sf() as s:
                        await get_cart(s, uid, now=_OPEN_DAY_IST)
                    sql_1_item = list(captured_sql)

                    for did in ("D0013", "D0014", "D0015", "D0016"):
                        async with sf() as s:
                            await add_to_cart(
                                s, uid, CartItemAddRequest(dish_id=did, quantity=1), now=_OPEN_DAY_IST
                            )

                    captured_sql.clear()
                    async with sf() as s:
                        resp_5 = await get_cart(s, uid, now=_OPEN_DAY_IST)
                    sql_5_items = list(captured_sql)
                finally:
                    event.remove(eng.sync_engine, "before_cursor_execute", _record_sql)

                self.assertEqual(len(resp_5.items), 5)
                self.assertEqual(len(sql_1_item), len(sql_5_items))
                for stmt in sql_1_item + sql_5_items:
                    self.assertNotIn(_first_sql_keyword(stmt), _WRITE_SQL_KEYWORDS)
                print(
                    f"M3 get_cart SQL count: 1_item={len(sql_1_item)} "
                    f"5_items={len(sql_5_items)} "
                    f"verbs={[ _first_sql_keyword(s) for s in sql_5_items ]}"
                )
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_06_deterministic_switch_race_schedules(self) -> None:
        """F-01: Deterministically verify BOTH valid serial outcomes for switch vs ordinary add."""

        async def _setup_baseline(
            sf: async_sessionmaker[AsyncSession],
        ) -> tuple[UUID, UUID]:
            uid = await self._create_user(sf)
            async with sf() as s:
                init = await add_to_cart(
                    s, uid, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                )
            self.assertEqual(init.version, 1)
            snap = await self._snapshot_cart_db(sf, uid)
            cid = await self._insert_confirmation(
                sf,
                user_id=uid,
                cart_id=snap["carts"][0]["id"],  # type: ignore[index]
                cart_version=1,
                restaurant_id="R001",
                status=ConfirmationStatusEnum.PENDING,
            )
            return uid, cid

        async def _run() -> None:
            eng = create_async_engine(self.test_url, pool_size=8, max_overflow=8)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # Schedule A: Confirmed switch (R002/D0027) acquires profile lock first
                ua, pa = await _setup_baseline(sf)
                a_locked = asyncio.Event()
                release_a = asyncio.Event()

                async def _switch_first() -> CartResponse:
                    async with sf() as raw_s:
                        wrapped = _PauseAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: "FROM user_profiles" in str(stmt)
                            and "FOR UPDATE" in str(stmt).upper(),
                            on_hit=lambda: _hold_event(a_locked, release_a),
                        )
                        return await add_to_cart(
                            wrapped,  # type: ignore[arg-type]
                            ua,
                            CartItemAddRequest(
                                dish_id="D0027", quantity=1, confirm_switch=True
                            ),
                            now=_OPEN_DAY_IST,
                        )

                async def _add_second() -> CartResponse | AppError:
                    await asyncio.wait_for(a_locked.wait(), timeout=5.0)
                    async with sf() as s:
                        try:
                            return await add_to_cart(
                                s,
                                ua,
                                CartItemAddRequest(
                                    dish_id="D0013", quantity=1, confirm_switch=False
                                ),
                                now=_OPEN_DAY_IST,
                            )
                        except AppError as exc:
                            return exc

                ta_sw = asyncio.create_task(_switch_first())
                ta_ad = asyncio.create_task(_add_second())
                try:
                    await asyncio.wait_for(a_locked.wait(), timeout=5.0)
                    lock_a = await _wait_for_blocking_pair(eng, timeout_seconds=5.0)
                    print(f"F-01 Schedule A pg_locks: {lock_a}")
                    release_a.set()
                    out_sw_a = await asyncio.wait_for(ta_sw, timeout=5.0)
                    out_ad_a = await asyncio.wait_for(ta_ad, timeout=5.0)
                finally:
                    await _cleanup_tasks(ta_sw, ta_ad, gates=(release_a,))

                self.assertEqual(out_sw_a.version, 2)
                self.assertEqual(out_sw_a.restaurant.id, "R002")  # type: ignore[union-attr]
                self.assertEqual(
                    [(i.dish_id, i.quantity, i.unit_price) for i in out_sw_a.items],
                    [("D0027", 1, 341)],
                )
                self.assertIsInstance(out_ad_a, AppError)
                self.assertEqual(out_ad_a.status_code, 409)  # type: ignore[union-attr]
                self.assertEqual(out_ad_a.code, "CART_RESTAURANT_MISMATCH")  # type: ignore[union-attr]
                snap_a = await self._snapshot_cart_db(sf, ua)
                self.assertEqual(len(snap_a["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(snap_a["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                self.assertEqual(snap_a["carts"][0]["restaurant_id"], "R002")  # type: ignore[index]
                self.assertEqual(snap_a["carts"][0]["version"], 2)  # type: ignore[index]
                self.assertEqual(snap_a["items"], [("D0027", 1, 341)])
                self.assertEqual(snap_a["confirmations"][pa], ConfirmationStatusEnum.EXPIRED)  # type: ignore[index]
                print(
                    f"F-01 Schedule A: switch=OK(v{out_sw_a.version},R002) "
                    f"add=ERR({out_ad_a.status_code},{out_ad_a.code}) db=v{snap_a['carts'][0]['version']},R002,D0027"  # type: ignore[index]
                )

                # Schedule B: Ordinary addition (R001/D0013) acquires profile lock first
                ub, pb = await _setup_baseline(sf)
                b_locked = asyncio.Event()
                release_b = asyncio.Event()

                async def _add_first() -> CartResponse:
                    async with sf() as raw_s:
                        wrapped = _PauseAfterStatementSession(
                            raw_s,
                            trigger=lambda stmt: "FROM user_profiles" in str(stmt)
                            and "FOR UPDATE" in str(stmt).upper(),
                            on_hit=lambda: _hold_event(b_locked, release_b),
                        )
                        return await add_to_cart(
                            wrapped,  # type: ignore[arg-type]
                            ub,
                            CartItemAddRequest(
                                dish_id="D0013", quantity=1, confirm_switch=False
                            ),
                            now=_OPEN_DAY_IST,
                        )

                async def _switch_second() -> CartResponse:
                    await asyncio.wait_for(b_locked.wait(), timeout=5.0)
                    async with sf() as s:
                        return await add_to_cart(
                            s,
                            ub,
                            CartItemAddRequest(
                                dish_id="D0027", quantity=1, confirm_switch=True
                            ),
                            now=_OPEN_DAY_IST,
                        )

                tb_ad = asyncio.create_task(_add_first())
                tb_sw = asyncio.create_task(_switch_second())
                try:
                    await asyncio.wait_for(b_locked.wait(), timeout=5.0)
                    lock_b = await _wait_for_blocking_pair(eng, timeout_seconds=5.0)
                    print(f"F-01 Schedule B pg_locks: {lock_b}")
                    release_b.set()
                    out_ad_b = await asyncio.wait_for(tb_ad, timeout=5.0)
                    out_sw_b = await asyncio.wait_for(tb_sw, timeout=5.0)
                finally:
                    await _cleanup_tasks(tb_ad, tb_sw, gates=(release_b,))

                self.assertEqual(out_ad_b.version, 2)
                self.assertEqual(out_ad_b.restaurant.id, "R001")  # type: ignore[union-attr]
                self.assertEqual(
                    [(i.dish_id, i.quantity, i.unit_price) for i in out_ad_b.items],
                    [("D0001", 1, 343), ("D0013", 1, 286)],
                )
                self.assertEqual(out_sw_b.version, 3)
                self.assertEqual(out_sw_b.restaurant.id, "R002")  # type: ignore[union-attr]
                self.assertEqual(
                    [(i.dish_id, i.quantity, i.unit_price) for i in out_sw_b.items],
                    [("D0027", 1, 341)],
                )
                snap_b = await self._snapshot_cart_db(sf, ub)
                self.assertEqual(len(snap_b["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(snap_b["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                self.assertEqual(snap_b["carts"][0]["restaurant_id"], "R002")  # type: ignore[index]
                self.assertEqual(snap_b["carts"][0]["version"], 3)  # type: ignore[index]
                self.assertEqual(snap_b["items"], [("D0027", 1, 341)])
                self.assertEqual(snap_b["confirmations"][pb], ConfirmationStatusEnum.EXPIRED)  # type: ignore[index]
                print(
                    f"F-01 Schedule B: add=OK(v{out_ad_b.version},R001,[D0001,D0013]) "
                    f"switch=OK(v{out_sw_b.version},R002) db=v{snap_b['carts'][0]['version']},R002,D0027"  # type: ignore[index]
                )
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_07_optional_budget_validation_boundaries(self) -> None:
        """F-03: Consistent strict optional budget validation across get_cart and update_cart_item."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                uid = await self._create_user(sf, budget_max=300)
                async with sf() as s:
                    await add_to_cart(
                        s, uid, CartItemAddRequest(dish_id="D0001", quantity=1), now=_OPEN_DAY_IST
                    )
                base_snap = await self._snapshot_cart_db(sf, uid)
                pend_id = await self._insert_confirmation(
                    sf,
                    user_id=uid,
                    cart_id=base_snap["carts"][0]["id"],  # type: ignore[index]
                    cart_version=1,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.PENDING,
                )

                # Valid boundaries: None (profile fallback=300 -> warns), 1 (-> warns), PG_INT32_MAX (-> ok)
                for budget_val, expect_warn in (
                    (None, True),
                    (1, True),
                    (PG_INT32_MAX, False),
                ):
                    async with sf() as s:
                        g_resp = await get_cart(s, uid, budget=budget_val, now=_OPEN_DAY_IST)
                    async with sf() as s:
                        u_resp = await update_cart_item(
                            s,
                            uid,
                            "D0001",
                            CartItemUpdateRequest(quantity=1),
                            budget=budget_val,
                            now=_OPEN_DAY_IST,
                        )
                    expected_codes = ["BUDGET_WARNING"] if expect_warn else []
                    self.assertEqual([w.code for w in g_resp.warnings], expected_codes)
                    self.assertEqual([w.code for w in u_resp.warnings], expected_codes)
                    self.assertEqual(u_resp.version, 1)

                invalid_budgets: tuple[object, ...] = (
                    True,
                    False,
                    0,
                    -1,
                    "350",
                    350.0,
                    float("nan"),
                    float("inf"),
                    float("-inf"),
                    [100],
                    {"budget": 100},
                    PG_INT32_MAX + 1,
                )
                for bad in invalid_budgets:
                    async with sf() as s:
                        with self.assertRaises(AppError, msg=f"get_cart should reject {bad!r}") as g_ctx:
                            await get_cart(s, uid, budget=bad, now=_OPEN_DAY_IST)  # type: ignore[arg-type]
                    self.assertEqual(g_ctx.exception.status_code, 422)
                    self.assertEqual(g_ctx.exception.code, "VALIDATION")

                    async with sf() as s:
                        with self.assertRaises(AppError, msg=f"update_cart_item should reject {bad!r}") as u_ctx:
                            await update_cart_item(
                                s,
                                uid,
                                "D0001",
                                CartItemUpdateRequest(quantity=2),
                                budget=bad,  # type: ignore[arg-type]
                                now=_OPEN_DAY_IST,
                            )
                    self.assertEqual(u_ctx.exception.status_code, 422)
                    self.assertEqual(u_ctx.exception.code, "VALIDATION")

                # Verify zero mutations occurred across all rejected calls
                after = await self._snapshot_cart_db(sf, uid)
                self.assertEqual(after["carts"][0]["version"], 1)  # type: ignore[index]
                self.assertEqual(after["items"], [("D0001", 1, 343)])
                self.assertEqual(
                    after["confirmations"][pend_id],  # type: ignore[index]
                    ConfirmationStatusEnum.PENDING,
                )
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_08_availability_clock_captured_after_lock_wait(self) -> None:
        """O-03: Clock read after lock wait rejects mutations crossing closing boundary (23:00 IST)."""

        async def _run() -> None:
            eng = create_async_engine(self.test_url, pool_size=6, max_overflow=6)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                uid = await self._create_user(sf)
                before_close = datetime(2026, 6, 15, 22, 59, 50, tzinfo=IST)
                after_close = datetime(2026, 6, 15, 23, 0, 1, tzinfo=IST)
                async with sf() as s:
                    await add_to_cart(
                        s, uid, CartItemAddRequest(dish_id="D0001", quantity=1), now=before_close
                    )
                snap0 = await self._snapshot_cart_db(sf, uid)
                pend_id = await self._insert_confirmation(
                    sf,
                    user_id=uid,
                    cart_id=snap0["carts"][0]["id"],  # type: ignore[index]
                    cart_version=1,
                    restaurant_id="R001",
                    status=ConfirmationStatusEnum.PENDING,
                )

                clock_state = {"now": before_close}
                observed_clocks: list[datetime] = []

                def _controlled_now(arg: datetime | None = None) -> datetime:
                    if arg is not None:
                        return arg.astimezone(IST)
                    current = clock_state["now"]
                    observed_clocks.append(current)
                    return current

                # Test both add_to_cart and positive update_cart_item crossing 23:00 IST during lock wait
                for label, call_fn in (
                    (
                        "add_to_cart",
                        lambda s: add_to_cart(
                            s, uid, CartItemAddRequest(dish_id="D0013", quantity=1)
                        ),
                    ),
                    (
                        "update_cart_item",
                        lambda s: update_cart_item(
                            s, uid, "D0001", CartItemUpdateRequest(quantity=2)
                        ),
                    ),
                ):
                    clock_state["now"] = before_close
                    observed_clocks.clear()
                    prof_locked = asyncio.Event()
                    release_prof = asyncio.Event()

                    async def _blocker() -> None:
                        async with sf() as raw_s:
                            wrapped = _PauseAfterStatementSession(
                                raw_s,
                                trigger=lambda stmt: "FROM user_profiles" in str(stmt)
                                and "FOR UPDATE" in str(stmt).upper(),
                                on_hit=lambda: _hold_event(prof_locked, release_prof),
                            )
                            await update_user_profile(
                                wrapped,  # type: ignore[arg-type]
                                uid,
                                ProfileUpdateRequest(budget=1200 if label == "add_to_cart" else 1300),
                            )

                    async def _mutator() -> None:
                        await asyncio.wait_for(prof_locked.wait(), timeout=5.0)
                        async with sf() as s:
                            await call_fn(s)

                    with patch(
                        "app.services.cart_service.resolve_ist_now",
                        side_effect=_controlled_now,
                    ):
                        t_blk = asyncio.create_task(_blocker())
                        t_mut = asyncio.create_task(_mutator())
                        try:
                            await asyncio.wait_for(prof_locked.wait(), timeout=5.0)
                            lock_rows = await _wait_for_blocking_pair(eng, timeout_seconds=5.0)
                            # Advance controlled clock past 23:00 IST while mutator waits on lock
                            clock_state["now"] = after_close
                            release_prof.set()
                            await asyncio.wait_for(t_blk, timeout=5.0)
                            with self.assertRaises(AppError) as ctx:
                                await asyncio.wait_for(t_mut, timeout=5.0)
                        finally:
                            await _cleanup_tasks(t_blk, t_mut, gates=(release_prof,))

                    self.assertEqual(ctx.exception.status_code, 409)
                    self.assertEqual(ctx.exception.code, "RESTAURANT_CLOSED")
                    self.assertEqual(observed_clocks, [after_close])
                    after = await self._snapshot_cart_db(sf, uid)
                    self.assertEqual(after["carts"][0]["version"], 1)  # type: ignore[index]
                    self.assertEqual(after["items"], [("D0001", 1, 343)])
                    self.assertEqual(
                        after["confirmations"][pend_id],  # type: ignore[index]
                        ConfirmationStatusEnum.PENDING,
                    )
                    print(
                        f"O-03 {label}: pg_locks={lock_rows} captured_clock={observed_clocks[0].isoformat()} "
                        f"status={ctx.exception.status_code} code={ctx.exception.code}"
                    )
            finally:
                await eng.dispose()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
