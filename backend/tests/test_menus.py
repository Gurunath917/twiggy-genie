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
)
from app.services.availability import IST  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

SYNTHETIC_JWT_SECRET = "synthetic-menus-jwt-secret-key-at-least-32-bytes!!"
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

_EXPECTED_MENU_REST_KEYS = {"id", "name", "is_open"}
_EXPECTED_DISH_KEYS = {
    "id",
    "name",
    "veg_type",
    "jain_friendly",
    "spice_level",
    "allergens",
    "price",
    "prep_minutes",
    "rating",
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


class TestMenuRestEndpoints(unittest.TestCase):
    """M2.5 HTTP integration tests for GET /api/restaurants/{id}/menu.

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
        password: str = "MenuPass!1234",
        diet: str = "nonveg",
        allergens: list[str] | None = None,
        city: str = "Bengaluru",
        budget: int | None = 400,
        lat: float | None = None,
        lng: float | None = None,
    ) -> tuple[str, dict[str, str]]:
        reg = client.post(
            "/api/auth/register",
            json={
                "username": username,
                "password": password,
                "diet": diet,
                "allergens": allergens or [],
                "city": city,
                "budget": budget,
                "lat": lat,
                "lng": lng,
            },
        )
        self.assertEqual(reg.status_code, 201, reg.text)
        login = client.post(
            "/api/auth/login",
            json={"username": username, "password": password},
        )
        self.assertEqual(login.status_code, 200, login.text)
        token = login.json()["token"]
        return token, {"Authorization": f"Bearer {token}"}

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

    def _assert_error(self, resp, status_code: int, code: str) -> None:
        self.assertEqual(resp.status_code, status_code, resp.text)
        body = resp.json()
        self.assertIn("error", body)
        self.assertEqual(body["error"]["code"], code)
        self.assertIsInstance(body["error"]["message"], str)
        self.assertIsInstance(body["error"]["details"], dict)

    def test_01_authentication_and_response_confidentiality(self) -> None:
        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        expired = self._mint_token(sub=str(uuid4()), exp_offset_seconds=-60)
        missing_user = self._mint_token(sub=str(uuid4()), exp_offset_seconds=600)

        with patch("app.services.availability.datetime", _fixed_datetime_class(noon_ist)):
            with TestClient(self.app) as client:
                tok, hdr = self._register_and_login(
                    client,
                    username="menu_conf_user",
                    password="MenuSecret!987",
                    lat=12.9716,
                    lng=77.5946,
                )
                for bad_hdr in (
                    {},
                    {"Authorization": "Basic abc"},
                    {"Authorization": "Bearer malformed"},
                    {"Authorization": f"Bearer {expired}"},
                    {"Authorization": f"Bearer {missing_user}"},
                ):
                    r401 = client.get("/api/restaurants/R001/menu", headers=bad_hdr)
                    self._assert_error(r401, 401, "UNAUTHENTICATED")
                    self.assertEqual(r401.headers.get("www-authenticate"), "Bearer")

                ok = client.get("/api/restaurants/R001/menu", headers=hdr)
                self.assertEqual(ok.status_code, 200)
                body = ok.json()
                self.assertEqual(set(body.keys()), {"restaurant", "dishes"})
                self.assertEqual(set(body["restaurant"].keys()), _EXPECTED_MENU_REST_KEYS)
                self.assertEqual(len(body["dishes"]), 25)
                for dish in body["dishes"]:
                    self.assertEqual(set(dish.keys()), _EXPECTED_DISH_KEYS)

                for forbidden in (
                    "description",
                    "open_hours",
                    "city",
                    "seed_checksum",
                    "password_hash",
                    "user_id",
                    "MenuSecret!987",
                    tok,
                    "12.9716",
                    "77.5946",
                ):
                    self.assertNotIn(forbidden, ok.text)

    def test_02_profiles_tighten_only_allergens_price_and_spice(self) -> None:
        raw_dishes = json.loads((RAW_DATASET_DIR / "dishes.json").read_text(encoding="utf-8"))
        r001_raw = sorted([d for d in raw_dishes if d["restaurant_id"] == "R001"], key=lambda x: x["id"])
        expected_veg_ids = [d["id"] for d in r001_raw if d["veg_type"] == "veg"]
        expected_veg_no_peanut = [
            d["id"]
            for d in r001_raw
            if d["veg_type"] == "veg" and "peanut" not in d["allergens"]
        ]
        expected_veg_no_gluten = [
            d["id"]
            for d in r001_raw
            if d["veg_type"] == "veg" and "gluten" not in d["allergens"]
        ]
        expected_jain_ids = [
            d["id"] for d in r001_raw if d["veg_type"] == "veg" and d["jain_friendly"]
        ]
        expected_veg_peanut_gluten = [
            d["id"]
            for d in r001_raw
            if d["veg_type"] == "veg" and not ({"peanut", "gluten"} & set(d["allergens"]))
        ]
        self.assertEqual(len(expected_veg_ids), 22)
        self.assertEqual(len(expected_veg_no_peanut), 18)
        self.assertEqual(len(expected_veg_no_gluten), 19)
        self.assertEqual(len(expected_veg_peanut_gluten), 15)
        self.assertEqual(
            len(
                {
                    tuple(expected_veg_ids),
                    tuple(expected_veg_no_peanut),
                    tuple(expected_veg_no_gluten),
                    tuple(expected_veg_peanut_gluten),
                }
            ),
            4,
        )
        expected_veg_no_peanut_soy_gluten = [
            d["id"]
            for d in r001_raw
            if d["veg_type"] == "veg"
            and not ({"peanut", "soy", "gluten"} & set(d["allergens"]))
        ]
        expected_price_le_286 = [d["id"] for d in r001_raw if d["price"] <= 286]

        noon_ist = datetime(2026, 12, 22, 12, 0, 0, tzinfo=IST)
        with patch("app.services.availability.datetime", _fixed_datetime_class(noon_ist)):
            with TestClient(self.app) as client:
                _, veg_hdr = self._register_and_login(
                    client,
                    username="menu_veg_peanut",
                    diet="veg",
                    allergens=["peanut"],
                    budget=100,
                )
                _, veg_clean_hdr = self._register_and_login(
                    client,
                    username="menu_veg_clean",
                    diet="veg",
                    allergens=[],
                )
                _, jain_hdr = self._register_and_login(
                    client,
                    username="menu_jain",
                    diet="jain",
                    allergens=[],
                )
                _, nonveg_hdr = self._register_and_login(
                    client,
                    username="menu_nonveg",
                    diet="nonveg",
                    allergens=[],
                    budget=100,
                )

                # Profile budget_max=100 does NOT become an implicit menu price cap
                r_all = client.get("/api/restaurants/R001/menu", headers=nonveg_hdr)
                self.assertEqual(r_all.status_code, 200)
                self.assertEqual(len(r_all.json()["dishes"]), 25)

                # Duplicate dish names remain distinct with original IDs
                by_id = {d["id"]: d for d in r_all.json()["dishes"]}
                self.assertEqual(by_id["D0014"]["name"], by_id["D0016"]["name"])
                self.assertNotEqual(by_id["D0014"]["price"], by_id["D0016"]["price"])
                self.assertEqual(by_id["D0013"]["name"], by_id["D0022"]["name"])
                self.assertNotEqual(by_id["D0013"]["spice_level"], by_id["D0022"]["spice_level"])

                # Tighten-only: veg+peanut cannot be relaxed by veg_only=false or omitting peanut
                r_veg_relax = client.get(
                    "/api/restaurants/R001/menu?veg_only=false&exclude_allergens=gluten,gluten",
                    headers=veg_hdr,
                )
                self.assertEqual(r_veg_relax.status_code, 200)
                self.assertEqual(
                    [d["id"] for d in r_veg_relax.json()["dishes"]],
                    expected_veg_peanut_gluten,
                )

                # F-01: Repeated exclude_allergens proof where each exclusion changes the result set
                # (authenticated vegetarian user with no profile allergens on R001).
                for label, params, expected_ids in (
                    ("no exclusions", None, expected_veg_ids),
                    ("peanut only", [("exclude_allergens", "peanut")], expected_veg_no_peanut),
                    ("gluten only", [("exclude_allergens", "gluten")], expected_veg_no_gluten),
                    (
                        "repeated peanut then gluten",
                        [("exclude_allergens", "peanut"), ("exclude_allergens", "gluten")],
                        expected_veg_peanut_gluten,
                    ),
                    (
                        "repeated gluten then peanut",
                        [("exclude_allergens", "gluten"), ("exclude_allergens", "peanut")],
                        expected_veg_peanut_gluten,
                    ),
                    (
                        "csv peanut,gluten",
                        [("exclude_allergens", "peanut,gluten")],
                        expected_veg_peanut_gluten,
                    ),
                    (
                        "repeated duplicates and mixed case",
                        [
                            ("exclude_allergens", " Peanut , peanut "),
                            ("exclude_allergens", "GLUTEN, gluten"),
                        ],
                        expected_veg_peanut_gluten,
                    ),
                ):
                    r_case = client.get(
                        "/api/restaurants/R001/menu", params=params, headers=veg_clean_hdr
                    )
                    self.assertEqual(r_case.status_code, 200, label)
                    actual_ids = [d["id"] for d in r_case.json()["dishes"]]
                    self.assertEqual(actual_ids, expected_ids, label)

                # Repeated exclude_allergens parameters are unioned with profile allergens
                r_rep = client.get(
                    "/api/restaurants/R001/menu",
                    params=[
                        ("exclude_allergens", "soy"),
                        ("exclude_allergens", " Gluten "),
                    ],
                    headers=veg_hdr,
                )
                self.assertEqual(r_rep.status_code, 200)
                self.assertEqual(
                    [d["id"] for d in r_rep.json()["dishes"]],
                    expected_veg_no_peanut_soy_gluten,
                )

                # Jain baseline cannot be relaxed by jain_friendly=false
                r_jain_relax = client.get(
                    "/api/restaurants/R001/menu?jain_friendly=false&veg_only=false",
                    headers=jain_hdr,
                )
                self.assertEqual(r_jain_relax.status_code, 200)
                self.assertEqual(
                    [d["id"] for d in r_jain_relax.json()["dishes"]],
                    expected_jain_ids,
                )

                # Explicit tightening on nonveg user
                r_nv_veg = client.get(
                    "/api/restaurants/R001/menu?veg_only=true",
                    headers=nonveg_hdr,
                )
                self.assertEqual(
                    [d["id"] for d in r_nv_veg.json()["dishes"]],
                    expected_veg_ids,
                )
                r_nv_jain = client.get(
                    "/api/restaurants/R001/menu?jain_friendly=true",
                    headers=nonveg_hdr,
                )
                self.assertEqual(
                    [d["id"] for d in r_nv_jain.json()["dishes"]],
                    expected_jain_ids,
                )

                # Inclusive max_price and zero-spice filter
                r_price = client.get(
                    "/api/restaurants/R001/menu?max_price=286", headers=nonveg_hdr
                )
                self.assertEqual(
                    [d["id"] for d in r_price.json()["dishes"]],
                    expected_price_le_286,
                )

                r_sp0 = client.get(
                    "/api/restaurants/R001/menu?spice_min=0&spice_max=0", headers=nonveg_hdr
                )
                self.assertEqual([d["id"] for d in r_sp0.json()["dishes"]], ["D0013"])

                # Empty valid match
                r_empty = client.get(
                    "/api/restaurants/R001/menu?max_price=50", headers=nonveg_hdr
                )
                self.assertEqual(r_empty.status_code, 200)
                self.assertEqual(r_empty.json()["dishes"], [])

                # Profile preferences remain untouched after menu browsing
                me = client.get("/api/me", headers=veg_hdr).json()
                self.assertEqual(me["profile"]["diet"], "veg")
                self.assertEqual(me["profile"]["allergens"], ["peanut"])
                self.assertEqual(me["profile"]["budget"], 100)

    def test_03_availability_validation_and_confidential_unknown_params(self) -> None:
        with TestClient(self.app) as client:
            _, hdr = self._register_and_login(client, username="menu_val_user")

            # Closed R013 and out-of-hours R001 remain browsable with is_open=False
            with patch(
                "app.services.availability.datetime",
                _fixed_datetime_class(datetime(2026, 12, 22, 12, 0, tzinfo=IST)),
            ):
                r013 = client.get("/api/restaurants/R013/menu", headers=hdr)
                self.assertEqual(r013.status_code, 200)
                self.assertFalse(r013.json()["restaurant"]["is_open"])
                self.assertEqual(len(r013.json()["dishes"]), 25)

            with patch(
                "app.services.availability.datetime",
                _fixed_datetime_class(datetime(2026, 12, 22, 5, 0, tzinfo=IST)),
            ):
                r001_5am = client.get("/api/restaurants/R001/menu", headers=hdr)
                self.assertEqual(r001_5am.status_code, 200)
                self.assertFalse(r001_5am.json()["restaurant"]["is_open"])
                self.assertEqual(len(r001_5am.json()["dishes"]), 25)

            async def _r001_flag() -> bool:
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

            self.assertTrue(asyncio.run(_r001_flag()))

            # Unknown & malformed restaurant IDs -> 404 RESTAURANT_NOT_FOUND
            for bad_id in ("R999", "invalid", "r001"):
                self._assert_error(
                    client.get(f"/api/restaurants/{bad_id}/menu", headers=hdr),
                    404,
                    "RESTAURANT_NOT_FOUND",
                )

            # Invalid numeric, boolean, cross-field spice, allergen, and duplicate params
            for bad_params in (
                {"max_price": "0"},
                {"max_price": "-10"},
                {"max_price": "2.0"},
                {"max_price": "2.00"},
                {"max_price": "2.5"},
                {"max_price": "true"},
                {"max_price": "false"},
                {"max_price": "abc"},
                {"max_price": ""},
                [("max_price", "2.0"), ("max_price", "200")],
                [("max_price", "0"), ("max_price", "200")],
                {"spice_min": "-1"},
                {"spice_min": "6"},
                {"spice_min": "1.0"},
                {"spice_max": "true"},
                {"spice_max": ""},
                [("spice_min", "1.0"), ("spice_min", "1")],
                {"spice_min": "4", "spice_max": "2"},
                {"veg_only": "maybe"},
                {"veg_only": "1"},
                {"jain_friendly": "yes"},
                {"exclude_allergens": ""},
                {"exclude_allergens": "   "},
                {"exclude_allergens": "peanut,,dairy"},
                {"exclude_allergens": "peanut,"},
                {"exclude_allergens": "walnut"},
                {"exclude_allergens": "pea\x00nut"},
                {"exclude_allergens": "a" * 257},
                [("exclude_allergens", "badtok"), ("exclude_allergens", "peanut")],
            ):
                resp = client.get("/api/restaurants/R001/menu", params=bad_params, headers=hdr)
                self._assert_error(resp, 422, "VALIDATION")

            # Unsupported query params (incl. user_id) rejected generically without reflection
            synthetic_uid = str(uuid4())
            for params, forbidden_tokens in (
                (
                    {"secret_menu_param_x9": "secret_menu_val_77"},
                    ("secret_menu_param_x9", "secret_menu_val_77", "/menu?"),
                ),
                (
                    {"user_id": synthetic_uid},
                    ("user_id", synthetic_uid, "/menu?"),
                ),
            ):
                r_unk = client.get("/api/restaurants/R001/menu", params=params, headers=hdr)
                self._assert_error(r_unk, 422, "VALIDATION")
                self.assertEqual(r_unk.json()["error"]["message"], "Unsupported query parameter.")
                self.assertEqual(r_unk.json()["error"]["details"], {})
                for tok in forbidden_tokens:
                    self.assertNotIn(tok, r_unk.text)

    def test_04_failure_handling_and_openapi_contract(self) -> None:
        with TestClient(self.app, raise_server_exceptions=False) as client:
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

            menu_op = paths["/api/restaurants/{id}/menu"]["get"]
            self.assertTrue(any("HTTPBearer" in entry for entry in menu_op.get("security", [])))
            params = {p["name"]: p for p in menu_op.get("parameters", [])}
            self.assertEqual(
                set(params.keys()),
                {
                    "id",
                    "veg_only",
                    "jain_friendly",
                    "max_price",
                    "price_below",
                    "spice_min",
                    "spice_max",
                    "exclude_allergens",
                    "max_eta_minutes",
                },
            )
            self.assertEqual(params["max_price"]["schema"]["anyOf"][0]["minimum"], 1)
            self.assertEqual(params["spice_min"]["schema"]["anyOf"][0]["minimum"], 0)
            self.assertEqual(params["spice_min"]["schema"]["anyOf"][0]["maximum"], 5)
            self.assertEqual(params["spice_max"]["schema"]["anyOf"][0]["minimum"], 0)
            self.assertEqual(params["spice_max"]["schema"]["anyOf"][0]["maximum"], 5)
            self.assertEqual(params["exclude_allergens"]["schema"]["anyOf"][0]["type"], "string")

            # Failure handling: 503 connectivity (incl. shared-object DBAPIError) & sanitized 500
            _, hdr = self._register_and_login(client, username="menu_err_user")
            translated = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("translated")
            translated.__cause__ = asyncpg.ConnectionDoesNotExistError("conn_secret_menu")
            shared_conn = DBAPIError("SELECT", {}, translated)
            shared_conn.__cause__ = translated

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

            for exc in (
                OperationalError("SELECT", {}, socket.gaierror(-2, "dns_menu_secret")),
                shared_conn,
            ):
                self.app.dependency_overrides[get_db] = _make_override(exc)
                try:
                    resp = client.get("/api/restaurants/R001/menu", headers=hdr)
                finally:
                    self.app.dependency_overrides.clear()
                self._assert_error(resp, 503, "DATABASE_UNAVAILABLE")
                self.assertNotIn("conn_secret_menu", resp.text)
                self.assertNotIn("dns_menu_secret", resp.text)

            with patch(
                "app.api.routes.menus.get_restaurant_menu",
                side_effect=ValueError("menu_leak_secret"),
            ):
                r500 = client.get("/api/restaurants/R001/menu", headers=hdr)
            self._assert_error(r500, 500, "INTERNAL_ERROR")
            self.assertNotIn("menu_leak_secret", r500.text)


if __name__ == "__main__":
    unittest.main()
