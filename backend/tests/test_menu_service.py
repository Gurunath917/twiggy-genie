import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import sys
import unittest
from uuid import uuid4

import asyncpg
from pydantic import ValidationError
from sqlalchemy import delete, event, exists, select, text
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
    AllergenEnum,
    DietEnum,
    Dish,
    DishAllergen,
    Restaurant,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from app.schemas.menu import DishOut, MenuQuery, MenuRestaurantOut  # noqa: E402
from app.services.availability import IST  # noqa: E402
from app.services.compatibility import (  # noqa: E402
    is_dish_compatible,
    resolve_compatibility_policy,
)
from app.services.menu_service import get_restaurant_menu  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

_WRITE_SQL_KEYWORDS = frozenset(
    {"INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE", "ALTER", "DROP", "CREATE"}
)


def _first_sql_keyword(statement: str) -> str:
    stripped = statement.lstrip()
    return stripped.split(None, 1)[0].upper() if stripped else ""


async def _verify_connected_test_db(conn_or_session) -> None:
    """Explicit guard (immune to python -O) verifying connection targets the disposable DB."""
    db_name = (await conn_or_session.execute(text("SELECT current_database()"))).scalar_one()
    if db_name != APPROVED_TEST_DB:
        raise RuntimeError(f"Unsafe target database: {db_name!r}; expected {APPROVED_TEST_DB!r}.")


