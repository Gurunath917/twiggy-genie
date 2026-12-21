import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import uuid4

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import configure_mappers, selectinload

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db as app_db  # noqa: E402
import app.db.session as db_session  # noqa: E402
import app.models  # noqa: E402, F401
from app.db.base import Base  # noqa: E402
from app.db.validation import (  # noqa: E402
    APPROVED_HOSTS,
    APPROVED_PORT,
    APPROVED_TEST_DB,
    validate_database_url,
)
from app.models import (  # noqa: E402
    Allergen,
    Cart,
    CartItem,
    ChatMessage,
    ConfirmationStatusEnum,
    DietEnum,
    Dish,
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

def validate_test_database_url(url: str | None) -> str:
    """Strictly validate that the target URL points only to the approved disposable test DB."""
    return validate_database_url(url, allowed_db=APPROVED_TEST_DB)


def _constraint_name(exc: IntegrityError) -> str | None:
    cause = getattr(exc.orig, "__cause__", None)
    if cause is not None and getattr(cause, "constraint_name", None):
        return str(cause.constraint_name)
    return getattr(exc.orig, "constraint_name", None)


class TestDatabaseFoundation(unittest.IsolatedAsyncioTestCase):
    """M1.2 isolated database migration, schema, and boundary tests."""

    _schema_ready: bool = False

    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_database_url = os.environ.get("DATABASE_URL")
        try:
            cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
            os.environ["DATABASE_URL"] = cls.test_url
            db_session.reset_db_state()
            cls.alembic_cfg = Config(str(BACKEND_DIR / "alembic.ini"))
            cls.alembic_cfg.attributes["configure_logger"] = False
            asyncio.run(cls._verify_connected_db())
            command.upgrade(cls.alembic_cfg, "head")
            cls._schema_ready = True
        except Exception:
            cls._restore_env()
            raise

    @classmethod
    async def _verify_connected_db(cls) -> None:
        eng = create_async_engine(cls.test_url)
        try:
            async with eng.connect() as conn:
                db_name = (
                    await conn.execute(text("SELECT current_database()"))
                ).scalar()
                if db_name != APPROVED_TEST_DB:
                    raise RuntimeError(
                        f"Aborting: connected to '{db_name}', expected '{APPROVED_TEST_DB}'."
                    )
        finally:
            await eng.dispose()

    @classmethod
    def _restore_env(cls) -> None:
        if cls._prev_database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = cls._prev_database_url
        asyncio.run(db_session.reset_db_state_async())

    @classmethod
    def tearDownClass(cls) -> None:
        cls._restore_env()

    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(self.test_url)
        async with self.engine.connect() as conn:
            db_name = (await conn.execute(text("SELECT current_database()"))).scalar()
            if db_name != APPROVED_TEST_DB:
                raise RuntimeError(
                    f"Aborting: connected to '{db_name}', expected '{APPROVED_TEST_DB}'."
                )
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    def _assert_constraint(self, exc: IntegrityError, expected_name: str) -> None:
        actual = _constraint_name(exc)
        if actual is not None:
            self.assertEqual(
                actual,
                expected_name,
                f"Expected constraint '{expected_name}', got '{actual}'.",
            )
        else:
            self.assertIn(expected_name, str(exc.orig))

    def test_lazy_db_initialization_and_reset(self) -> None:
        asyncio.run(db_session.reset_db_state_async())
        self.assertIsNone(db_session._engine)
        self.assertIsNone(db_session._session_factory)
        self.assertFalse(hasattr(app_db, "engine"))
        self.assertFalse(hasattr(app_db, "AsyncSessionLocal"))
        eng = db_session.get_engine()
        self.assertIsNotNone(eng)
        with self.assertRaises(RuntimeError):
            db_session.reset_db_state()
        asyncio.run(db_session.reset_db_state_async())
        self.assertIsNone(db_session._engine)

    def test_isolation_rejects_unsafe_targets(self) -> None:
        with self.assertRaises(RuntimeError):
            validate_test_database_url(None)
        for bad_url in (
            "",
            "postgresql+asyncpg://u:p@localhost:5433/twiggy_genie",
            "postgresql+asyncpg://u:p@localhost:5433/other_test_db",
            "postgresql+asyncpg://u:p@prod-db.internal:5433/twiggy_genie_m12_test",
            "postgresql+asyncpg://u:p@localhost:5432/twiggy_genie_m12_test",
            "postgresql+asyncpg://u:p@localhost:5433/twiggy_genie_m12_test?sslmode=disable",
            "postgresql+asyncpg://u:p@localhost:5433/twiggy_genie_m12_test#frag",
            "postgresql+asyncpg://u:p@localhost:5433/twiggy_genie_m12_test/extra",
            "postgresql+asyncpg://localhost:5433/twiggy_genie_m12_test",
            "sqlite+aiosqlite:///tmp/test.db",
            "not-a-url",
        ):
            with self.assertRaises(RuntimeError, msg=f"Should reject {bad_url}"):
                validate_test_database_url(bad_url)

    def test_sqlalchemy_mappers_configure(self) -> None:
        configure_mappers()
        self.assertEqual(len(Base.metadata.tables), 14)

    def test_isolated_migration_round_trip(self) -> None:
        import logging

        managed_names = (
            "twiggy_genie",
            "twiggy_genie.errors",
            "uvicorn.access",
            "uvicorn.error",
            "sqlalchemy.engine",
        )
        before_state = {
            name: (
                logging.getLogger(name).disabled,
                list(logging.getLogger(name).handlers),
                list(logging.getLogger(name).filters),
            )
            for name in managed_names
        }
        try:
            command.downgrade(self.alembic_cfg, "base")
            command.upgrade(self.alembic_cfg, "head")
            TestDatabaseFoundation._schema_ready = True
        except Exception:
            TestDatabaseFoundation._schema_ready = False
            raise
        after_state = {
            name: (
                logging.getLogger(name).disabled,
                list(logging.getLogger(name).handlers),
                list(logging.getLogger(name).filters),
            )
            for name in managed_names
        }
        self.assertEqual(after_state, before_state)

    async def test_no_schema_drift_after_upgrade(self) -> None:
        async with self.engine.connect() as conn:
            def _compare(sync_conn):
                ctx = MigrationContext.configure(
                    sync_conn, opts={"compare_type": True}
                )
                return compare_metadata(ctx, Base.metadata)

            diffs = await conn.run_sync(_compare)
        self.assertEqual(diffs, [], f"Unexpected schema drift: {diffs}")

    async def test_postgres_schema_enums_indexes_and_fingerprint_type(self) -> None:
        async with self.engine.connect() as conn:
            tables = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            self.assertEqual(
                tables,
                {
                    "allergens",
                    "users",
                    "user_profiles",
                    "user_allergens",
                    "restaurants",
                    "dishes",
                    "dish_allergens",
                    "carts",
                    "cart_items",
                    "order_confirmations",
                    "orders",
                    "order_items",
                    "order_events",
                    "chat_messages",
                    "alembic_version",
                },
            )

            enum_rows = (
                await conn.execute(
                    text(
                        "SELECT typname FROM pg_type t "
                        "JOIN pg_namespace n ON n.oid = t.typnamespace "
                        "WHERE t.typtype = 'e' AND n.nspname = 'public'"
                    )
                )
            ).scalars().all()
            self.assertEqual(
                set(enum_rows),
                {
                    "diet_enum",
                    "veg_type_enum",
                    "order_status_enum",
                    "confirmation_status_enum",
                    "eta_source_enum",
                },
            )

            fp_col = (
                await conn.execute(
                    text(
                        "SELECT data_type, character_maximum_length "
                        "FROM information_schema.columns "
                        "WHERE table_schema = 'public' "
                        "AND table_name = 'order_confirmations' "
                        "AND column_name = 'order_fingerprint'"
                    )
                )
            ).one()
            self.assertEqual(fp_col[0], "character")
            self.assertEqual(fp_col[1], 64)

            idx_rows = (
                await conn.execute(
                    text(
                        "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
                    )
                )
            ).scalars().all()
            self.assertIn("uq_users_username_lower", idx_rows)
            self.assertIn("uq_active_cart_per_user", idx_rows)

    async def _seed_minimal_graph(self, session: AsyncSession) -> dict[str, object]:
        suffix = uuid4().hex[:6]
        allergen = Allergen(code=f"peanut_{suffix}", label="Peanut")
        user = User(username=f"TestUser_{suffix}", password_hash="argon2id$hash")
        rest_id = f"R{suffix[:5]}"
        dish_id = f"D{suffix[:5]}"
        restaurant = Restaurant(
            id=rest_id,
            name="Test Kitchen",
            city="Bengaluru",
            cuisine="South Indian",
            description="Test description",
            lat=12.9716,
            lng=77.5946,
            rating=Decimal("4.5"),
            open_hours="10:00-23:00",
            is_open=True,
            price_band=2,
        )
        dish = Dish(
            id=dish_id,
            restaurant_id=rest_id,
            name="Mild Idli",
            veg_type=VegTypeEnum.VEG,
            jain_friendly=True,
            spice_level=0,
            price=150,
            prep_minutes=15,
            rating=Decimal("4.2"),
        )
        session.add_all([allergen, user, restaurant, dish])
        await session.flush()
        profile = UserProfile(
            user_id=user.id,
            diet=DietEnum.JAIN,
            city="Bengaluru",
            budget_max=500,
        )
        session.add(profile)
        await session.flush()
        return {
            "user": user,
            "profile": profile,
            "restaurant": restaurant,
            "dish": dish,
            "allergen": allergen,
            "suffix": suffix,
        }

    async def test_enum_serialization_and_zero_spice_level(self) -> None:
        async with self.session_factory() as session:
            async with session.begin():
                data = await self._seed_minimal_graph(session)
                dish: Dish = data["dish"]  # type: ignore[assignment]
                profile: UserProfile = data["profile"]  # type: ignore[assignment]
                self.assertEqual(dish.spice_level, 0)
                self.assertEqual(dish.veg_type, VegTypeEnum.VEG)
                self.assertEqual(profile.diet, DietEnum.JAIN)
                await session.rollback()

    async def test_catalog_user_and_cart_boundaries(self) -> None:
        async with self.session_factory() as session:
            async with session.begin():
                data = await self._seed_minimal_graph(session)
                user: User = data["user"]  # type: ignore[assignment]
                rest: Restaurant = data["restaurant"]  # type: ignore[assignment]
                dish: Dish = data["dish"]  # type: ignore[assignment]
                suffix: str = data["suffix"]  # type: ignore[assignment]

                # Duplicate lowercase username rejected
                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(
                            User(username=f"testuser_{suffix}", password_hash="x")
                        )
                        await session.flush()
                self._assert_constraint(ctx.exception, "uq_users_username_lower")

                # Invalid allergen FK rejected
                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(
                            UserAllergen(user_id=user.id, allergen_code="invalid_tok")
                        )
                        await session.flush()
                self._assert_constraint(
                    ctx.exception, "fk_user_allergens_allergen_code_allergens"
                )

                # user_profiles.budget_max: NULL (pass), 1 (pass), 0 (fail)
                async with session.begin_nested():
                    u_null = User(username=f"u_null_{suffix}", password_hash="x")
                    session.add(u_null)
                    await session.flush()
                    session.add(
                        UserProfile(
                            user_id=u_null.id,
                            diet=DietEnum.VEG,
                            city="Pune",
                            budget_max=None,
                        )
                    )
                    await session.flush()

                async with session.begin_nested():
                    u_one = User(username=f"u_one_{suffix}", password_hash="x")
                    session.add(u_one)
                    await session.flush()
                    session.add(
                        UserProfile(
                            user_id=u_one.id,
                            diet=DietEnum.VEG,
                            city="Pune",
                            budget_max=1,
                        )
                    )
                    await session.flush()

                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        u_zero = User(username=f"u_zero_{suffix}", password_hash="x")
                        session.add(u_zero)
                        await session.flush()
                        session.add(
                            UserProfile(
                                user_id=u_zero.id,
                                diet=DietEnum.VEG,
                                city="Pune",
                                budget_max=0,
                            )
                        )
                        await session.flush()
                self._assert_constraint(
                    ctx.exception, "ck_user_profiles_budget_max_positive"
                )

                # restaurants.price_band: 1, 4 (pass); 0, 5 (fail)
                for ok_pb in (1, 4):
                    async with session.begin_nested():
                        session.add(
                            Restaurant(
                                id=f"R{uuid4().hex[:6]}",
                                name="Valid PB",
                                city="Delhi",
                                cuisine="Chinese",
                                description="Desc",
                                lat=28.6,
                                lng=77.2,
                                rating=Decimal("4.0"),
                                open_hours="10:00-23:00",
                                is_open=True,
                                price_band=ok_pb,
                            )
                        )
                        await session.flush()

                for bad_pb in (0, 5):
                    with self.assertRaises(IntegrityError) as ctx:
                        async with session.begin_nested():
                            session.add(
                                Restaurant(
                                    id=f"R{uuid4().hex[:6]}",
                                    name="Bad PB",
                                    city="Delhi",
                                    cuisine="Chinese",
                                    description="Desc",
                                    lat=28.6,
                                    lng=77.2,
                                    rating=Decimal("4.0"),
                                    open_hours="10:00-23:00",
                                    is_open=True,
                                    price_band=bad_pb,
                                )
                            )
                            await session.flush()
                    self._assert_constraint(
                        ctx.exception, "ck_restaurants_price_band_range"
                    )

                # dishes: price 1 (pass), -1/0 (fail); spice_level 0,5 (pass), -1,6 (fail); prep 10,30 (pass), 9,31 (fail)
                for field, ok_val in (
                    ("price", 1),
                    ("spice_level", 5),
                    ("prep_minutes", 10),
                    ("prep_minutes", 30),
                ):
                    async with session.begin_nested():
                        kw = {
                            "id": f"D{uuid4().hex[:6]}",
                            "restaurant_id": rest.id,
                            "name": "OK Dish",
                            "veg_type": VegTypeEnum.VEG,
                            "jain_friendly": True,
                            "spice_level": 1,
                            "price": 100,
                            "prep_minutes": 15,
                            "rating": Decimal("4.0"),
                        }
                        kw[field] = ok_val
                        session.add(Dish(**kw))
                        await session.flush()

                for bad_kw, c_name in (
                    ({"price": -1}, "ck_dishes_price_positive"),
                    ({"price": 0}, "ck_dishes_price_positive"),
                    ({"spice_level": -1}, "ck_dishes_spice_level_range"),
                    ({"spice_level": 6}, "ck_dishes_spice_level_range"),
                    ({"prep_minutes": 9}, "ck_dishes_prep_minutes_range"),
                    ({"prep_minutes": 31}, "ck_dishes_prep_minutes_range"),
                ):
                    with self.assertRaises(IntegrityError) as ctx:
                        async with session.begin_nested():
                            kw = {
                                "id": f"D{uuid4().hex[:6]}",
                                "restaurant_id": rest.id,
                                "name": "Bad Dish",
                                "veg_type": VegTypeEnum.VEG,
                                "jain_friendly": True,
                                "spice_level": 1,
                                "price": 100,
                                "prep_minutes": 15,
                                "rating": Decimal("4.0"),
                            }
                            kw.update(bad_kw)
                            session.add(Dish(**kw))
                            await session.flush()
                    self._assert_constraint(ctx.exception, c_name)

                # chat_messages.role: 'user' (pass), 'system' (fail)
                async with session.begin_nested():
                    session.add(
                        ChatMessage(user_id=user.id, role="user", content="hello")
                    )
                    await session.flush()

                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(
                            ChatMessage(
                                user_id=user.id, role="system", content="injected"
                            )
                        )
                        await session.flush()
                self._assert_constraint(ctx.exception, "ck_chat_messages_role_valid")

                # Partial unique index uq_active_cart_per_user
                cart = Cart(user_id=user.id, restaurant_id=rest.id, status="ACTIVE")
                session.add(cart)
                await session.flush()

                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(
                            Cart(user_id=user.id, restaurant_id=rest.id, status="ACTIVE")
                        )
                        await session.flush()
                self._assert_constraint(ctx.exception, "uq_active_cart_per_user")

                session.add(
                    Cart(user_id=user.id, restaurant_id=rest.id, status="CHECKED_OUT")
                )
                await session.flush()

                # cart_items: quantity 1, 50 (pass), 0, 51 (fail); unit_price_snapshot 1 (pass), -1, 0 (fail)
                for ok_qty in (1, 50):
                    d_extra = Dish(
                        id=f"D{uuid4().hex[:6]}",
                        restaurant_id=rest.id,
                        name="Extra",
                        veg_type=VegTypeEnum.VEG,
                        jain_friendly=True,
                        spice_level=1,
                        price=100,
                        prep_minutes=15,
                        rating=Decimal("4.0"),
                    )
                    session.add(d_extra)
                    await session.flush()
                    session.add(
                        CartItem(
                            cart_id=cart.id,
                            dish_id=d_extra.id,
                            quantity=ok_qty,
                            unit_price_snapshot=1,
                        )
                    )
                    await session.flush()

                for bad_qty in (0, 51):
                    with self.assertRaises(IntegrityError) as ctx:
                        async with session.begin_nested():
                            session.add(
                                CartItem(
                                    cart_id=cart.id,
                                    dish_id=dish.id,
                                    quantity=bad_qty,
                                    unit_price_snapshot=100,
                                )
                            )
                            await session.flush()
                    self._assert_constraint(ctx.exception, "ck_cart_items_quantity_range")

                for bad_price in (-1, 0):
                    with self.assertRaises(IntegrityError) as ctx:
                        async with session.begin_nested():
                            session.add(
                                CartItem(
                                    cart_id=cart.id,
                                    dish_id=dish.id,
                                    quantity=1,
                                    unit_price_snapshot=bad_price,
                                )
                            )
                            await session.flush()
                    self._assert_constraint(
                        ctx.exception, "ck_cart_items_unit_price_positive"
                    )

                # Duplicate (cart_id, dish_id) rejected
                session.add(
                    CartItem(
                        cart_id=cart.id,
                        dish_id=dish.id,
                        quantity=2,
                        unit_price_snapshot=150,
                    )
                )
                await session.flush()

                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(
                            CartItem(
                                cart_id=cart.id,
                                dish_id=dish.id,
                                quantity=1,
                                unit_price_snapshot=150,
                            )
                        )
                        await session.flush()
                self._assert_constraint(ctx.exception, "uq_cart_items_cart_dish")

                await session.rollback()

    async def test_consent_boundaries_orders_and_append_only_events(self) -> None:
        async with self.session_factory() as session:
            async with session.begin():
                data = await self._seed_minimal_graph(session)
                user: User = data["user"]  # type: ignore[assignment]
                rest: Restaurant = data["restaurant"]  # type: ignore[assignment]
                dish: Dish = data["dish"]  # type: ignore[assignment]
                cart = Cart(user_id=user.id, restaurant_id=rest.id, status="ACTIVE")
                session.add(cart)
                await session.flush()

                now = datetime.now(timezone.utc)

                def _make_conf(
                    total: int,
                    req_second: bool,
                    first_at: datetime | None = None,
                    second_at: datetime | None = None,
                ) -> OrderConfirmation:
                    return OrderConfirmation(
                        user_id=user.id,
                        cart_id=cart.id,
                        cart_version=1,
                        order_fingerprint="a" * 64,
                        restaurant_id=rest.id,
                        items_snapshot=[],
                        total_amount=total,
                        eta_minutes=30,
                        eta_source=EtaSourceEnum.CITY_CENTROID,
                        eta_is_estimated=True,
                        delivery_address="Bengaluru (centroid)",
                        delivery_lat=12.97,
                        delivery_lng=77.59,
                        requires_second_confirmation=req_second,
                        first_consented_at=first_at,
                        second_consented_at=second_at,
                        expires_at=now + timedelta(minutes=5),
                    )

                # 2000 with second_confirmation=False -> PASS
                async with session.begin_nested():
                    session.add(_make_conf(2000, False))
                    await session.flush()

                # 2000 with second_confirmation=True -> FAIL
                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(_make_conf(2000, True))
                        await session.flush()
                self._assert_constraint(
                    ctx.exception, "ck_order_confirmations_second_confirmation_threshold"
                )

                # 2001 with second_confirmation=False -> FAIL
                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(_make_conf(2001, False))
                        await session.flush()
                self._assert_constraint(
                    ctx.exception, "ck_order_confirmations_second_confirmation_threshold"
                )

                # 2001 with second_confirmation=True -> PASS
                async with session.begin_nested():
                    session.add(_make_conf(2001, True))
                    await session.flush()

                # Second consent without first consent -> FAIL
                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(_make_conf(2001, True, None, now))
                        await session.flush()
                self._assert_constraint(
                    ctx.exception, "ck_order_confirmations_second_consent_requires_first"
                )

                # Second consent earlier than first consent -> FAIL
                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(
                            _make_conf(
                                2001,
                                True,
                                now,
                                now - timedelta(seconds=10),
                            )
                        )
                        await session.flush()
                self._assert_constraint(
                    ctx.exception, "ck_order_confirmations_second_consent_requires_first"
                )

                # Valid chronological consent timestamps -> PASS
                conf = _make_conf(2001, True, now, now + timedelta(seconds=5))
                conf.status = ConfirmationStatusEnum.CONSUMED
                conf.consumed_at = now + timedelta(seconds=5)
                session.add(conf)
                await session.flush()

                order = Order(
                    user_id=user.id,
                    restaurant_id=rest.id,
                    confirmation_id=conf.confirmation_id,
                    status=OrderStatusEnum.PLACED,
                    total_amount=2001,
                    eta_minutes=30,
                    eta_source=EtaSourceEnum.CITY_CENTROID,
                    eta_is_estimated=True,
                    delivery_address="Bengaluru (centroid)",
                    delivery_lat=12.97,
                    delivery_lng=77.59,
                )
                session.add(order)
                await session.flush()
                conf.order_id = order.id
                await session.flush()

                # Duplicate order for same confirmation_id -> FAIL
                with self.assertRaises(IntegrityError) as ctx:
                    async with session.begin_nested():
                        session.add(
                            Order(
                                user_id=user.id,
                                restaurant_id=rest.id,
                                confirmation_id=conf.confirmation_id,
                                status=OrderStatusEnum.PLACED,
                                total_amount=2001,
                                eta_minutes=30,
                                eta_source=EtaSourceEnum.CITY_CENTROID,
                                eta_is_estimated=True,
                                delivery_address="Bengaluru (centroid)",
                                delivery_lat=12.97,
                                delivery_lng=77.59,
                            )
                        )
                        await session.flush()
                self._assert_constraint(ctx.exception, "uq_orders_confirmation_id")

                # Explicit eager loading + runtime append-only order_events mutation test
                session.add(
                    OrderItem(
                        order_id=order.id,
                        dish_id=dish.id,
                        dish_name=dish.name,
                        quantity=1,
                        unit_price=150,
                    )
                )
                evt = OrderEvent(
                    order_id=order.id,
                    from_status=None,
                    to_status=OrderStatusEnum.PLACED,
                    note="Initial placement",
                )
                session.add(evt)
                await session.flush()

                loaded_order = (
                    await session.execute(
                        select(Order)
                        .where(Order.id == order.id)
                        .options(
                            selectinload(Order.events),
                            selectinload(Order.items),
                        )
                    )
                ).scalar_one()
                self.assertEqual(len(loaded_order.events), 1)
                self.assertEqual(len(loaded_order.items), 1)

                # Removing from ORM collection must NOT orphan-delete OrderEvent;
                # disassociation raises IntegrityError (NOT NULL order_id) and rolls back cleanly.
                evt_id = evt.id
                with self.assertRaises(IntegrityError):
                    async with session.begin_nested():
                        loaded_order.events.remove(evt)
                        await session.flush()
                persisted_evt = await session.get(OrderEvent, evt_id)
                self.assertIsNotNone(persisted_evt)

                await session.rollback()


if __name__ == "__main__":
    unittest.main()
