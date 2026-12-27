import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import asyncpg
from fastapi.testclient import TestClient
import jwt
from sqlalchemy import delete, exists, select, text
from sqlalchemy.dialects.postgresql import asyncpg as sa_asyncpg
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
RAW_DATASET_DIR = PROJECT_ROOT / "data" / "raw" / "twiggy_genie_v1"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.rate_limit import auth_rate_limiter  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    Allergen,
    Dish,
    DishAllergen,
    Restaurant,
    User,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from app.services.availability import IST  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

SYNTHETIC_JWT_SECRET = "synthetic-restaurants-jwt-secret-key-at-least-32b!"
SYNTHETIC_JWT_ISSUER = "twiggy-genie"
SYNTHETIC_JWT_AUDIENCE = "twiggy-genie-api"
SYNTHETIC_JWT_ALGORITHM = "HS256"
SYNTHETIC_JWT_TTL_SECONDS = "3600"
SYNTHETIC_REGISTER_RATE_LIMIT = "100"
SYNTHETIC_LOGIN_RATE_LIMIT = "100"

_ISOLATED_ENV_KEYS = (
    "DATABASE_URL",
    "JWT_SECRET",
    "JWT_ISSUER",
    "JWT_AUDIENCE",
    "JWT_ALGORITHM",
    "JWT_TTL_SECONDS",
    "AUTH_RATE_LIMIT_REGISTER_PER_MIN",
    "AUTH_RATE_LIMIT_LOGIN_PER_MIN",
)

_EXPECTED_LIST_ITEM_KEYS = {
    "id",
    "name",
    "city",
    "cuisine",
    "rating",
    "price_band",
    "is_open",
    "open_hours",
    "eta_minutes",
    "eta_source",
    "eta_is_estimated",
    "description",
}
_EXPECTED_DETAIL_KEYS = _EXPECTED_LIST_ITEM_KEYS | {"menu_url"}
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


def _fixed_datetime_class(fixed_dt: datetime):
    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed_dt.replace(tzinfo=None)
            return fixed_dt.astimezone(tz)

    return _FixedDatetime


async def _verify_connected_test_db(conn_or_session) -> None:
    """Explicit guard (immune to python -O) verifying connection targets the disposable DB."""
    db_name = (await conn_or_session.execute(text("SELECT current_database()"))).scalar_one()
    if db_name != APPROVED_TEST_DB:
        raise RuntimeError(f"Unsafe target database: {db_name!r}; expected {APPROVED_TEST_DB!r}.")