class TestCompatibilityAndMenuSchemasUnits(unittest.TestCase):
    """Pure unit tests (no DB access) for compatibility policies and MenuQuery validation."""

    def test_01_compatibility_diet_matrix_tighten_only_and_egg_rule(self) -> None:
        # Veg baseline cannot be relaxed by veg_only=False
        p_veg = resolve_compatibility_policy(
            diet=DietEnum.VEG, profile_allergens=set(), veg_only=False
        )
        self.assertEqual(p_veg.allowed_veg_types, frozenset({VegTypeEnum.VEG}))
        self.assertFalse(p_veg.require_jain_friendly)
        self.assertTrue(is_dish_compatible(VegTypeEnum.VEG, False, [], p_veg))
        self.assertFalse(is_dish_compatible(VegTypeEnum.EGG, False, [], p_veg))
        self.assertFalse(is_dish_compatible(VegTypeEnum.NONVEG, False, [], p_veg))

        # Veg + explicit jain_friendly=True tightens to veg AND jain_friendly
        p_veg_jain = resolve_compatibility_policy(
            diet=DietEnum.VEG, profile_allergens=set(), jain_friendly=True
        )
        self.assertTrue(p_veg_jain.require_jain_friendly)
        self.assertFalse(is_dish_compatible(VegTypeEnum.VEG, False, [], p_veg_jain))
        self.assertTrue(is_dish_compatible(VegTypeEnum.VEG, True, [], p_veg_jain))

        # Jain baseline cannot be relaxed by jain_friendly=False
        p_jain = resolve_compatibility_policy(
            diet=DietEnum.JAIN, profile_allergens=set(), jain_friendly=False, veg_only=False
        )
        self.assertEqual(p_jain.allowed_veg_types, frozenset({VegTypeEnum.VEG}))
        self.assertTrue(p_jain.require_jain_friendly)
        self.assertFalse(is_dish_compatible(VegTypeEnum.VEG, False, [], p_jain))
        self.assertTrue(is_dish_compatible(VegTypeEnum.VEG, True, [], p_jain))

        # Egg allows veg & egg (excludes nonveg); veg_only=True narrows to veg
        p_egg = resolve_compatibility_policy(diet=DietEnum.EGG, profile_allergens=set())
        self.assertTrue(is_dish_compatible(VegTypeEnum.VEG, False, [], p_egg))
        self.assertTrue(is_dish_compatible(VegTypeEnum.EGG, False, [], p_egg))
        self.assertFalse(is_dish_compatible(VegTypeEnum.NONVEG, False, [], p_egg))

        p_egg_veg = resolve_compatibility_policy(
            diet=DietEnum.EGG, profile_allergens=set(), veg_only=True
        )
        self.assertTrue(is_dish_compatible(VegTypeEnum.VEG, False, [], p_egg_veg))
        self.assertFalse(is_dish_compatible(VegTypeEnum.EGG, False, [], p_egg_veg))

        # Nonveg allows all; jain_friendly=True narrows to veg AND jain_friendly
        p_nonveg = resolve_compatibility_policy(diet=DietEnum.NONVEG, profile_allergens=set())
        self.assertTrue(is_dish_compatible(VegTypeEnum.NONVEG, False, [], p_nonveg))

        p_nonveg_jain = resolve_compatibility_policy(
            diet=DietEnum.NONVEG, profile_allergens=set(), jain_friendly=True
        )
        self.assertEqual(p_nonveg_jain.allowed_veg_types, frozenset({VegTypeEnum.VEG}))
        self.assertTrue(p_nonveg_jain.require_jain_friendly)

        # Union of profile + extra allergens, plus conservative egg-allergen rule without row
        p_union = resolve_compatibility_policy(
            diet=DietEnum.NONVEG,
            profile_allergens={"peanut"},
            extra_allergens={"soy", "egg"},
        )
        self.assertEqual(p_union.forbidden_allergens, frozenset({"peanut", "soy", "egg"}))
        self.assertTrue(p_union.exclude_egg_veg_type)
        self.assertFalse(is_dish_compatible(VegTypeEnum.EGG, False, [], p_union))
        self.assertFalse(is_dish_compatible(VegTypeEnum.VEG, False, ["egg"], p_union))
        self.assertFalse(is_dish_compatible(VegTypeEnum.VEG, False, ["peanut"], p_union))
        self.assertFalse(is_dish_compatible(VegTypeEnum.VEG, False, ["soy"], p_union))
        self.assertTrue(is_dish_compatible(VegTypeEnum.NONVEG, False, [], p_union))

        # F-02: Explicit egg allergen on a veg dish vs clean veg vs untagged egg dish
        p_veg_no_alg = resolve_compatibility_policy(diet=DietEnum.VEG, profile_allergens=set())
        p_veg_egg_alg = resolve_compatibility_policy(diet=DietEnum.VEG, profile_allergens={"egg"})
        self.assertTrue(is_dish_compatible(VegTypeEnum.VEG, False, [], p_veg_no_alg))
        self.assertTrue(is_dish_compatible(VegTypeEnum.VEG, False, ["egg"], p_veg_no_alg))
        self.assertFalse(is_dish_compatible(VegTypeEnum.EGG, False, [], p_veg_no_alg))
        self.assertTrue(is_dish_compatible(VegTypeEnum.VEG, False, [], p_veg_egg_alg))
        self.assertFalse(is_dish_compatible(VegTypeEnum.VEG, False, ["egg"], p_veg_egg_alg))
        self.assertFalse(is_dish_compatible(VegTypeEnum.EGG, False, [], p_veg_egg_alg))

    def test_02_menu_query_validation_and_schema_allowlists(self) -> None:
        # Valid boundary values including zero spice and deduplicated allergens
        q = MenuQuery(
            veg_only=True,
            jain_friendly=False,
            max_price="300",  # type: ignore[arg-type]
            spice_min="0",  # type: ignore[arg-type]
            spice_max=0,
            exclude_allergens=[" Peanut ", "peanut", "DAIRY"],  # type: ignore[list-item]
        )
        self.assertEqual(q.max_price, 300)
        self.assertEqual(q.spice_min, 0)
        self.assertEqual(q.spice_max, 0)
        self.assertEqual(q.exclude_allergens, [AllergenEnum.PEANUT, AllergenEnum.DAIRY])

        # Invalid cases
        for bad_kwargs in (
            {"max_price": 0},
            {"max_price": -1},
            {"max_price": "2.0"},
            {"max_price": "2.5"},
            {"max_price": True},
            {"max_price": False},
            {"max_price": "abc"},
            {"max_price": ""},
            {"max_price": "1\x00"},
            {"spice_min": -1},
            {"spice_min": 6},
            {"spice_max": -1},
            {"spice_max": 6},
            {"spice_min": "1.0"},
            {"spice_max": True},
            {"spice_min": 4, "spice_max": 2},
            {"veg_only": "true"},
            {"jain_friendly": 1},
            {"exclude_allergens": "peanut"},
            {"exclude_allergens": ["unknown"]},
            {"exclude_allergens": ["peanut", ""]},
            {"exclude_allergens": ["pea\x00nut"]},
            {"extra_field": 1},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad_kwargs}"):
                MenuQuery(**bad_kwargs)

        # Explicit response allowlists
        self.assertEqual(
            set(MenuRestaurantOut.model_fields.keys()), {"id", "name", "is_open"}
        )
        self.assertEqual(
            set(DishOut.model_fields.keys()),
            {
                "id",
                "name",
                "veg_type",
                "jain_friendly",
                "spice_level",
                "allergens",
                "price",
                "prep_minutes",
                "rating",
            },
        )


