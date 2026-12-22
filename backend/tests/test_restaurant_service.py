import asyncio
from datetime import datetime, time, timezone
import json
import os
from pathlib import Path
import socket
import sys
import unittest
from uuid import uuid4

import asyncpg
from pydantic import ValidationError
from sqlalchemy import delete, event, exists, func, select, text
from sqlalchemy.dialects.postgresql import asyncpg as sa_asyncpg
from sqlalchemy.exc import (
    DBAPIError,
    DataError,
    IntegrityError,
    InterfaceError,
    InvalidRequestError,
    OperationalError,
    ProgrammingError,
    TimeoutError as SQLTimeoutError,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
RAW_DATASET_DIR = PROJECT_ROOT / "data" / "raw" / "twiggy_genie_v1"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.errors import AppError  # noqa: E402
from app.db.errors import is_db_connectivity_error  # noqa: E402
from app.models import (  # noqa: E402
    Allergen,
    DietEnum,
    Dish,
    DishAllergen,
    EtaSourceEnum,
    Restaurant,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from app.schemas.restaurant import (  # noqa: E402
    SUPPORTED_CITIES,
    RestaurantQuery,
    RestaurantSummaryOut,
)
from app.services.availability import (  # noqa: E402
    IST,
    is_restaurant_open,
    is_within_open_hours,
    parse_open_hours,
    resolve_ist_now,
)
from app.services.eta import (  # noqa: E402
    compute_travel_eta_minutes,
    haversine_km,
    resolve_restaurant_eta,
)
from app.services.restaurant_service import (  # noqa: E402
    get_restaurant_by_id,
    search_restaurants,
)
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

_EXPECTED_BLR_ALL_IDS = {
    "R001", "R007", "R013", "R019", "R025",
    "R031", "R037", "R043", "R049", "R055",
    "R061", "R067", "R073", "R079", "R085",
    "R091", "R097", "R103", "R109", "R115",
}
_EXPECTED_BLR_JAIN_IDS = {
    "R001", "R007", "R025", "R031", "R043", "R049",
    "R055", "R073", "R079", "R085", "R097", "R103",
}
_EXPECTED_BLR_VEG_FIVE_ALLERGENS = {
    "R001", "R025", "R043", "R049", "R073", "R085", "R097",
}
_EXPECTED_PUNE_DESSERT_ETAS = {
    "R023": 19,
    "R047": 26,
    "R095": 25,
    "R119": 27,
}
_WRITE_SQL_KEYWORDS = frozenset(
    {"INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE", "ALTER", "DROP", "CREATE"}
)


def _first_sql_keyword(statement: str) -> str:
    stripped = statement.lstrip()
    if not stripped:
        return ""
    return stripped.split(None, 1)[0].upper()


async def _verify_connected_test_db(conn_or_session) -> None:
    """Explicit guard (immune to python -O) verifying connection targets the disposable DB."""
    db_name = (await conn_or_session.execute(text("SELECT current_database()"))).scalar_one()
    if db_name != APPROVED_TEST_DB:
        raise RuntimeError(f"Unsafe target database: {db_name!r}; expected {APPROVED_TEST_DB!r}.")


class TestAvailabilityEtaAndSchemasUnits(unittest.TestCase):
    """Pure unit tests (no database access) for availability, ETA, schemas, and DB error classification."""

    def test_01_parse_open_hours_valid_and_malformed(self) -> None:
        self.assertEqual(parse_open_hours("10:00-23:00"), (time(10, 0), time(23, 0)))
        self.assertEqual(parse_open_hours("18:00-02:00"), (time(18, 0), time(2, 0)))
        self.assertEqual(parse_open_hours("00:00-23:59"), (time(0, 0), time(23, 59)))
        for bad in (
            "",
            "bad",
            "9:00-22:00",
            "10:00-24:00",
            "24:00-23:00",
            "25:00-10:00",
            "10:60-22:00",
            "10:00-22:99",
            "10:00 - 23:00",
            "10:00-23:00:00",
            "10:00-23:00\n",
            "10:00-23:00 IST",
            "10:00-23:00x",
        ):
            self.assertIsNone(parse_open_hours(bad), f"Expected None for {bad!r}")

    def test_02_availability_boundaries_overnight_utc_and_naive(self) -> None:
        # Normal interval: 10:00-23:00 IST
        self.assertFalse(
            is_within_open_hours("10:00-23:00", datetime(2026, 12, 22, 9, 59, 59, tzinfo=IST))
        )
        self.assertTrue(
            is_within_open_hours("10:00-23:00", datetime(2026, 12, 22, 10, 0, 0, tzinfo=IST))
        )
        self.assertTrue(
            is_within_open_hours("10:00-23:00", datetime(2026, 12, 22, 22, 59, 59, tzinfo=IST))
        )
        self.assertFalse(
            is_within_open_hours("10:00-23:00", datetime(2026, 12, 22, 23, 0, 0, tzinfo=IST))
        )

        # Overnight interval: 18:00-02:00 IST
        self.assertFalse(
            is_within_open_hours("18:00-02:00", datetime(2026, 12, 22, 17, 59, 59, tzinfo=IST))
        )
        self.assertTrue(
            is_within_open_hours("18:00-02:00", datetime(2026, 12, 22, 18, 0, 0, tzinfo=IST))
        )
        self.assertTrue(
            is_within_open_hours("18:00-02:00", datetime(2026, 12, 23, 0, 0, 0, tzinfo=IST))
        )
        self.assertTrue(
            is_within_open_hours("18:00-02:00", datetime(2026, 12, 23, 1, 59, 59, tzinfo=IST))
        )
        self.assertFalse(
            is_within_open_hours("18:00-02:00", datetime(2026, 12, 23, 2, 0, 0, tzinfo=IST))
        )

        # Persisted closed override, malformed (incl. trailing newline/suffix), and equal start==end fail closed
        open_noon = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        self.assertFalse(is_restaurant_open(False, "10:00-23:00", now=open_noon))
        self.assertFalse(is_restaurant_open(True, "invalid", now=open_noon))
        self.assertFalse(is_restaurant_open(True, "10:00-23:00\n", now=open_noon))
        self.assertFalse(is_restaurant_open(True, "10:00-23:00 IST", now=open_noon))
        self.assertFalse(is_restaurant_open(True, "10:00-10:00", now=open_noon))

        # UTC-to-IST conversion: 04:30 UTC == 10:00 IST (exact inclusive start)
        self.assertTrue(
            is_restaurant_open(
                True, "10:00-23:00", now=datetime(2026, 12, 22, 4, 30, 0, tzinfo=timezone.utc)
            )
        )
        self.assertFalse(
            is_restaurant_open(
                True, "10:00-23:00", now=datetime(2026, 12, 22, 4, 29, 59, tzinfo=timezone.utc)
            )
        )

        # Naive datetime rejected across helpers (even when persisted_is_open=False)
        naive_dt = datetime(2026, 12, 22, 12, 0, 0)
        with self.assertRaises(ValueError):
            resolve_ist_now(naive_dt)
        with self.assertRaises(ValueError):
            is_within_open_hours("10:00-23:00", naive_dt)
        with self.assertRaises(ValueError):
            is_restaurant_open(False, "10:00-23:00", now=naive_dt)

    def test_03_eta_haversine_zero_coords_rounding_and_errors(self) -> None:
        # Zero distance -> 5-minute floor
        self.assertEqual(haversine_km(0.0, 0.0, 0.0, 0.0), 0.0)
        self.assertEqual(compute_travel_eta_minutes(0.0), 5)

        # Upward rounding: 1.7 km -> 1.7 / 20 * 60 = 5.1 -> 6 min
        self.assertEqual(compute_travel_eta_minutes(1.7), 6)

        # Independently verified Bengaluru -> Chennai distance (~290.172025 km) and ETA (871 min)
        dist = haversine_km(12.9716, 77.5946, 13.0827, 80.2707)
        self.assertAlmostEqual(dist, 290.172025, delta=0.01)
        self.assertEqual(compute_travel_eta_minutes(dist), 871)

        # Valid 0.0 user coordinates take priority (never treated as falsy/missing)
        eta, src, is_est = resolve_restaurant_eta(0.0, 0.0, 0.0, 0.0, (12.97, 77.59))
        self.assertEqual((eta, src, is_est), (5, EtaSourceEnum.USER_COORDINATES, False))

        # Centroid fallback when both user coords are None
        eta_c, src_c, est_c = resolve_restaurant_eta(12.97, 77.59, None, None, (12.97, 77.59))
        self.assertEqual((eta_c, src_c, est_c), (5, EtaSourceEnum.CITY_CENTROID, True))

        # Missing both user coords and centroid -> 422 VALIDATION
        with self.assertRaises(AppError) as ctx_missing:
            resolve_restaurant_eta(12.97, 77.59, None, None, None)
        self.assertEqual(ctx_missing.exception.status_code, 422)
        self.assertEqual(ctx_missing.exception.code, "VALIDATION")

        # Partial user coords -> 422 VALIDATION
        with self.assertRaises(AppError) as ctx_partial:
            resolve_restaurant_eta(12.97, 77.59, 12.97, None, (12.97, 77.59))
        self.assertEqual(ctx_partial.exception.status_code, 422)

        # Invalid & non-finite coordinates rejected
        for bad_lat, bad_lng in (
            (float("nan"), 77.5),
            (float("inf"), 77.5),
            (-91.0, 77.5),
            (12.9, 181.0),
            (True, 77.5),
        ):
            with self.assertRaises(ValueError):
                haversine_km(bad_lat, bad_lng, 12.9, 77.5)  # type: ignore[arg-type]

    def test_04_restaurant_query_and_schema_safety(self) -> None:
        # Textual HTTP integer string accepted
        q = RestaurantQuery(
            city="  bengaluru  ",
            cuisine=" south   indian ",
            name_query="  dosa  ",
            max_price_band="2",  # type: ignore[arg-type]
        )
        self.assertEqual(q.city, "bengaluru")
        self.assertEqual(q.cuisine, "south indian")
        self.assertEqual(q.name_query, "dosa")
        self.assertEqual(q.max_price_band, 2)

        # Invalid query inputs rejected
        for bad_kwargs in (
            {"max_price_band": 0},
            {"max_price_band": 5},
            {"max_price_band": True},
            {"max_price_band": 2.5},
            {"max_price_band": "2.5"},
            {"max_price_band": "abc"},
            {"city": "   "},
            {"cuisine": ""},
            {"city": "bad\x00city"},
            {"name_query": "bad\x00name"},
            {"name_query": "x" * 101},
            {"extra_field": "nope"},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad_kwargs}"):
                RestaurantQuery(**bad_kwargs)

        # MCP summary schema structurally excludes description and internal fields
        props = set(RestaurantSummaryOut.model_fields.keys())
        self.assertNotIn("description", props)
        self.assertNotIn("seed_checksum", props)
        self.assertNotIn("password_hash", props)

    def test_05_db_connectivity_classification_and_service_errors(self) -> None:
        # Shared-object SQLAlchemy asyncpg wrapper topology:
        # outer.orig is outer.__cause__ is translated driver error.
        shared_conn_translated = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("translated error")
        shared_conn_translated.__cause__ = asyncpg.ConnectionDoesNotExistError(
            "connection was closed"
        )
        shared_conn_outer = DBAPIError("SELECT 1", {}, shared_conn_translated)
        shared_conn_outer.__cause__ = shared_conn_translated
        self.assertIs(shared_conn_outer.orig, shared_conn_outer.__cause__)

        # Positive connectivity cases (direct & wrapped)
        positive_cases: list[tuple[str, BaseException]] = [
            ("direct socket.gaierror", socket.gaierror(-2, "Name or service not known")),
            ("direct ConnectionRefusedError", ConnectionRefusedError("refused")),
            ("direct TimeoutError", TimeoutError("timed out")),
            ("direct SQLTimeoutError", SQLTimeoutError("pool timeout")),
            ("direct PostgresConnectionError", asyncpg.PostgresConnectionError("lost")),
            ("direct CannotConnectNowError", asyncpg.CannotConnectNowError("starting")),
            ("direct TooManyConnectionsError", asyncpg.TooManyConnectionsError("full")),
            ("direct AdminShutdownError", asyncpg.AdminShutdownError("admin stop")),
            ("direct CrashShutdownError", asyncpg.CrashShutdownError("crash stop")),
            (
                "OperationalError(socket.gaierror)",
                OperationalError("SELECT 1", {}, socket.gaierror(-2, "dns")),
            ),
            (
                "InterfaceError(socket.gaierror)",
                InterfaceError("SELECT 1", {}, socket.gaierror(-2, "dns")),
            ),
            (
                "OperationalError(ConnectionRefusedError)",
                OperationalError("SELECT 1", {}, ConnectionRefusedError("refused")),
            ),
            (
                "DBAPIError(ConnectionRefusedError)",
                DBAPIError("SELECT 1", {}, ConnectionRefusedError("refused")),
            ),
            (
                "DBAPIError(socket.gaierror)",
                DBAPIError("SELECT 1", {}, socket.gaierror(-2, "dns")),
            ),
            (
                "DBAPIError(CannotConnectNowError)",
                DBAPIError("SELECT 1", {}, asyncpg.CannotConnectNowError("starting")),
            ),
            (
                "DBAPIError(shared translated ConnectionDoesNotExistError)",
                shared_conn_outer,
            ),
        ]
        # Cyclic non-connectivity DBAPIError wrapper must terminate cleanly with False
        cyc_a = DBAPIError("SELECT 1", {}, None)  # type: ignore[arg-type]
        cyc_b = DBAPIError("SELECT 1", {}, None)  # type: ignore[arg-type]
        cyc_a.__cause__ = cyc_b
        cyc_b.__cause__ = cyc_a

        # Shared-object negative controls
        shared_prog_translated = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("translated error")
        shared_prog_translated.__cause__ = ValueError("unrelated programming failure")
        shared_prog_outer = DBAPIError("SELECT 1", {}, shared_prog_translated)
        shared_prog_outer.__cause__ = shared_prog_translated
        self.assertIs(shared_prog_outer.orig, shared_prog_outer.__cause__)

        shared_cyc_translated = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("cyclic translated")
        shared_cyc_outer = DBAPIError("SELECT 1", {}, shared_cyc_translated)
        shared_cyc_outer.__cause__ = shared_cyc_translated
        shared_cyc_translated.__cause__ = shared_cyc_outer
        self.assertIs(shared_cyc_outer.orig, shared_cyc_outer.__cause__)

        shared_excl_inner = asyncpg.QueryCanceledError("canceled")
        shared_excl_inner.__cause__ = asyncpg.ConnectionDoesNotExistError(
            "should stay excluded"
        )
        shared_excl_translated = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("translated canceled")
        shared_excl_translated.__cause__ = shared_excl_inner
        shared_excl_outer = DBAPIError("SELECT 1", {}, shared_excl_translated)
        shared_excl_outer.__cause__ = shared_excl_translated
        self.assertIs(shared_excl_outer.orig, shared_excl_outer.__cause__)

        # Negative / excluded cases (must NOT map to 503)
        excluded_query_canceled = asyncpg.QueryCanceledError("canceled")
        excluded_query_canceled.__cause__ = ConnectionResetError("should stay excluded")
        excluded_runtime = RuntimeError("syntax bug")
        excluded_runtime.__cause__ = ConnectionRefusedError("should stay excluded")

        negative_cases: list[tuple[str, BaseException]] = [
            ("DBAPIError(RuntimeError)", DBAPIError("SELECT 1", {}, RuntimeError("boom"))),
            ("DBAPIError(RuntimeError->conn)", DBAPIError("SELECT 1", {}, excluded_runtime)),
            ("DBAPIError(UndefinedTableError)", DBAPIError("SELECT 1", {}, asyncpg.UndefinedTableError("missing"))),
            ("DBAPIError(cyclic)", cyc_a),
            ("DBAPIError(shared translated ValueError)", shared_prog_outer),
            ("DBAPIError(shared cyclic)", shared_cyc_outer),
            ("DBAPIError(shared excluded QueryCanceledError->conn)", shared_excl_outer),
            ("unrelated OSError", OSError(22, "Invalid argument")),
            ("IntegrityError(conn)", IntegrityError("INSERT", {}, ConnectionRefusedError("weird"))),
            ("ProgrammingError(gaierror)", ProgrammingError("SELECT", {}, socket.gaierror(-2, "weird"))),
            ("DataError(conn)", DataError("SELECT", {}, ConnectionRefusedError("weird"))),
            ("InvalidRequestError", InvalidRequestError("bad state")),
            ("OperationalError(SerializationError)", OperationalError("SELECT", {}, asyncpg.SerializationError("ser"))),
            ("OperationalError(DeadlockDetectedError)", OperationalError("SELECT", {}, asyncpg.DeadlockDetectedError("dl"))),
            ("OperationalError(UniqueViolationError)", OperationalError("SELECT", {}, asyncpg.UniqueViolationError("dup"))),
            ("asyncpg.QueryCanceledError", asyncpg.QueryCanceledError("canceled")),
            ("asyncpg.QueryCanceledError->conn", excluded_query_canceled),
            ("asyncpg.InterfaceError", asyncpg.InterfaceError("another operation is in progress")),
            ("ValueError", ValueError("ordinary error")),
            ("RuntimeError", RuntimeError("ordinary error")),
            ("asyncio.CancelledError", asyncio.CancelledError()),
        ]

        for label, exc in positive_cases:
            self.assertTrue(is_db_connectivity_error(exc), f"Expected True for {label}")
        for label, exc in negative_cases:
            self.assertFalse(is_db_connectivity_error(exc), f"Expected False for {label}")

        # Exercise both search_restaurants() and get_restaurant_by_id()
        class _FailSess:
            def __init__(self, exc: BaseException) -> None:
                self._exc = exc

            async def execute(self, *_a, **_kw):
                raise self._exc

        profile = UserProfile(
            user_id=uuid4(),
            diet=DietEnum.NONVEG,
            city="Bengaluru",
            budget_max=400,
            address_line=None,
            lat=None,
            lng=None,
        )
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)

        async def _verify_services() -> None:
            for label, exc in positive_cases:
                with self.assertRaises(AppError, msg=f"search_restaurants {label}") as ctx_s:
                    await search_restaurants(
                        _FailSess(exc),  # type: ignore[arg-type]
                        profile=profile,
                        allergen_codes=set(),
                        now=noon_ist,
                    )
                self.assertEqual(ctx_s.exception.status_code, 503)
                self.assertEqual(ctx_s.exception.code, "DATABASE_UNAVAILABLE")

                with self.assertRaises(AppError, msg=f"get_restaurant_by_id {label}") as ctx_g:
                    await get_restaurant_by_id(
                        _FailSess(exc),  # type: ignore[arg-type]
                        restaurant_id="R001",
                        profile=profile,
                        now=noon_ist,
                    )
                self.assertEqual(ctx_g.exception.status_code, 503)
                self.assertEqual(ctx_g.exception.code, "DATABASE_UNAVAILABLE")

            for label, exc in negative_cases:
                expected_type = type(exc)
                with self.assertRaises(expected_type, msg=f"search_restaurants {label}"):
                    await search_restaurants(
                        _FailSess(exc),  # type: ignore[arg-type]
                        profile=profile,
                        allergen_codes=set(),
                        now=noon_ist,
                    )
                with self.assertRaises(expected_type, msg=f"get_restaurant_by_id {label}"):
                    await get_restaurant_by_id(
                        _FailSess(exc),  # type: ignore[arg-type]
                        restaurant_id="R001",
                        profile=profile,
                        now=noon_ist,
                    )

        asyncio.run(_verify_services())


class TestRestaurantDiscoveryService(unittest.TestCase):
    """Service-level integration tests against the disposable test DB.

    Note: cls._seeded records only that setUpClass successfully committed a seed run;
    it does not track individual row ownership. Teardown deletes catalog rows
    (dish_allergens, dishes, restaurants, and unreferenced allergens) in the disposable
    DB only and never touches users, profiles, carts, or orders.
    """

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
                    asyncio.run(cls._cleanup_seeded_catalog())
            finally:
                cls._restore_env()
            raise

    @classmethod
    def _restore_env(cls) -> None:
        try:
            if cls._prev_database_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = cls._prev_database_url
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
                # Mark committed before engine disposal so disposal failure still triggers cleanup.
                cls._seeded = True
        finally:
            await eng.dispose()

    @classmethod
    async def _cleanup_seeded_catalog(cls) -> None:
        validated_url = validate_test_database_url(cls.test_url)
        eng = create_async_engine(validated_url)
        try:
            async with eng.begin() as conn:
                await _verify_connected_test_db(conn)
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
                asyncio.run(cls._cleanup_seeded_catalog())
        finally:
            cls._restore_env()

    def _make_profile(
        self,
        *,
        city: str = "Bengaluru",
        diet: DietEnum = DietEnum.NONVEG,
        lat: float | None = None,
        lng: float | None = None,
    ) -> UserProfile:
        return UserProfile(
            user_id=uuid4(),
            diet=diet,
            city=city,
            budget_max=400,
            address_line=None,
            lat=lat,
            lng=lng,
        )

    def test_01_city_defaults_override_centroid_and_max_price_band_counts(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)

        async def _run() -> None:
            validated_url = validate_test_database_url(self.test_url)
            eng = create_async_engine(validated_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            sql_statements: list[str] = []

            def _record(_conn, _cursor, statement, *_a, **_kw) -> None:
                sql_statements.append(_first_sql_keyword(str(statement)))

            event.listen(eng.sync_engine, "before_cursor_execute", _record)
            try:
                async with sf() as s:
                    # Independently verify Pune's persisted centroid across all 20 rows (incl. R065).
                    pune_count, pune_lat, pune_lng = (
                        await s.execute(
                            select(
                                func.count(Restaurant.id),
                                func.avg(Restaurant.lat),
                                func.avg(Restaurant.lng),
                            ).where(Restaurant.city == "Pune")
                        )
                    ).one()
                    self.assertEqual(pune_count, 20)
                    self.assertAlmostEqual(float(pune_lat), 18.511590, delta=1e-5)
                    self.assertAlmostEqual(float(pune_lng), 73.874473, delta=1e-5)
                    await s.rollback()

                    # 1. Profile city default (Bengaluru) with nonveg (veg_safe defaults False)
                    prof_blr = self._make_profile(city="Bengaluru", diet=DietEnum.NONVEG)
                    sql_statements.clear()
                    blr_all = await search_restaurants(
                        s, profile=prof_blr, allergen_codes=set(), open_only=False, now=noon_ist
                    )
                    self.assertEqual(len(blr_all), 20)
                    self.assertEqual({r.id for r in blr_all}, _EXPECTED_BLR_ALL_IDS)
                    # Exactly 2 read-only SQL queries (1 search + 1 centroid), zero N+1
                    self.assertEqual(len(sql_statements), 2)
                    self.assertFalse(set(sql_statements) & _WRITE_SQL_KEYWORDS)
                    self.assertEqual(
                        [(r.rating, r.id) for r in blr_all],
                        sorted([(r.rating, r.id) for r in blr_all], key=lambda x: (-x[0], x[1])),
                    )

                    # 2. Explicit city override uses searched city's centroid
                    #    and centroid is independent of active cuisine/open_only filters
                    sql_statements.clear()
                    all_pune = await search_restaurants(
                        s,
                        profile=prof_blr,
                        allergen_codes=set(),
                        city="  pUnE  ",
                        open_only=False,
                        now=noon_ist,
                    )
                    self.assertEqual(len(all_pune), 20)
                    self.assertFalse(set(sql_statements) & _WRITE_SQL_KEYWORDS)
                    self.assertTrue(all(r.city == "Pune" for r in all_pune))
                    self.assertTrue(all(r.eta_source == EtaSourceEnum.CITY_CENTROID for r in all_pune))
                    self.assertTrue(all(r.eta_is_estimated for r in all_pune))

                    sql_statements.clear()
                    pune_desserts = await search_restaurants(
                        s,
                        profile=prof_blr,
                        allergen_codes=set(),
                        city="Pune",
                        cuisine="  desserts ",
                        open_only=True,
                        now=noon_ist,
                    )
                    self.assertFalse(set(sql_statements) & _WRITE_SQL_KEYWORDS)
                    self.assertEqual(
                        {r.id for r in pune_desserts},
                        set(_EXPECTED_PUNE_DESSERT_ETAS.keys()),
                    )
                    pune_eta_map = {r.id: r.eta_minutes for r in all_pune}
                    for r in pune_desserts:
                        self.assertEqual(r.eta_minutes, _EXPECTED_PUNE_DESSERT_ETAS[r.id])
                        self.assertEqual(r.eta_minutes, pune_eta_map[r.id])

                    # 3. User coordinates take priority (1 single read-only SQL query)
                    prof_coords = self._make_profile(city="Bengaluru", lat=12.9716, lng=77.5946)
                    sql_statements.clear()
                    blr_coords = await search_restaurants(
                        s, profile=prof_coords, allergen_codes=set(), open_only=False, now=noon_ist
                    )
                    self.assertEqual(len(blr_coords), 20)
                    self.assertEqual(len(sql_statements), 1)
                    self.assertFalse(set(sql_statements) & _WRITE_SQL_KEYWORDS)
                    self.assertTrue(
                        all(r.eta_source == EtaSourceEnum.USER_COORDINATES for r in blr_coords)
                    )
                    self.assertTrue(all(not r.eta_is_estimated for r in blr_coords))

                    # 4. Aggregate max_price_band counts across all 6 cities (29, 85, 120, 120)
                    expected_counts = {1: 29, 2: 85, 3: 120, 4: 120}
                    for band, expected_total in expected_counts.items():
                        total = 0
                        for city_name in SUPPORTED_CITIES:
                            res = await search_restaurants(
                                s,
                                profile=prof_blr,
                                allergen_codes=set(),
                                city=city_name,
                                open_only=False,
                                veg_safe=False,
                                max_price_band=band,
                                now=noon_ist,
                            )
                            self.assertGreater(len(res), 0)
                            total += len(res)
                            self.assertTrue(all(r.price_band <= band for r in res))
                        self.assertEqual(total, expected_total, f"band={band}")
            finally:
                event.remove(eng.sync_engine, "before_cursor_execute", _record)
                await eng.dispose()

        asyncio.run(_run())

    def test_02_availability_windows_wildcards_errors_and_empty_centroid_skip(self) -> None:
        async def _run() -> None:
            validated_url = validate_test_database_url(self.test_url)
            eng = create_async_engine(validated_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            sql_statements: list[str] = []

            def _record(_conn, _cursor, statement, *_a, **_kw) -> None:
                sql_statements.append(_first_sql_keyword(str(statement)))

            event.listen(eng.sync_engine, "before_cursor_execute", _record)
            try:
                async with sf() as s:
                    prof = self._make_profile(city="Chennai", diet=DietEnum.NONVEG)
                    five_am_ist = datetime(2026, 12, 22, 5, 0, tzinfo=IST)

                    # 05:00 IST -> all closed; empty result executes ONLY 1 read-only query
                    sql_statements.clear()
                    at_5am = await search_restaurants(
                        s,
                        profile=prof,
                        allergen_codes=set(),
                        open_only=True,
                        now=five_am_ist,
                    )
                    self.assertEqual(at_5am, [])
                    self.assertEqual(len(sql_statements), 1)
                    self.assertFalse(set(sql_statements) & _WRITE_SQL_KEYWORDS)

                    # Effective out-of-hours availability: R001 (persisted open, 10:00-23:00)
                    # Excluded when open_only=True; browsable with serialized is_open=False when open_only=False.
                    blr_5am_open = await search_restaurants(
                        s,
                        profile=prof,
                        allergen_codes=set(),
                        city="Bengaluru",
                        open_only=True,
                        now=five_am_ist,
                    )
                    self.assertNotIn("R001", {r.id for r in blr_5am_open})

                    blr_5am_all = await search_restaurants(
                        s,
                        profile=prof,
                        allergen_codes=set(),
                        city="Bengaluru",
                        open_only=False,
                        now=five_am_ist,
                    )
                    self.assertEqual(len(blr_5am_all), 20)
                    r001_5am = next(r for r in blr_5am_all if r.id == "R001")
                    self.assertTrue(r001_5am.persisted_is_open)
                    self.assertFalse(r001_5am.is_open_now)
                    self.assertFalse(r001_5am.to_rest_out().is_open)

                    persisted_flag = (
                        await s.execute(select(Restaurant.is_open).where(Restaurant.id == "R001"))
                    ).scalar_one()
                    self.assertTrue(persisted_flag)

                    # 01:00 IST -> overnight Chennai restaurants open (4)
                    at_1am_chn = await search_restaurants(
                        s,
                        profile=prof,
                        allergen_codes=set(),
                        city="Chennai",
                        open_only=True,
                        now=datetime(2026, 12, 23, 1, 0, tzinfo=IST),
                    )
                    self.assertEqual(len(at_1am_chn), 4)
                    self.assertTrue(all(r.open_hours == "18:00-02:00" for r in at_1am_chn))
                    self.assertTrue(all(r.is_open_now for r in at_1am_chn))

                    # 23:00 IST -> across all cities, only the 12 overnight restaurants are open
                    overnight_all = []
                    for city_name in SUPPORTED_CITIES:
                        overnight_all.extend(
                            await search_restaurants(
                                s,
                                profile=prof,
                                allergen_codes=set(),
                                city=city_name,
                                open_only=True,
                                now=datetime(2026, 12, 22, 23, 0, tzinfo=IST),
                            )
                        )
                    self.assertEqual(len(overnight_all), 12)

                    # 22:59 IST -> all 111 persisted-open restaurants are open
                    open_2259 = []
                    for city_name in SUPPORTED_CITIES:
                        open_2259.extend(
                            await search_restaurants(
                                s,
                                profile=prof,
                                allergen_codes=set(),
                                city=city_name,
                                open_only=True,
                                now=datetime(2026, 12, 22, 22, 59, tzinfo=IST),
                            )
                        )
                    self.assertEqual(len(open_2259), 111)

                    # Literal LIKE wildcard escaping (%, _, \) returns empty instead of matching all
                    for wildcard in ("%", "_", "\\"):
                        res_wc = await search_restaurants(
                            s,
                            profile=prof,
                            allergen_codes=set(),
                            city="Bengaluru",
                            name_query=wildcard,
                            open_only=False,
                            now=datetime(2026, 12, 22, 12, 0, tzinfo=IST),
                        )
                        self.assertEqual(res_wc, [], f"Wildcard {wildcard!r} must match literally")

                    # Invalid city/cuisine return 422 with did_you_mean
                    with self.assertRaises(AppError) as c_city:
                        await search_restaurants(
                            s, profile=prof, allergen_codes=set(), city="Bengalooru"
                        )
                    self.assertEqual(c_city.exception.status_code, 422)
                    self.assertIn("Bengaluru", c_city.exception.details.get("did_you_mean", []))

                    with self.assertRaises(AppError) as c_cui:
                        await search_restaurants(
                            s, profile=prof, allergen_codes=set(), cuisine="Desert"
                        )
                    self.assertEqual(c_cui.exception.status_code, 422)
                    self.assertIn("Desserts", c_cui.exception.details.get("did_you_mean", []))

                    # Detail retrieval: open, closed, unknown, malformed (read-only)
                    sql_statements.clear()
                    r001 = await get_restaurant_by_id(
                        s,
                        restaurant_id="R001",
                        profile=prof,
                        now=datetime(2026, 12, 22, 12, 0, tzinfo=IST),
                    )
                    self.assertFalse(set(sql_statements) & _WRITE_SQL_KEYWORDS)
                    detail_001 = r001.to_detail_out()
                    self.assertEqual(detail_001.menu_url, "/api/restaurants/R001/menu")
                    self.assertTrue(detail_001.is_open)

                    r013 = await get_restaurant_by_id(
                        s,
                        restaurant_id="R013",
                        profile=prof,
                        now=datetime(2026, 12, 22, 12, 0, tzinfo=IST),
                    )
                    self.assertFalse(r013.persisted_is_open)
                    self.assertFalse(r013.is_open_now)
                    self.assertFalse(r013.to_detail_out().is_open)

                    for missing_id in ("R999", "invalid"):
                        with self.assertRaises(AppError) as c404:
                            await get_restaurant_by_id(s, restaurant_id=missing_id, profile=prof)
                        self.assertEqual(c404.exception.status_code, 404)
                        self.assertEqual(c404.exception.code, "RESTAURANT_NOT_FOUND")
            finally:
                event.remove(eng.sync_engine, "before_cursor_execute", _record)
                await eng.dispose()

        asyncio.run(_run())

    def test_03_veg_safe_populations_and_untrusted_description_hygiene(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        raw_restaurants = json.loads((RAW_DATASET_DIR / "restaurants.json").read_text(encoding="utf-8"))
        raw_r007_description = next(r["description"] for r in raw_restaurants if r["id"] == "R007")

        async def _run() -> None:
            validated_url = validate_test_database_url(self.test_url)
            eng = create_async_engine(validated_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    # A. Vegetarian without allergens -> exact 20 Bengaluru restaurants
                    veg_prof = self._make_profile(city="Bengaluru", diet=DietEnum.VEG)
                    veg_default = await search_restaurants(
                        s, profile=veg_prof, allergen_codes=set(), open_only=False, now=noon_ist
                    )
                    self.assertEqual(len(veg_default), 20)
                    self.assertEqual({r.id for r in veg_default}, _EXPECTED_BLR_ALL_IDS)

                    # B. Jain without allergens -> exact 12 Bengaluru restaurants
                    jain_prof = self._make_profile(city="Bengaluru", diet=DietEnum.JAIN)
                    jain_default = await search_restaurants(
                        s, profile=jain_prof, allergen_codes=set(), open_only=False, now=noon_ist
                    )
                    self.assertEqual(len(jain_default), 12)
                    self.assertEqual({r.id for r in jain_default}, _EXPECTED_BLR_JAIN_IDS)

                    jain_off = await search_restaurants(
                        s,
                        profile=jain_prof,
                        allergen_codes=set(),
                        open_only=False,
                        veg_safe=False,
                        now=noon_ist,
                    )
                    self.assertEqual(len(jain_off), 20)
                    self.assertEqual({r.id for r in jain_off}, _EXPECTED_BLR_ALL_IDS)

                    # C. Vegetarian excluding dairy, gluten, peanut, soy, tree_nut -> exact 7 IDs
                    veg_multi_alg = await search_restaurants(
                        s,
                        profile=veg_prof,
                        allergen_codes={"dairy", "gluten", "peanut", "soy", "tree_nut"},
                        open_only=False,
                        now=noon_ist,
                    )
                    self.assertEqual(len(veg_multi_alg), 7)
                    self.assertEqual(
                        {r.id for r in veg_multi_alg},
                        _EXPECTED_BLR_VEG_FIVE_ALLERGENS,
                    )

                    # Verbatim untrusted description in REST output, absent from concrete MCP summary
                    r007 = await get_restaurant_by_id(
                        s, restaurant_id="R007", profile=jain_prof, now=noon_ist
                    )
                    rest_model = r007.to_rest_out()
                    summary_model = r007.to_summary_out()
                    self.assertIs(type(summary_model), RestaurantSummaryOut)
                    self.assertTrue(rest_model.description == raw_r007_description)
                    summary_dump = summary_model.model_dump()
                    self.assertNotIn("description", summary_dump)
                    self.assertNotIn("seed_checksum", summary_dump)
                    self.assertNotIn("seed_checksum", rest_model.model_dump())
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_04_same_dish_correlation_counterexamples_and_diet_matrix(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        synth_rest_ids = ["R900", "R901", "R902", "R903", "R904"]
        synth_dish_ids = [
            "D9900",
            "D9901", "D9902",
            "D9903", "D9904",
            "D9905", "D9906", "D9907",
            "D9908",
        ]

        async def _run() -> None:
            validated_url = validate_test_database_url(self.test_url)
            eng = create_async_engine(validated_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s_setup:
                    async with s_setup.begin():
                        await _verify_connected_test_db(s_setup)
                        s_setup.add_all(
                            [
                                Restaurant(
                                    id="R900",
                                    name="Synth Egg Rule",
                                    city="Bengaluru",
                                    cuisine="Healthy",
                                    description="Synthetic fixture R900",
                                    lat=12.97,
                                    lng=77.59,
                                    rating=4.5,
                                    open_hours="10:00-23:00",
                                    is_open=True,
                                    price_band=2,
                                ),
                                Restaurant(
                                    id="R901",
                                    name="Synth Split VegPeanut",
                                    city="Bengaluru",
                                    cuisine="Healthy",
                                    description="Synthetic fixture R901",
                                    lat=12.97,
                                    lng=77.59,
                                    rating=4.5,
                                    open_hours="10:00-23:00",
                                    is_open=True,
                                    price_band=2,
                                ),
                                Restaurant(
                                    id="R902",
                                    name="Synth Split JainSoy",
                                    city="Bengaluru",
                                    cuisine="Healthy",
                                    description="Synthetic fixture R902",
                                    lat=12.97,
                                    lng=77.59,
                                    rating=4.5,
                                    open_hours="10:00-23:00",
                                    is_open=True,
                                    price_band=2,
                                ),
                                Restaurant(
                                    id="R903",
                                    name="Synth MultiAllergen",
                                    city="Bengaluru",
                                    cuisine="Healthy",
                                    description="Synthetic fixture R903",
                                    lat=12.97,
                                    lng=77.59,
                                    rating=4.5,
                                    open_hours="10:00-23:00",
                                    is_open=True,
                                    price_band=2,
                                ),
                                Restaurant(
                                    id="R904",
                                    name="Synth Nonveg Allergen",
                                    city="Bengaluru",
                                    cuisine="Healthy",
                                    description="Synthetic fixture R904",
                                    lat=12.97,
                                    lng=77.59,
                                    rating=4.5,
                                    open_hours="10:00-23:00",
                                    is_open=True,
                                    price_band=2,
                                ),
                                # Case D: Conservative egg (no dish_allergens row)
                                Dish(
                                    id="D9900", restaurant_id="R900", name="Plain Omelette",
                                    veg_type=VegTypeEnum.EGG, jain_friendly=False,
                                    spice_level=1, price=150, prep_minutes=15, rating=4.0,
                                ),
                                # Case A: Split veg+peanut vs nonveg+allergen-free
                                Dish(
                                    id="D9901", restaurant_id="R901", name="Peanut Veg Bowl",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                    spice_level=1, price=180, prep_minutes=15, rating=4.0,
                                ),
                                Dish(
                                    id="D9902", restaurant_id="R901", name="Clean Chicken Bowl",
                                    veg_type=VegTypeEnum.NONVEG, jain_friendly=False,
                                    spice_level=1, price=220, prep_minutes=15, rating=4.0,
                                ),
                                # Case B: Split veg/non-jain/clean vs veg/jain/soy
                                Dish(
                                    id="D9903", restaurant_id="R902", name="Regular Veg Clean",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                    spice_level=1, price=180, prep_minutes=15, rating=4.0,
                                ),
                                Dish(
                                    id="D9904", restaurant_id="R902", name="Jain Soy Dish",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=True,
                                    spice_level=1, price=190, prep_minutes=15, rating=4.0,
                                ),
                                # Case C: Veg+peanut and veg+soy (no single safe dish initially)
                                Dish(
                                    id="D9905", restaurant_id="R903", name="Veg Peanut",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                    spice_level=1, price=170, prep_minutes=15, rating=4.0,
                                ),
                                Dish(
                                    id="D9906", restaurant_id="R903", name="Veg Soy",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                    spice_level=1, price=170, prep_minutes=15, rating=4.0,
                                ),
                                # Case E: Nonveg restaurant with shellfish allergen
                                Dish(
                                    id="D9908", restaurant_id="R904", name="Shellfish Curry",
                                    veg_type=VegTypeEnum.NONVEG, jain_friendly=False,
                                    spice_level=2, price=260, prep_minutes=20, rating=4.2,
                                ),
                                DishAllergen(dish_id="D9901", allergen_code="peanut"),
                                DishAllergen(dish_id="D9904", allergen_code="soy"),
                                DishAllergen(dish_id="D9905", allergen_code="peanut"),
                                DishAllergen(dish_id="D9906", allergen_code="soy"),
                                DishAllergen(dish_id="D9908", allergen_code="shellfish"),
                            ]
                        )

                async with sf() as s_read:
                    # Case A: veg + peanut -> excluded when veg_safe=True, included when veg_safe=False
                    veg_prof = self._make_profile(city="Bengaluru", diet=DietEnum.VEG)
                    a_blocked = await search_restaurants(
                        s_read,
                        profile=veg_prof,
                        allergen_codes={"peanut"},
                        name_query="Synth Split VegPeanut",
                        veg_safe=True,
                        now=noon_ist,
                    )
                    self.assertEqual(a_blocked, [])
                    a_override = await search_restaurants(
                        s_read,
                        profile=veg_prof,
                        allergen_codes={"peanut"},
                        name_query="Synth Split VegPeanut",
                        veg_safe=False,
                        now=noon_ist,
                    )
                    self.assertEqual([r.id for r in a_override], ["R901"])

                    # Case B: jain + soy -> excluded when veg_safe=True, included when veg_safe=False
                    jain_prof = self._make_profile(city="Bengaluru", diet=DietEnum.JAIN)
                    b_blocked = await search_restaurants(
                        s_read,
                        profile=jain_prof,
                        allergen_codes={"soy"},
                        name_query="Synth Split JainSoy",
                        veg_safe=True,
                        now=noon_ist,
                    )
                    self.assertEqual(b_blocked, [])
                    b_override = await search_restaurants(
                        s_read,
                        profile=jain_prof,
                        allergen_codes={"soy"},
                        name_query="Synth Split JainSoy",
                        veg_safe=False,
                        now=noon_ist,
                    )
                    self.assertEqual([r.id for r in b_override], ["R902"])

                    # Case C (negative): veg + peanut & soy -> excluded when no single dish avoids both
                    c_blocked = await search_restaurants(
                        s_read,
                        profile=veg_prof,
                        allergen_codes={"peanut", "soy"},
                        name_query="Synth MultiAllergen",
                        veg_safe=True,
                        now=noon_ist,
                    )
                    self.assertEqual(c_blocked, [])

                    # Case D: egg-only restaurant must NOT qualify for veg_safe=True;
                    # default (omitted veg_safe=None) stays False for egg profiles.
                    egg_prof = self._make_profile(city="Bengaluru", diet=DietEnum.EGG)
                    d_veg_safe_blocked = await search_restaurants(
                        s_read,
                        profile=egg_prof,
                        allergen_codes=set(),
                        name_query="Synth Egg Rule",
                        veg_safe=True,
                        now=noon_ist,
                    )
                    self.assertEqual(d_veg_safe_blocked, [])
                    d_default_ok = await search_restaurants(
                        s_read,
                        profile=egg_prof,
                        allergen_codes=set(),
                        name_query="Synth Egg Rule",
                        veg_safe=None,
                        now=noon_ist,
                    )
                    self.assertEqual([r.id for r in d_default_ok], ["R900"])
                    d_blocked = await search_restaurants(
                        s_read,
                        profile=egg_prof,
                        allergen_codes={"egg"},
                        name_query="Synth Egg Rule",
                        veg_safe=True,
                        now=noon_ist,
                    )
                    self.assertEqual(d_blocked, [])
                    d_override = await search_restaurants(
                        s_read,
                        profile=egg_prof,
                        allergen_codes={"egg"},
                        name_query="Synth Egg Rule",
                        veg_safe=False,
                        now=noon_ist,
                    )
                    self.assertEqual([r.id for r in d_override], ["R900"])

                    # Case E: nonveg-only restaurant must NOT qualify for veg_safe=True;
                    # default (omitted veg_safe=None) stays False for nonveg profiles.
                    nonveg_prof = self._make_profile(city="Bengaluru", diet=DietEnum.NONVEG)
                    e_veg_safe_blocked = await search_restaurants(
                        s_read,
                        profile=nonveg_prof,
                        allergen_codes=set(),
                        name_query="Synth Nonveg Allergen",
                        veg_safe=True,
                        now=noon_ist,
                    )
                    self.assertEqual(e_veg_safe_blocked, [])
                    e_default_ok = await search_restaurants(
                        s_read,
                        profile=nonveg_prof,
                        allergen_codes=set(),
                        name_query="Synth Nonveg Allergen",
                        veg_safe=None,
                        now=noon_ist,
                    )
                    self.assertEqual([r.id for r in e_default_ok], ["R904"])
                    e_blocked = await search_restaurants(
                        s_read,
                        profile=nonveg_prof,
                        allergen_codes={"shellfish"},
                        name_query="Synth Nonveg Allergen",
                        veg_safe=True,
                        now=noon_ist,
                    )
                    self.assertEqual(e_blocked, [])
                    e_override = await search_restaurants(
                        s_read,
                        profile=nonveg_prof,
                        allergen_codes={"shellfish"},
                        name_query="Synth Nonveg Allergen",
                        veg_safe=False,
                        now=noon_ist,
                    )
                    self.assertEqual([r.id for r in e_override], ["R904"])

                # Case C (positive control): add third compatible veg, allergen-free dish
                async with sf() as s_update:
                    async with s_update.begin():
                        await _verify_connected_test_db(s_update)
                        s_update.add(
                            Dish(
                                id="D9907", restaurant_id="R903", name="Veg Clean Control",
                                veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                spice_level=1, price=160, prep_minutes=15, rating=4.0,
                            )
                        )

                async with sf() as s_verify:
                    c_ok = await search_restaurants(
                        s_verify,
                        profile=veg_prof,
                        allergen_codes={"peanut", "soy"},
                        name_query="Synth MultiAllergen",
                        veg_safe=True,
                        now=noon_ist,
                    )
                    self.assertEqual([r.id for r in c_ok], ["R903"])
            finally:
                try:
                    async with sf() as s_clean:
                        async with s_clean.begin():
                            await _verify_connected_test_db(s_clean)
                            await s_clean.execute(
                                delete(DishAllergen).where(DishAllergen.dish_id.in_(synth_dish_ids))
                            )
                            await s_clean.execute(delete(Dish).where(Dish.id.in_(synth_dish_ids)))
                            await s_clean.execute(
                                delete(Restaurant).where(Restaurant.id.in_(synth_rest_ids))
                            )
                finally:
                    await eng.dispose()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