class TestRestaurantRestEndpoints(unittest.TestCase):
    """M2.4 Part B HTTP integration tests for GET /api/restaurants and GET /api/restaurants/{id}.

    Note: cls._seeded records only that setUpClass committed a seed run, not row ownership.
    Teardown removes catalog rows in the disposable DB without preserving pre-existing catalog rows.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_env = {key: os.environ.get(key) for key in _ISOLATED_ENV_KEYS}
        cls._seeded = False
        try:
            cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
            os.environ["DATABASE_URL"] = cls.test_url
            os.environ["JWT_SECRET"] = SYNTHETIC_JWT_SECRET
            os.environ["JWT_ISSUER"] = SYNTHETIC_JWT_ISSUER
            os.environ["JWT_AUDIENCE"] = SYNTHETIC_JWT_AUDIENCE
            os.environ["JWT_ALGORITHM"] = SYNTHETIC_JWT_ALGORITHM
            os.environ["JWT_TTL_SECONDS"] = SYNTHETIC_JWT_TTL_SECONDS
            os.environ["AUTH_RATE_LIMIT_REGISTER_PER_MIN"] = SYNTHETIC_REGISTER_RATE_LIMIT
            os.environ["AUTH_RATE_LIMIT_LOGIN_PER_MIN"] = SYNTHETIC_LOGIN_RATE_LIMIT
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
            prev_env = getattr(cls, "_prev_env", {})
            for key in _ISOLATED_ENV_KEYS:
                prev_val = prev_env.get(key)
                if prev_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev_val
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

    def setUp(self) -> None:
        auth_rate_limiter.clear()
        asyncio.run(self._clean_users())
        asyncio.run(db_session.reset_db_state_async())
        self.app = create_app()

    def tearDown(self) -> None:
        try:
            auth_rate_limiter.clear()
            if hasattr(self, "app"):
                self.app.dependency_overrides.clear()
            asyncio.run(self._clean_users())
        finally:
            asyncio.run(db_session.reset_db_state_async())

    async def _clean_users(self) -> None:
        validated_url = validate_test_database_url(self.test_url)
        eng = create_async_engine(validated_url)
        try:
            async with eng.begin() as conn:
                await _verify_connected_test_db(conn)
                await conn.execute(delete(UserAllergen))
                await conn.execute(delete(UserProfile))
                await conn.execute(delete(User))
        finally:
            await eng.dispose()

    def _register_and_login(
        self,
        client: TestClient,
        *,
        username: str,
        password: str = "StrongPass!123",
        diet: str = "nonveg",
        allergens: list[str] | None = None,
        city: str = "Bengaluru",
        budget: int | None = 400,
        lat: float | None = None,
        lng: float | None = None,
    ) -> tuple[str, dict[str, str]]:
        payload: dict[str, object] = {
            "username": username,
            "password": password,
            "diet": diet,
            "allergens": allergens or [],
            "city": city,
            "budget": budget,
            "lat": lat,
            "lng": lng,
        }
        reg = client.post("/api/auth/register", json=payload)
        self.assertEqual(reg.status_code, 201, reg.text)
        login = client.post(
            "/api/auth/login",
            json={"username": username, "password": password},
        )
        self.assertEqual(login.status_code, 200, login.text)
        token = login.json()["token"]
        return token, {"Authorization": f"Bearer {token}"}

    def _assert_error(self, resp, status_code: int, code: str) -> None:
        self.assertEqual(resp.status_code, status_code, resp.text)
        body = resp.json()
        self.assertIn("error", body)
        self.assertEqual(body["error"]["code"], code)
        self.assertIsInstance(body["error"]["message"], str)
        self.assertIsInstance(body["error"]["details"], dict)

    def _mint_token(self, *, sub: str, exp_offset_seconds: int) -> str:
        now_ts = int(datetime.now(timezone.utc).timestamp())
        return jwt.encode(
            {
                "sub": sub,
                "iss": SYNTHETIC_JWT_ISSUER,
                "aud": SYNTHETIC_JWT_AUDIENCE,
                "iat": now_ts - 10 if exp_offset_seconds < 0 else now_ts,
                "exp": now_ts + exp_offset_seconds,
            },
            SYNTHETIC_JWT_SECRET,
            algorithm=SYNTHETIC_JWT_ALGORITHM,
        )

    def test_01_authentication_enforcement_and_headers(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        expired_tok = self._mint_token(sub=str(uuid4()), exp_offset_seconds=-60)
        missing_user_tok = self._mint_token(sub=str(uuid4()), exp_offset_seconds=600)

        with patch("app.services.availability.datetime", _fixed_datetime_class(noon_ist)):
            with TestClient(self.app) as client:
                _, valid_hdr = self._register_and_login(client, username="auth_rest_user")

                for path in ("/api/restaurants", "/api/restaurants/R001"):
                    for hdr in (
                        {},
                        {"Authorization": "Basic abc"},
                        {"Authorization": "Bearer not-a-jwt"},
                        {"Authorization": f"Bearer {expired_tok}"},
                        {"Authorization": f"Bearer {missing_user_tok}"},
                    ):
                        resp = client.get(path, headers=hdr)
                        self._assert_error(resp, 401, "UNAUTHENTICATED")
                        self.assertEqual(resp.headers.get("www-authenticate"), "Bearer")

                ok_list = client.get("/api/restaurants", headers=valid_hdr)
                self.assertEqual(ok_list.status_code, 200)
                self.assertGreater(len(ok_list.json()["restaurants"]), 0)

                ok_detail = client.get("/api/restaurants/R001", headers=valid_hdr)
                self.assertEqual(ok_detail.status_code, 200)
                self.assertEqual(ok_detail.json()["id"], "R001")

    def test_02_discovery_filters_city_override_wildcards_and_ordering(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        with patch("app.services.availability.datetime", _fixed_datetime_class(noon_ist)):
            with TestClient(self.app) as client:
                _, blr_hdr = self._register_and_login(client, username="user_blr", city="Bengaluru")
                _, chn_hdr = self._register_and_login(client, username="user_chn", city="Chennai")

                # Profile city defaults differ by authenticated user
                blr_resp = client.get("/api/restaurants?open_only=false", headers=blr_hdr)
                self.assertEqual(blr_resp.status_code, 200)
                blr_rows = blr_resp.json()["restaurants"]
                self.assertEqual(len(blr_rows), 20)
                self.assertTrue(all(r["city"] == "Bengaluru" for r in blr_rows))
                self.assertEqual(
                    [(r["rating"], r["id"]) for r in blr_rows],
                    sorted([(r["rating"], r["id"]) for r in blr_rows], key=lambda x: (-x[0], x[1])),
                )

                chn_resp = client.get("/api/restaurants?open_only=false", headers=chn_hdr)
                self.assertEqual(chn_resp.status_code, 200)
                chn_rows = chn_resp.json()["restaurants"]
                self.assertEqual(len(chn_rows), 20)
                self.assertTrue(all(r["city"] == "Chennai" for r in chn_rows))

                # Explicit city override, case-insensitive + whitespace normalization, cuisine & combined filters
                override = client.get(
                    "/api/restaurants",
                    params={
                        "city": "  pUnE  ",
                        "cuisine": "  desserts ",
                        "open_only": "true",
                        "max_price_band": "3",
                    },
                    headers=blr_hdr,
                )
                self.assertEqual(override.status_code, 200)
                pune_rows = override.json()["restaurants"]
                self.assertEqual({r["id"] for r in pune_rows}, set(_EXPECTED_PUNE_DESSERT_ETAS.keys()))
                self.assertTrue(all(r["city"] == "Pune" and r["cuisine"] == "Desserts" for r in pune_rows))

                # Partial name search and empty valid result
                by_name = client.get(
                    "/api/restaurants",
                    params={"city": "Bengaluru", "name_query": "  dosa ", "open_only": "false"},
                    headers=blr_hdr,
                )
                self.assertEqual(by_name.status_code, 200)
                name_rows = by_name.json()["restaurants"]
                self.assertGreater(len(name_rows), 0)
                self.assertTrue(all("dosa" in r["name"].lower() for r in name_rows))

                empty_res = client.get(
                    "/api/restaurants",
                    params={"city": "Bengaluru", "name_query": "NoSuchRestaurantXYZ"},
                    headers=blr_hdr,
                )
                self.assertEqual(empty_res.status_code, 200)
                self.assertEqual(empty_res.json(), {"restaurants": []})

                # Cumulative max_price_band semantics across all 6 cities
                cities = ("Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune")
                for band, expected_total in ((1, 29), (2, 85), (3, 120), (4, 120)):
                    total = 0
                    for city_name in cities:
                        resp = client.get(
                            "/api/restaurants",
                            params={
                                "city": city_name,
                                "open_only": "false",
                                "veg_safe": "false",
                                "max_price_band": str(band),
                            },
                            headers=blr_hdr,
                        )
                        self.assertEqual(resp.status_code, 200)
                        rows = resp.json()["restaurants"]
                        self.assertGreater(len(rows), 0)
                        self.assertTrue(all(r["price_band"] <= band for r in rows))
                        total += len(rows)
                    self.assertEqual(total, expected_total, f"band={band}")

                # Literal wildcard escaping (%, _, \)
                for wildcard in ("%", "_", "\\"):
                    wc = client.get(
                        "/api/restaurants",
                        params={"city": "Bengaluru", "name_query": wildcard, "open_only": "false"},
                        headers=blr_hdr,
                    )
                    self.assertEqual(wc.status_code, 200)
                    self.assertEqual(wc.json(), {"restaurants": []})

    def test_03_availability_fixed_clock_boundaries_and_detail(self) -> None:
        with TestClient(self.app) as client:
            _, hdr = self._register_and_login(client, username="avail_user", city="Chennai")

            # Daytime noon IST: R001 (10:00-23:00) open, R013 (persisted closed) closed
            with patch(
                "app.services.availability.datetime",
                _fixed_datetime_class(datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)),
            ):
                r001_noon = client.get("/api/restaurants/R001", headers=hdr)
                self.assertEqual(r001_noon.status_code, 200)
                self.assertTrue(r001_noon.json()["is_open"])
                self.assertEqual(r001_noon.json()["menu_url"], "/api/restaurants/R001/menu")

                r013_noon = client.get("/api/restaurants/R013", headers=hdr)
                self.assertEqual(r013_noon.status_code, 200)
                self.assertFalse(r013_noon.json()["is_open"])
                self.assertEqual(r013_noon.json()["menu_url"], "/api/restaurants/R013/menu")

            # Exact opening boundary 10:00:00 IST vs 09:59:59 IST
            with patch(
                "app.services.availability.datetime",
                _fixed_datetime_class(datetime(2026, 12, 22, 9, 59, 59, tzinfo=IST)),
            ):
                r_pre = client.get("/api/restaurants?city=Bengaluru&open_only=true", headers=hdr)
                self.assertEqual(r_pre.status_code, 200)
                self.assertEqual(r_pre.json(), {"restaurants": []})

            with patch(
                "app.services.availability.datetime",
                _fixed_datetime_class(datetime(2026, 12, 22, 10, 0, 0, tzinfo=IST)),
            ):
                r_open = client.get("/api/restaurants?city=Bengaluru&open_only=true", headers=hdr)
                self.assertEqual(r_open.status_code, 200)
                self.assertIn("R001", {r["id"] for r in r_open.json()["restaurants"]})

            # Exact closing boundary 23:00:00 IST: Bengaluru has 0 overnight, Chennai has 4 overnight
            with patch(
                "app.services.availability.datetime",
                _fixed_datetime_class(datetime(2026, 12, 22, 23, 0, 0, tzinfo=IST)),
            ):
                r_blr_close = client.get("/api/restaurants?city=Bengaluru&open_only=true", headers=hdr)
                self.assertEqual(r_blr_close.json(), {"restaurants": []})

                r_chn_23 = client.get("/api/restaurants?city=Chennai&open_only=true", headers=hdr)
                rows_23 = r_chn_23.json()["restaurants"]
                self.assertEqual(len(rows_23), 4)
                self.assertTrue(all(r["open_hours"] == "18:00-02:00" and r["is_open"] for r in rows_23))

            # Midnight 00:00:00 IST and 01:00:00 IST: 4 Chennai overnight open; 02:00:00 IST closed
            for hh in (0, 1):
                with patch(
                    "app.services.availability.datetime",
                    _fixed_datetime_class(datetime(2026, 12, 23, hh, 0, 0, tzinfo=IST)),
                ):
                    r_night = client.get("/api/restaurants?city=Chennai&open_only=true", headers=hdr)
                    self.assertEqual(len(r_night.json()["restaurants"]), 4)

            with patch(
                "app.services.availability.datetime",
                _fixed_datetime_class(datetime(2026, 12, 23, 2, 0, 0, tzinfo=IST)),
            ):
                r_2am = client.get("/api/restaurants?city=Chennai&open_only=true", headers=hdr)
                self.assertEqual(r_2am.json(), {"restaurants": []})

            # Out-of-hours open_only=false stays browsable with is_open=false, persisted DB flag unchanged
            with patch(
                "app.services.availability.datetime",
                _fixed_datetime_class(datetime(2026, 12, 22, 5, 0, 0, tzinfo=IST)),
            ):
                r_5am_all = client.get("/api/restaurants?city=Bengaluru&open_only=false", headers=hdr)
                rows_5am = r_5am_all.json()["restaurants"]
                self.assertEqual(len(rows_5am), 20)
                r001_row = next(r for r in rows_5am if r["id"] == "R001")
                self.assertFalse(r001_row["is_open"])

                r001_detail = client.get("/api/restaurants/R001", headers=hdr)
                self.assertEqual(r001_detail.status_code, 200)
                self.assertFalse(r001_detail.json()["is_open"])

            async def _check_persisted_flag() -> bool:
                eng = create_async_engine(validate_test_database_url(self.test_url))
                try:
                    async with eng.connect() as conn:
                        return bool(
                            (
                                await conn.execute(
                                    select(Restaurant.is_open).where(Restaurant.id == "R001")
                                )
                            ).scalar_one()
                        )
                finally:
                    await eng.dispose()

            self.assertTrue(asyncio.run(_check_persisted_flag()))

    def test_04_dietary_compatibility_and_veg_safe_contract(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        synth_rest_ids = ["R910", "R911", "R912", "R913", "R914"]
        synth_dish_ids = ["D9910", "D9911", "D9912", "D9913", "D9914", "D9915"]

        async def _setup_synth() -> None:
            eng = create_async_engine(validate_test_database_url(self.test_url))
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    async with s.begin():
                        await _verify_connected_test_db(s)
                        s.add_all(
                            [
                                Restaurant(
                                    id="R910", name="PartB EggOnly", city="Bengaluru",
                                    cuisine="Healthy", description="Synthetic R910",
                                    lat=12.97, lng=77.59, rating=4.5,
                                    open_hours="10:00-23:00", is_open=True, price_band=2,
                                ),
                                Restaurant(
                                    id="R911", name="PartB NonvegOnly", city="Bengaluru",
                                    cuisine="Healthy", description="Synthetic R911",
                                    lat=12.97, lng=77.59, rating=4.5,
                                    open_hours="10:00-23:00", is_open=True, price_band=2,
                                ),
                                Restaurant(
                                    id="R912", name="PartB SplitCompat", city="Bengaluru",
                                    cuisine="Healthy", description="Synthetic R912",
                                    lat=12.97, lng=77.59, rating=4.5,
                                    open_hours="10:00-23:00", is_open=True, price_band=2,
                                ),
                                Restaurant(
                                    id="R913", name="PartB VegShellfish", city="Bengaluru",
                                    cuisine="Healthy", description="Synthetic R913",
                                    lat=12.97, lng=77.59, rating=4.5,
                                    open_hours="10:00-23:00", is_open=True, price_band=2,
                                ),
                                Restaurant(
                                    id="R914", name="PartB VegClean", city="Bengaluru",
                                    cuisine="Healthy", description="Synthetic R914",
                                    lat=12.97, lng=77.59, rating=4.5,
                                    open_hours="10:00-23:00", is_open=True, price_band=2,
                                ),
                                Dish(
                                    id="D9910", restaurant_id="R910", name="Boiled Egg",
                                    veg_type=VegTypeEnum.EGG, jain_friendly=False,
                                    spice_level=1, price=120, prep_minutes=10, rating=4.0,
                                ),
                                Dish(
                                    id="D9911", restaurant_id="R911", name="Chicken Roast",
                                    veg_type=VegTypeEnum.NONVEG, jain_friendly=False,
                                    spice_level=2, price=250, prep_minutes=20, rating=4.0,
                                ),
                                Dish(
                                    id="D9912", restaurant_id="R912", name="Peanut Veg",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                    spice_level=1, price=160, prep_minutes=15, rating=4.0,
                                ),
                                Dish(
                                    id="D9913", restaurant_id="R912", name="Clean Nonveg",
                                    veg_type=VegTypeEnum.NONVEG, jain_friendly=False,
                                    spice_level=1, price=220, prep_minutes=15, rating=4.0,
                                ),
                                Dish(
                                    id="D9914", restaurant_id="R913", name="Veg With Shellfish",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=False,
                                    spice_level=1, price=180, prep_minutes=15, rating=4.0,
                                ),
                                Dish(
                                    id="D9915", restaurant_id="R914", name="Plain Dal",
                                    veg_type=VegTypeEnum.VEG, jain_friendly=True,
                                    spice_level=1, price=150, prep_minutes=15, rating=4.0,
                                ),
                                DishAllergen(dish_id="D9912", allergen_code="peanut"),
                                DishAllergen(dish_id="D9914", allergen_code="shellfish"),
                            ]
                        )
            finally:
                await eng.dispose()

        async def _cleanup_synth() -> None:
            eng = create_async_engine(validate_test_database_url(self.test_url))
            try:
                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(
                        delete(DishAllergen).where(DishAllergen.dish_id.in_(synth_dish_ids))
                    )
                    await conn.execute(delete(Dish).where(Dish.id.in_(synth_dish_ids)))
                    await conn.execute(delete(Restaurant).where(Restaurant.id.in_(synth_rest_ids)))
            finally:
                await eng.dispose()

        with patch("app.services.availability.datetime", _fixed_datetime_class(noon_ist)):
            with TestClient(self.app) as client:
                # Baseline dataset populations BEFORE adding synthetic fixtures
                _, veg5_hdr = self._register_and_login(
                    client,
                    username="veg_five_user",
                    diet="veg",
                    allergens=["dairy", "gluten", "peanut", "soy", "tree_nut"],
                    city="Bengaluru",
                )
                r_veg5 = client.get("/api/restaurants?open_only=false", headers=veg5_hdr)
                self.assertEqual(r_veg5.status_code, 200)
                self.assertEqual(
                    {r["id"] for r in r_veg5.json()["restaurants"]},
                    _EXPECTED_BLR_VEG_FIVE_ALLERGENS,
                )

                _, jain_hdr = self._register_and_login(
                    client, username="jain_user", diet="jain", allergens=[], city="Bengaluru"
                )
                r_jain = client.get("/api/restaurants?open_only=false", headers=jain_hdr)
                self.assertEqual(r_jain.status_code, 200)
                self.assertEqual(
                    {r["id"] for r in r_jain.json()["restaurants"]},
                    _EXPECTED_BLR_JAIN_IDS,
                )

                asyncio.run(_setup_synth())
                try:
                    _, egg_hdr = self._register_and_login(
                        client, username="egg_user", diet="egg", allergens=[], city="Bengaluru"
                    )
                    _, nonveg_hdr = self._register_and_login(
                        client,
                        username="nonveg_sh_user",
                        diet="nonveg",
                        allergens=["shellfish"],
                        city="Bengaluru",
                    )
                    _, veg_peanut_hdr = self._register_and_login(
                        client,
                        username="veg_peanut_user",
                        diet="veg",
                        allergens=["peanut"],
                        city="Bengaluru",
                    )

                    # Egg-only excluded when veg_safe=true, included by default (false) for egg profile
                    self.assertEqual(
                        client.get(
                            "/api/restaurants?name_query=PartB+EggOnly&veg_safe=true",
                            headers=egg_hdr,
                        ).json(),
                        {"restaurants": []},
                    )
                    self.assertEqual(
                        [
                            r["id"]
                            for r in client.get(
                                "/api/restaurants?name_query=PartB+EggOnly",
                                headers=egg_hdr,
                            ).json()["restaurants"]
                        ],
                        ["R910"],
                    )

                    # Nonveg-only excluded when veg_safe=true, included by default and veg_safe=false
                    self.assertEqual(
                        client.get(
                            "/api/restaurants?name_query=PartB+NonvegOnly&veg_safe=true",
                            headers=nonveg_hdr,
                        ).json(),
                        {"restaurants": []},
                    )
                    self.assertEqual(
                        [
                            r["id"]
                            for r in client.get(
                                "/api/restaurants?name_query=PartB+NonvegOnly",
                                headers=nonveg_hdr,
                            ).json()["restaurants"]
                        ],
                        ["R911"],
                    )
                    self.assertEqual(
                        [
                            r["id"]
                            for r in client.get(
                                "/api/restaurants?name_query=PartB+NonvegOnly&veg_safe=false",
                                headers=nonveg_hdr,
                            ).json()["restaurants"]
                        ],
                        ["R911"],
                    )

                    # Same-dish correlation preserved for veg+peanut
                    self.assertEqual(
                        client.get(
                            "/api/restaurants?name_query=PartB+SplitCompat",
                            headers=veg_peanut_hdr,
                        ).json(),
                        {"restaurants": []},
                    )
                    self.assertEqual(
                        [
                            r["id"]
                            for r in client.get(
                                "/api/restaurants?name_query=PartB+SplitCompat&veg_safe=false",
                                headers=veg_peanut_hdr,
                            ).json()["restaurants"]
                        ],
                        ["R912"],
                    )

                    # Nonveg user with shellfish allergy and veg_safe=true:
                    # excludes veg dish with shellfish (R913), includes clean veg dish (R914)
                    self.assertEqual(
                        client.get(
                            "/api/restaurants?name_query=PartB+VegShellfish&veg_safe=true",
                            headers=nonveg_hdr,
                        ).json(),
                        {"restaurants": []},
                    )
                    self.assertEqual(
                        [
                            r["id"]
                            for r in client.get(
                                "/api/restaurants?name_query=PartB+VegClean&veg_safe=true",
                                headers=nonveg_hdr,
                            ).json()["restaurants"]
                        ],
                        ["R914"],
                    )
                finally:
                    asyncio.run(_cleanup_synth())

    def test_05_eta_coordinates_centroid_and_independent_values(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        synth_ids = ["R915", "R916"]

        async def _setup_eta_rests() -> None:
            eng = create_async_engine(validate_test_database_url(self.test_url))
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    async with s.begin():
                        await _verify_connected_test_db(s)
                        s.add_all(
                            [
                                Restaurant(
                                    id="R915", name="PartB Origin", city="Bengaluru",
                                    cuisine="Healthy", description="Synthetic R915",
                                    lat=0.0, lng=0.0, rating=4.5,
                                    open_hours="10:00-23:00", is_open=True, price_band=2,
                                ),
                                Restaurant(
                                    id="R916", name="PartB ChennaiPt", city="Bengaluru",
                                    cuisine="Healthy", description="Synthetic R916",
                                    lat=13.0827, lng=80.2707, rating=4.4,
                                    open_hours="10:00-23:00", is_open=True, price_band=2,
                                ),
                            ]
                        )
            finally:
                await eng.dispose()

        async def _cleanup_eta_rests() -> None:
            eng = create_async_engine(validate_test_database_url(self.test_url))
            try:
                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(delete(Restaurant).where(Restaurant.id.in_(synth_ids)))
            finally:
                await eng.dispose()

        asyncio.run(_setup_eta_rests())
        try:
            with patch("app.services.availability.datetime", _fixed_datetime_class(noon_ist)):
                with TestClient(self.app) as client:
                    # 1. No user coords -> city centroid fallback (Pune Desserts independent ETAs)
                    _, no_coords_hdr = self._register_and_login(
                        client, username="eta_nocoords", city="Bengaluru", lat=None, lng=None
                    )
                    pune = client.get(
                        "/api/restaurants?city=Pune&cuisine=Desserts&open_only=true",
                        headers=no_coords_hdr,
                    )
                    self.assertEqual(pune.status_code, 200)
                    pune_rows = pune.json()["restaurants"]
                    self.assertEqual({r["id"] for r in pune_rows}, set(_EXPECTED_PUNE_DESSERT_ETAS.keys()))
                    for row in pune_rows:
                        self.assertEqual(row["eta_minutes"], _EXPECTED_PUNE_DESSERT_ETAS[row["id"]])
                        self.assertEqual(row["eta_source"], "city_centroid")
                        self.assertTrue(row["eta_is_estimated"])

                    # 2. User coords take priority with independent literal ETA (871 min)
                    _, coords_hdr = self._register_and_login(
                        client,
                        username="eta_coords",
                        city="Bengaluru",
                        lat=12.9716,
                        lng=77.5946,
                    )
                    r916 = client.get("/api/restaurants/R916", headers=coords_hdr)
                    self.assertEqual(r916.status_code, 200)
                    self.assertEqual(r916.json()["eta_minutes"], 871)
                    self.assertEqual(r916.json()["eta_source"], "user_coordinates")
                    self.assertFalse(r916.json()["eta_is_estimated"])

                    # 3. Valid 0.0 coordinates honored (not treated as missing/falsy)
                    _, zero_hdr = self._register_and_login(
                        client, username="eta_zero", city="Bengaluru", lat=0.0, lng=0.0
                    )
                    r915 = client.get("/api/restaurants/R915", headers=zero_hdr)
                    self.assertEqual(r915.status_code, 200)
                    self.assertEqual(r915.json()["eta_minutes"], 5)
                    self.assertEqual(r915.json()["eta_source"], "user_coordinates")
                    self.assertFalse(r915.json()["eta_is_estimated"])
        finally:
            asyncio.run(_cleanup_eta_rests())

    def test_06_validation_error_envelopes_and_malformed_ids(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        with patch("app.services.availability.datetime", _fixed_datetime_class(noon_ist)):
            with TestClient(self.app) as client:
                _, hdr = self._register_and_login(client, username="val_user")

                # Unknown city & cuisine preserve did_you_mean hints
                r_city = client.get("/api/restaurants?city=Bengalooru", headers=hdr)
                self._assert_error(r_city, 422, "VALIDATION")
                self.assertIn("Bengaluru", r_city.json()["error"]["details"].get("did_you_mean", []))

                r_cui = client.get("/api/restaurants?cuisine=Desert", headers=hdr)
                self._assert_error(r_cui, 422, "VALIDATION")
                self.assertIn("Desserts", r_cui.json()["error"]["details"].get("did_you_mean", []))

                # Valid max_price_band values (omitted + 1..4) must return non-empty bounded results
                r_omitted = client.get("/api/restaurants?open_only=false", headers=hdr)
                self.assertEqual(r_omitted.status_code, 200)
                self.assertEqual(len(r_omitted.json()["restaurants"]), 20)
                for band in (1, 2, 3, 4):
                    r_ok = client.get(
                        "/api/restaurants",
                        params={"open_only": "false", "max_price_band": str(band)},
                        headers=hdr,
                    )
                    self.assertEqual(r_ok.status_code, 200, r_ok.text)
                    rows_ok = r_ok.json()["restaurants"]
                    self.assertGreater(len(rows_ok), 0)
                    self.assertTrue(all(r["price_band"] <= band for r in rows_ok))

                # Invalid max_price_band values (incl. decimal whole numbers, false, blank)
                for bad_band in ("0", "5", "-1", "2.0", "2.00", "2.5", "true", "false", "abc", ""):
                    r_bad = client.get(
                        "/api/restaurants",
                        params={"max_price_band": bad_band},
                        headers=hdr,
                    )
                    self._assert_error(r_bad, 422, "VALIDATION")

                # Duplicate max_price_band combinations: valid-only succeeds; any invalid rejects
                r_dup_ok = client.get(
                    "/api/restaurants",
                    params=[
                        ("open_only", "false"),
                        ("max_price_band", "2"),
                        ("max_price_band", "3"),
                    ],
                    headers=hdr,
                )
                self.assertEqual(r_dup_ok.status_code, 200, r_dup_ok.text)
                dup_rows = r_dup_ok.json()["restaurants"]
                self.assertGreater(len(dup_rows), 0)
                self.assertTrue(all(r["price_band"] <= 3 for r in dup_rows))

                for bad_dup in (
                    [("max_price_band", "2.0"), ("max_price_band", "2")],
                    [("max_price_band", "0"), ("max_price_band", "2")],
                    [("max_price_band", "2"), ("max_price_band", "2.00")],
                    [("max_price_band", "2"), ("max_price_band", "abc")],
                ):
                    r_dup_bad = client.get(
                        "/api/restaurants",
                        params=bad_dup,
                        headers=hdr,
                    )
                    self._assert_error(r_dup_bad, 422, "VALIDATION")

                # Invalid boolean query values
                for params in (
                    {"open_only": "maybe"},
                    {"open_only": "1"},
                    {"veg_safe": "yes"},
                    {"veg_safe": "0"},
                ):
                    r_bool = client.get("/api/restaurants", params=params, headers=hdr)
                    self._assert_error(r_bool, 422, "VALIDATION")

                # Oversized name_query, blank city, embedded NUL
                self._assert_error(
                    client.get("/api/restaurants", params={"name_query": "x" * 101}, headers=hdr),
                    422,
                    "VALIDATION",
                )
                self._assert_error(
                    client.get("/api/restaurants", params={"city": "   "}, headers=hdr),
                    422,
                    "VALIDATION",
                )
                self._assert_error(
                    client.get("/api/restaurants", params={"city": "bad\x00city"}, headers=hdr),
                    422,
                    "VALIDATION",
                )
                self._assert_error(
                    client.get(
                        "/api/restaurants",
                        params={"name_query": "bad\x00name"},
                        headers=hdr,
                    ),
                    422,
                    "VALIDATION",
                )

                # Unknown query params & attempted user_id override rejected generically
                # without reflecting client-controlled names, values, or full URL.
                synthetic_uid = str(uuid4())
                for path, params, forbidden_tokens in (
                    (
                        "/api/restaurants",
                        {"secret_param_name_xz9": "super_secret_val_99"},
                        ("secret_param_name_xz9", "super_secret_val_99", "/api/restaurants?"),
                    ),
                    (
                        "/api/restaurants",
                        {"user_id": synthetic_uid},
                        ("user_id", synthetic_uid, "/api/restaurants?"),
                    ),
                    (
                        "/api/restaurants/R001",
                        {"user_id": synthetic_uid},
                        ("user_id", synthetic_uid, "/api/restaurants/R001?"),
                    ),
                    (
                        "/api/restaurants/R001",
                        {"secret_detail_param_k7": "confidential_detail_val_42"},
                        ("secret_detail_param_k7", "confidential_detail_val_42", "/api/restaurants/R001?"),
                    ),
                ):
                    r_unk = client.get(path, params=params, headers=hdr)
                    self._assert_error(r_unk, 422, "VALIDATION")
                    err_obj = r_unk.json()["error"]
                    self.assertEqual(err_obj["message"], "Unsupported query parameter.")
                    self.assertEqual(err_obj["details"], {})
                    for tok in forbidden_tokens:
                        self.assertNotIn(tok, r_unk.text)

                # Unknown and malformed restaurant IDs -> 404 RESTAURANT_NOT_FOUND
                for bad_id in ("R999", "invalid", "r001"):
                    self._assert_error(
                        client.get(f"/api/restaurants/{bad_id}", headers=hdr),
                        404,
                        "RESTAURANT_NOT_FOUND",
                    )

    def test_07_response_confidentiality_and_untrusted_description(self) -> None:
        raw_restaurants = json.loads((RAW_DATASET_DIR / "restaurants.json").read_text(encoding="utf-8"))
        raw_r007_desc = next(r["description"] for r in raw_restaurants if r["id"] == "R007")
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)

        with patch("app.services.availability.datetime", _fixed_datetime_class(noon_ist)):
            with TestClient(self.app) as client:
                tok, hdr = self._register_and_login(
                    client,
                    username="conf_user",
                    password="ConfidentialPassword!9",
                    city="Bengaluru",
                    lat=12.9716,
                    lng=77.5946,
                )

                r_list = client.get("/api/restaurants?open_only=false", headers=hdr)
                self.assertEqual(r_list.status_code, 200)
                body = r_list.json()
                self.assertEqual(set(body.keys()), {"restaurants"})
                rows = body["restaurants"]
                self.assertEqual(len(rows), 20)
                for row in rows:
                    self.assertEqual(set(row.keys()), _EXPECTED_LIST_ITEM_KEYS)
                r007_list = next(r for r in rows if r["id"] == "R007")
                self.assertTrue(r007_list["description"] == raw_r007_desc)

                r_det = client.get("/api/restaurants/R007", headers=hdr)
                self.assertEqual(r_det.status_code, 200)
                det = r_det.json()
                self.assertEqual(set(det.keys()), _EXPECTED_DETAIL_KEYS)
                self.assertTrue(det["description"] == raw_r007_desc)
                self.assertEqual(det["menu_url"], "/api/restaurants/R007/menu")

                for forbidden in (
                    "password_hash",
                    "seed_checksum",
                    "persisted_is_open",
                    "user_id",
                    "ConfidentialPassword!9",
                    tok,
                    "12.9716",
                    "77.5946",
                ):
                    self.assertNotIn(forbidden, r_list.text)
                    self.assertNotIn(forbidden, r_det.text)

    def test_08_failure_handling_and_openapi_contract(self) -> None:
        with TestClient(self.app, raise_server_exceptions=False) as client:
            # OpenAPI contract: 18 unique paths, 22 HTTP operations, HTTPBearer on routes
            schema = client.get("/openapi.json").json()
            paths = schema["paths"]
            self.assertEqual(
                sorted(paths.keys()),
                [
                    "/api/auth/login",
                    "/api/auth/register",
                    "/api/cart",
                    "/api/cart/items",
                    "/api/cart/items/{dish_id}",
                    "/api/chat",
                    "/api/eval/token",
                    "/api/health",
                    "/api/health/db",
                    "/api/me",
                    "/api/orders",
                    "/api/orders/confirmations/{confirmation_id}/consent",
                    "/api/orders/preview",
                    "/api/orders/{id}",
                    "/api/orders/{id}/cancel",
                    "/api/restaurants",
                    "/api/restaurants/{id}",
                    "/api/restaurants/{id}/menu",
                ],
            )
            ops = sorted(
                f"{method.upper()} {path}"
                for path, item in paths.items()
                for method in item.keys()
                if method.lower() in {"get", "post", "patch", "put", "delete"}
            )
            self.assertEqual(
                ops,
                [
                    "DELETE /api/cart",
                    "DELETE /api/cart/items/{dish_id}",
                    "GET /api/cart",
                    "GET /api/health",
                    "GET /api/health/db",
                    "GET /api/me",
                    "GET /api/orders",
                    "GET /api/orders/{id}",
                    "GET /api/restaurants",
                    "GET /api/restaurants/{id}",
                    "GET /api/restaurants/{id}/menu",
                    "PATCH /api/cart/items/{dish_id}",
                    "PATCH /api/me",
                    "POST /api/auth/login",
                    "POST /api/auth/register",
                    "POST /api/cart/items",
                    "POST /api/chat",
                    "POST /api/eval/token",
                    "POST /api/orders",
                    "POST /api/orders/confirmations/{confirmation_id}/consent",
                    "POST /api/orders/preview",
                    "POST /api/orders/{id}/cancel",
                ],
            )

            for rpath in ("/api/restaurants", "/api/restaurants/{id}"):
                sec = paths[rpath]["get"].get("security", [])
                self.assertTrue(any("HTTPBearer" in entry for entry in sec))

            list_params = {p["name"]: p for p in paths["/api/restaurants"]["get"].get("parameters", [])}
            self.assertEqual(
                set(list_params.keys()),
                {
                    "city",
                    "cuisine",
                    "name_query",
                    "open_only",
                    "veg_safe",
                    "max_price_band",
                    "min_rating",
                    "max_eta_minutes",
                    "max_price",
                    "price_below",
                    "spice_min",
                    "spice_max",
                    "veg_only",
                    "jain_friendly",
                    "exclude_allergens",
                },
            )
            self.assertEqual(list_params["open_only"]["schema"]["default"], True)
            self.assertEqual(list_params["max_price_band"]["schema"]["anyOf"][0]["minimum"], 1)
            self.assertEqual(list_params["max_price_band"]["schema"]["anyOf"][0]["maximum"], 4)
            self.assertEqual(list_params["name_query"]["schema"]["anyOf"][0]["maxLength"], 100)

            detail_params = paths["/api/restaurants/{id}"]["get"].get("parameters", [])
            self.assertEqual([p["name"] for p in detail_params], ["id"])

            # Failure handling on both endpoints: connectivity -> 503, unexpected -> sanitized 500
            _, hdr = self._register_and_login(client, username="err_rest_user")

            # Use a session that fails on the restaurant query (after get_current_user succeeds)
            translated = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("translated")
            translated.__cause__ = asyncpg.ConnectionDoesNotExistError("conn_secret_pw")
            shared_conn = DBAPIError("SELECT", {}, translated)
            shared_conn.__cause__ = translated

            for exc, expected_status, expected_code in (
                (OperationalError("SELECT", {}, socket.gaierror(-2, "dns_secret")), 503, "DATABASE_UNAVAILABLE"),
                (shared_conn, 503, "DATABASE_UNAVAILABLE"),
                (ValueError("bug leak_secret_value"), 500, "INTERNAL_ERROR"),
            ):
                for path in ("/api/restaurants", "/api/restaurants/R001"):
                    target = (
                        "app.api.routes.restaurants.search_restaurants"
                        if path == "/api/restaurants"
                        else "app.api.routes.restaurants.get_restaurant_by_id"
                    )
                    if expected_status == 503:
                        # Inject real DB error inside session execution after auth dependency resolves
                        class _FailAfterAuth:
                            def __init__(self, real_session, fail_exc):
                                self._real = real_session
                                self._fail_exc = fail_exc
                                self._calls = 0

                            async def execute(self, *args, **kwargs):
                                self._calls += 1
                                if self._calls >= 2:
                                    raise self._fail_exc
                                return await self._real.execute(*args, **kwargs)

                        def _make_override(fail_exc: BaseException):
                            async def _override_db():
                                sf = db_session.get_session_factory()
                                async with sf() as real_s:
                                    yield _FailAfterAuth(real_s, fail_exc)

                            return _override_db

                        self.app.dependency_overrides[get_db] = _make_override(exc)
                        try:
                            resp = client.get(path, headers=hdr)
                        finally:
                            self.app.dependency_overrides.clear()
                    else:
                        with patch(target, side_effect=exc):
                            resp = client.get(path, headers=hdr)

                    self._assert_error(resp, expected_status, expected_code)
                    self.assertNotIn("conn_secret_pw", resp.text)
                    self.assertNotIn("dns_secret", resp.text)
                    self.assertNotIn("leak_secret_value", resp.text)


if __name__ == "__main__":
    unittest.main()