class TestMenuService(unittest.TestCase):
    """M2.5 service-level integration tests against the disposable test DB."""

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
        diet: DietEnum = DietEnum.NONVEG,
        city: str = "Bengaluru",
        budget_max: int | None = 400,
    ) -> UserProfile:
        return UserProfile(
            user_id=uuid4(),
            diet=diet,
            city=city,
            budget_max=budget_max,
            address_line=None,
            lat=None,
            lng=None,
        )

    def test_01_r001_raw_json_populations_duplicates_spice_and_sql_counts(self) -> None:
        raw_dishes = json.loads((RAW_DATASET_DIR / "dishes.json").read_text(encoding="utf-8"))
        r001_raw = sorted([d for d in raw_dishes if d["restaurant_id"] == "R001"], key=lambda x: x["id"])
        expected_all_ids = [d["id"] for d in r001_raw]
        expected_veg_ids = [d["id"] for d in r001_raw if d["veg_type"] == "veg"]
        expected_jain_ids = [
            d["id"] for d in r001_raw if d["veg_type"] == "veg" and d["jain_friendly"]
        ]
        expected_veg_no_peanut = [
            d["id"]
            for d in r001_raw
            if d["veg_type"] == "veg" and "peanut" not in d["allergens"]
        ]
        expected_price_le_286 = [d["id"] for d in r001_raw if d["price"] <= 286]
        expected_price_le_285 = [d["id"] for d in r001_raw if d["price"] <= 285]
        expected_spice_0 = [d["id"] for d in r001_raw if d["spice_level"] == 0]
        raw_d0001 = next(d for d in r001_raw if d["id"] == "D0001")

        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)

        async def _run() -> None:
            eng = create_async_engine(validate_test_database_url(self.test_url))
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            sql_keywords: list[str] = []

            def _record(_conn, _cursor, statement, *_a, **_kw) -> None:
                sql_keywords.append(_first_sql_keyword(str(statement)))

            event.listen(eng.sync_engine, "before_cursor_execute", _record)
            try:
                async with sf() as s:
                    # 1. Unrestricted nonveg baseline on R001: 25 dishes, 3 read-only SQL queries
                    sql_keywords.clear()
                    menu_all = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(diet=DietEnum.NONVEG),
                        allergen_codes=set(),
                        now=noon_ist,
                    )
                    self.assertEqual(len(sql_keywords), 3)
                    self.assertFalse(set(sql_keywords) & _WRITE_SQL_KEYWORDS)
                    self.assertEqual(menu_all.restaurant.id, "R001")
                    self.assertTrue(menu_all.restaurant.is_open)
                    actual_ids = [d.id for d in menu_all.dishes]
                    self.assertEqual(len(actual_ids), 25)
                    self.assertEqual(actual_ids, expected_all_ids)
                    self.assertEqual(len(set(actual_ids)), 25)

                    # Exact D0001 readback
                    d0001 = menu_all.dishes[0]
                    self.assertEqual(d0001.id, raw_d0001["id"])
                    self.assertEqual(d0001.name, raw_d0001["name"])
                    self.assertEqual(d0001.veg_type.value, raw_d0001["veg_type"])
                    self.assertEqual(d0001.jain_friendly, raw_d0001["jain_friendly"])
                    self.assertEqual(d0001.spice_level, raw_d0001["spice_level"])
                    self.assertEqual(d0001.allergens, sorted(raw_d0001["allergens"]))
                    self.assertEqual(d0001.price, raw_d0001["price"])
                    self.assertEqual(d0001.prep_minutes, raw_d0001["prep_minutes"])
                    self.assertEqual(d0001.rating, raw_d0001["rating"])

                    # Duplicate-name dishes preserved with distinct IDs and attributes
                    by_id = {d.id: d for d in menu_all.dishes}
                    self.assertEqual(by_id["D0014"].name, by_id["D0016"].name)
                    self.assertNotEqual(by_id["D0014"].price, by_id["D0016"].price)
                    self.assertEqual(by_id["D0013"].name, by_id["D0022"].name)
                    self.assertNotEqual(by_id["D0013"].spice_level, by_id["D0022"].spice_level)
                    self.assertEqual(by_id["D0015"].name, by_id["D0024"].name)
                    self.assertNotEqual(by_id["D0015"].price, by_id["D0024"].price)

                    # 2. Vegetarian (22), Jain (15), Veg + peanut allergy (18)
                    veg_menu = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(diet=DietEnum.VEG),
                        allergen_codes=set(),
                        now=noon_ist,
                    )
                    self.assertEqual([d.id for d in veg_menu.dishes], expected_veg_ids)

                    jain_menu = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(diet=DietEnum.JAIN),
                        allergen_codes=set(),
                        now=noon_ist,
                    )
                    self.assertEqual([d.id for d in jain_menu.dishes], expected_jain_ids)

                    veg_peanut = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(diet=DietEnum.VEG),
                        allergen_codes={"peanut"},
                        now=noon_ist,
                    )
                    self.assertEqual(len(veg_peanut.dishes), 18)
                    self.assertEqual([d.id for d in veg_peanut.dishes], expected_veg_no_peanut)

                    # 3. Inclusive price boundary & zero-spice filter
                    p286 = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(diet=DietEnum.NONVEG, budget_max=100),
                        allergen_codes=set(),
                        params=MenuQuery(max_price=286),
                        now=noon_ist,
                    )
                    self.assertEqual([d.id for d in p286.dishes], expected_price_le_286)

                    p285 = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(diet=DietEnum.NONVEG),
                        allergen_codes=set(),
                        params=MenuQuery(max_price=285),
                        now=noon_ist,
                    )
                    self.assertEqual([d.id for d in p285.dishes], expected_price_le_285)

                    sp0 = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(diet=DietEnum.NONVEG),
                        allergen_codes=set(),
                        params=MenuQuery(spice_min=0, spice_max=0),
                        now=noon_ist,
                    )
                    self.assertEqual([d.id for d in sp0.dishes], expected_spice_0)
                    self.assertEqual([d.id for d in sp0.dishes], ["D0013"])

                    # 4. Bounded query counts: empty (2), unknown (1), malformed (0)
                    sql_keywords.clear()
                    empty_menu = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(diet=DietEnum.NONVEG),
                        allergen_codes=set(),
                        params=MenuQuery(max_price=50),
                        now=noon_ist,
                    )
                    self.assertEqual(empty_menu.dishes, [])
                    self.assertEqual(len(sql_keywords), 2)
                    self.assertFalse(set(sql_keywords) & _WRITE_SQL_KEYWORDS)

                    sql_keywords.clear()
                    with self.assertRaises(AppError) as ctx_404:
                        await get_restaurant_menu(
                            s,
                            restaurant_id="R999",
                            profile=self._make_profile(),
                            allergen_codes=set(),
                            now=noon_ist,
                        )
                    self.assertEqual(ctx_404.exception.status_code, 404)
                    self.assertEqual(ctx_404.exception.code, "RESTAURANT_NOT_FOUND")
                    self.assertEqual(len(sql_keywords), 1)

                    sql_keywords.clear()
                    with self.assertRaises(AppError) as ctx_bad:
                        await get_restaurant_menu(
                            s,
                            restaurant_id="invalid",
                            profile=self._make_profile(),
                            allergen_codes=set(),
                            now=noon_ist,
                        )
                    self.assertEqual(ctx_bad.exception.status_code, 404)
                    self.assertEqual(ctx_bad.exception.code, "RESTAURANT_NOT_FOUND")
                    self.assertEqual(len(sql_keywords), 0)
            finally:
                event.remove(eng.sync_engine, "before_cursor_execute", _record)
                await eng.dispose()

        asyncio.run(_run())

    def test_02_availability_windows_and_sql_python_parity(self) -> None:
        synth_rest = "R920"
        synth_dishes = ["D9920", "D9921", "D9922", "D9923", "D9924"]

        async def _run() -> None:
            eng = create_async_engine(validate_test_database_url(self.test_url))
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    # Persisted closed R013 remains browsable with is_open=False
                    r013 = await get_restaurant_menu(
                        s,
                        restaurant_id="R013",
                        profile=self._make_profile(),
                        allergen_codes=set(),
                        now=datetime(2026, 12, 22, 12, 0, tzinfo=IST),
                    )
                    self.assertFalse(r013.restaurant.is_open)
                    self.assertEqual(len(r013.dishes), 25)

                    # R001 out of hours at 05:00 IST -> is_open=False, persisted flag still True
                    r001_5am = await get_restaurant_menu(
                        s,
                        restaurant_id="R001",
                        profile=self._make_profile(),
                        allergen_codes=set(),
                        now=datetime(2026, 12, 22, 5, 0, tzinfo=IST),
                    )
                    self.assertFalse(r001_5am.restaurant.is_open)
                    self.assertEqual(len(r001_5am.dishes), 25)
                    persisted = (
                        await s.execute(select(Restaurant.is_open).where(Restaurant.id == "R001"))
                    ).scalar_one()
                    self.assertTrue(persisted)

                    # Overnight R010 (18:00-02:00 IST): open before & after midnight, closed at 02:00
                    for dt_open in (
                        datetime(2026, 12, 22, 23, 0, tzinfo=IST),
                        datetime(2026, 12, 23, 1, 0, tzinfo=IST),
                    ):
                        m = await get_restaurant_menu(
                            s,
                            restaurant_id="R010",
                            profile=self._make_profile(),
                            allergen_codes=set(),
                            now=dt_open,
                        )
                        self.assertTrue(m.restaurant.is_open)
                        self.assertEqual(len(m.dishes), 25)
                    m_close = await get_restaurant_menu(
                        s,
                        restaurant_id="R010",
                        profile=self._make_profile(),
                        allergen_codes=set(),
                        now=datetime(2026, 12, 23, 2, 0, tzinfo=IST),
                    )
                    self.assertFalse(m_close.restaurant.is_open)
                    self.assertEqual(len(m_close.dishes), 25)

                # Synthetic restaurant testing SQL <-> Python compatibility parity
                # including an egg dish with NO explicit dish_allergens row.
                async with sf() as s_setup:
                    async with s_setup.begin():
                        await _verify_connected_test_db(s_setup)
                        s_setup.add_all(
                            [
                                Restaurant(
                                    id=synth_rest,
                                    name="Menu Parity Fixture",
                                    city="Bengaluru",
                                    cuisine="Healthy",
                                    description="Synthetic R920",
                                    lat=12.97,
                                    lng=77.59,
                                    rating=4.3,
                                    open_hours="10:00-23:00",
                                    is_open=True,
                                    price_band=2,
                                ),
                                Dish(
                                    id="D9920", restaurant_id=synth_rest, name="Plain Egg NoTag",
                                    veg_type=VegTypeEnum.EGG, jain_friendly=False,
                                    spice_level=1, price=150, prep_minutes=12, rating=4.0,
                                ),
                                Dish(
                                    id="D9921", restaurant_id=synth_rest, name="Veg Jain Clean",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=True,
                                    spice_level=0, price=160, prep_minutes=10, rating=4.2,
                                ),
                                Dish(
                                    id="D9922", restaurant_id=synth_rest, name="Veg Peanut Soy",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                    spice_level=3, price=170, prep_minutes=15, rating=4.1,
                                ),
                                Dish(
                                    id="D9923", restaurant_id=synth_rest, name="Nonveg Clean",
                                    veg_type=VegTypeEnum.NONVEG, jain_friendly=False,
                                    spice_level=4, price=240, prep_minutes=20, rating=4.5,
                                ),
                                Dish(
                                    id="D9924", restaurant_id=synth_rest, name="Veg With Explicit Egg",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                    spice_level=1, price=165, prep_minutes=12, rating=4.0,
                                ),
                                DishAllergen(dish_id="D9922", allergen_code="peanut"),
                                DishAllergen(dish_id="D9922", allergen_code="soy"),
                                DishAllergen(dish_id="D9924", allergen_code="egg"),
                            ]
                        )

                catalog_snapshot = [
                    ("D9920", VegTypeEnum.EGG, False, frozenset()),
                    ("D9921", VegTypeEnum.VEG, True, frozenset()),
                    ("D9922", VegTypeEnum.VEG, False, frozenset({"peanut", "soy"})),
                    ("D9923", VegTypeEnum.NONVEG, False, frozenset()),
                    ("D9924", VegTypeEnum.VEG, False, frozenset({"egg"})),
                ]
                noon_ist = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
                try:
                    async with sf() as s_chk:
                        # Independent explicit assertions for F-02 (not derived from helper)
                        for label, diet, prof_alg, expected_ids in (
                            (
                                "nonveg with egg allergy",
                                DietEnum.NONVEG,
                                {"egg"},
                                ["D9921", "D9922", "D9923"],
                            ),
                            (
                                "veg with egg allergy",
                                DietEnum.VEG,
                                {"egg"},
                                ["D9921", "D9922"],
                            ),
                            (
                                "veg without egg allergy",
                                DietEnum.VEG,
                                set(),
                                ["D9921", "D9922", "D9924"],
                            ),
                            (
                                "nonveg without egg allergy",
                                DietEnum.NONVEG,
                                set(),
                                ["D9920", "D9921", "D9922", "D9923", "D9924"],
                            ),
                        ):
                            indep_menu = await get_restaurant_menu(
                                s_chk,
                                restaurant_id=synth_rest,
                                profile=self._make_profile(diet=diet),
                                allergen_codes=prof_alg,
                                now=noon_ist,
                            )
                            self.assertEqual(
                                [d.id for d in indep_menu.dishes], expected_ids, label
                            )
                            indep_policy = resolve_compatibility_policy(
                                diet=diet, profile_allergens=prof_alg
                            )
                            self.assertEqual(
                                [
                                    did
                                    for did, vt, jf, algs in catalog_snapshot
                                    if is_dish_compatible(vt, jf, algs, indep_policy)
                                ],
                                expected_ids,
                                f"Python {label}",
                            )

                        for diet in DietEnum:
                            for prof_alg in (set(), {"egg"}, {"peanut"}, {"soy", "egg"}):
                                for veg_only in (None, False, True):
                                    for jain_flag in (None, False, True):
                                        policy = resolve_compatibility_policy(
                                            diet=diet,
                                            profile_allergens=prof_alg,
                                            veg_only=veg_only,
                                            jain_friendly=jain_flag,
                                        )
                                        expected = [
                                            did
                                            for did, vt, jf, algs in catalog_snapshot
                                            if is_dish_compatible(vt, jf, algs, policy)
                                        ]
                                        actual_menu = await get_restaurant_menu(
                                            s_chk,
                                            restaurant_id=synth_rest,
                                            profile=self._make_profile(diet=diet),
                                            allergen_codes=prof_alg,
                                            params=MenuQuery(
                                                veg_only=veg_only, jain_friendly=jain_flag
                                            ),
                                            now=noon_ist,
                                        )
                                        self.assertEqual(
                                            [d.id for d in actual_menu.dishes],
                                            expected,
                                            f"Parity mismatch diet={diet} alg={prof_alg} veg_only={veg_only} jain={jain_flag}",
                                        )
                finally:
                    async with sf() as s_clean:
                        async with s_clean.begin():
                            await _verify_connected_test_db(s_clean)
                            await s_clean.execute(
                                delete(DishAllergen).where(DishAllergen.dish_id.in_(synth_dishes))
                            )
                            await s_clean.execute(delete(Dish).where(Dish.id.in_(synth_dishes)))
                            await s_clean.execute(
                                delete(Restaurant).where(Restaurant.id == synth_rest)
                            )
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_03_error_classification_and_cancellation_propagation(self) -> None:
        translated = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("translated")
        translated.__cause__ = asyncpg.ConnectionDoesNotExistError("conn lost")
        shared_conn = DBAPIError("SELECT", {}, translated)
        shared_conn.__cause__ = translated

        class _FailSess:
            def __init__(self, exc: BaseException) -> None:
                self._exc = exc

            async def execute(self, *_a, **_kw):
                raise self._exc

        profile = self._make_profile()
        noon_ist = datetime(2026, 12, 22, 12, 0, tzinfo=IST)

        async def _run() -> None:
            for exc in (
                socket.gaierror(-2, "dns fail"),
                OperationalError("SELECT", {}, socket.gaierror(-2, "dns fail")),
                shared_conn,
            ):
                with self.assertRaises(AppError) as ctx:
                    await get_restaurant_menu(
                        _FailSess(exc),  # type: ignore[arg-type]
                        restaurant_id="R001",
                        profile=profile,
                        allergen_codes=set(),
                        now=noon_ist,
                    )
                self.assertEqual(ctx.exception.status_code, 503)
                self.assertEqual(ctx.exception.code, "DATABASE_UNAVAILABLE")

            for exc in (
                ProgrammingError("SELECT", {}, RuntimeError("bug")),
                IntegrityError("INSERT", {}, ConnectionRefusedError("weird")),
                asyncio.CancelledError(),
            ):
                with self.assertRaises(type(exc)):
                    await get_restaurant_menu(
                        _FailSess(exc),  # type: ignore[arg-type]
                        restaurant_id="R001",
                        profile=profile,
                        allergen_codes=set(),
                        now=noon_ist,
                    )

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
