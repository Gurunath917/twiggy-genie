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
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import httpx
import jwt
from sqlalchemy import delete, exists, select, text, update
from sqlalchemy.dialects.postgresql import asyncpg as sa_asyncpg
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
RAW_DATASET_DIR = PROJECT_ROOT / "data" / "raw" / "twiggy_genie_v1"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.api.deps import get_current_user, get_current_user_id  # noqa: E402
from app.api.routes.cart import router as cart_router  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.rate_limit import auth_rate_limiter  # noqa: E402
from app.core.security import create_access_token, decode_access_token  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    Allergen,
    Cart,
    CartItem,
    ConfirmationStatusEnum,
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
from app.services.availability import IST  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

SYNTHETIC_JWT_SECRET = "synthetic-cart-http-jwt-secret-at-least-32-bytes!!"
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

_EXPECTED_CART_KEYS = {"restaurant", "items", "subtotal", "warnings", "version"}
_EXPECTED_CART_REST_KEYS = {"id", "name", "is_open"}
_EXPECTED_CART_ITEM_KEYS = {
    "dish_id",
    "name",
    "quantity",
    "unit_price",
    "veg_type",
    "allergens",
    "violations",
}

_OPEN_DAY_IST = datetime(2026, 6, 15, 19, 30, tzinfo=IST)
_EARLY_MORNING_IST = datetime(2026, 6, 15, 5, 0, tzinfo=IST)
_OVERNIGHT_LATE_IST = datetime(2026, 6, 15, 23, 0, tzinfo=IST)
_OVERNIGHT_EARLY_IST = datetime(2026, 6, 16, 1, 0, tzinfo=IST)
_OVERNIGHT_CLOSED_IST = datetime(2026, 6, 16, 2, 0, tzinfo=IST)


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
        raise RuntimeError(
            f"Unsafe target database: {db_name!r}; expected {APPROVED_TEST_DB!r}."
        )


def _make_failing_db_override(exc: Exception):
    """Closure factory avoiding FastAPI deep-copy issues on exception instances."""

    class _FailingSession:
        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        async def execute(self, *_args, **_kwargs):
            raise exc

    async def _override():
        yield _FailingSession()

    return _override


class TestCartRestEndpoints(unittest.TestCase):
    """M3 Part B HTTP integration tests for the five authenticated /api/cart endpoints."""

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
                    asyncio.run(cls._cleanup_all_test_data())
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
                    # Disjoint synthetic restaurant/dishes for egg, multi-allergen, and snapshot tests
                    s.add(
                        Restaurant(
                            id="R940",
                            name="Synthetic Cart HTTP Kitchen",
                            city="Bengaluru",
                            cuisine="South Indian",
                            description="Synthetic restaurant for M3 Part B HTTP tests.",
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
                                id="D9940",
                                restaurant_id="R940",
                                name="HTTP Veg Control",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=1,
                                price=150,
                                prep_minutes=10,
                                rating=4.2,
                            ),
                            Dish(
                                id="D9941",
                                restaurant_id="R940",
                                name="HTTP Untagged Egg Dish",
                                veg_type=VegTypeEnum.EGG,
                                jain_friendly=False,
                                spice_level=2,
                                price=180,
                                prep_minutes=12,
                                rating=4.0,
                            ),
                            Dish(
                                id="D9942",
                                restaurant_id="R940",
                                name="HTTP Multi Allergen Veg",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=2,
                                price=220,
                                prep_minutes=15,
                                rating=4.3,
                            ),
                        ]
                    )
                    await s.flush()
                    s.add_all(
                        [
                            DishAllergen(dish_id="D9942", allergen_code="peanut"),
                            DishAllergen(dish_id="D9942", allergen_code="gluten"),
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

    def setUp(self) -> None:
        auth_rate_limiter.clear()
        asyncio.run(self._clean_user_and_cart_rows())
        asyncio.run(db_session.reset_db_state_async())
        self.app = create_app()

    def tearDown(self) -> None:
        try:
            auth_rate_limiter.clear()
            if hasattr(self, "app"):
                self.app.dependency_overrides.clear()
            asyncio.run(self._clean_user_and_cart_rows())
        finally:
            asyncio.run(db_session.reset_db_state_async())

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

    def _register_and_login(
        self,
        client: TestClient,
        username: str,
        *,
        password: str = "StrongPass!123",
        diet: str = "nonveg",
        allergens: list[str] | None = None,
        budget: int | None = 1000,
    ) -> tuple[str, dict[str, str]]:
        reg = client.post(
            "/api/auth/register",
            json={
                "username": username,
                "password": password,
                "diet": diet,
                "allergens": allergens or [],
                "city": "Bengaluru",
                "budget": budget,
                "address_line": "12 MG Road",
                "lat": None,
                "lng": None,
            },
        )
        self.assertEqual(reg.status_code, 201, reg.text)
        login = client.post(
            "/api/auth/login",
            json={"username": username, "password": password},
        )
        self.assertEqual(login.status_code, 200, login.text)
        token = login.json()["token"]
        return reg.json()["user"]["id"], {"Authorization": f"Bearer {token}"}

    async def _snapshot_cart_db(self, user_id: str) -> dict[str, object]:
        eng = create_async_engine(self.test_url)
        sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                async with s.begin():
                    carts = (
                        await s.execute(select(Cart).where(Cart.user_id == UUID(user_id)))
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
        finally:
            await eng.dispose()

    async def _insert_pending_confirmation(
        self, user_id: str, cart_id: UUID, cart_version: int, restaurant_id: str
    ) -> UUID:
        cid = uuid4()
        now = datetime.now(timezone.utc)
        eng = create_async_engine(self.test_url)
        sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                async with s.begin():
                    await _verify_connected_test_db(s)
                    s.add(
                        OrderConfirmation(
                            confirmation_id=cid,
                            user_id=UUID(user_id),
                            cart_id=cart_id,
                            cart_version=cart_version,
                            order_fingerprint="b" * 64,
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
                            status=ConfirmationStatusEnum.PENDING,
                            expires_at=now + timedelta(minutes=10),
                        )
                    )
        finally:
            await eng.dispose()
        return cid

    def _assert_cart_shape(self, data: dict) -> None:
        self.assertEqual(set(data.keys()), _EXPECTED_CART_KEYS)
        if data["restaurant"] is not None:
            self.assertEqual(set(data["restaurant"].keys()), _EXPECTED_CART_REST_KEYS)
        for item in data["items"]:
            self.assertEqual(set(item.keys()), _EXPECTED_CART_ITEM_KEYS)

    def test_01_authentication_challenges_and_zero_leakage(self) -> None:
        now = int(datetime.now(timezone.utc).timestamp())
        expired_tok = jwt.encode(
            {
                "sub": str(uuid4()),
                "iss": SYNTHETIC_JWT_ISSUER,
                "aud": SYNTHETIC_JWT_AUDIENCE,
                "iat": now - 7200,
                "exp": now - 3600,
            },
            SYNTHETIC_JWT_SECRET,
            algorithm=SYNTHETIC_JWT_ALGORITHM,
        )
        bad_sig_tok = jwt.encode(
            {
                "sub": str(uuid4()),
                "iss": SYNTHETIC_JWT_ISSUER,
                "aud": SYNTHETIC_JWT_AUDIENCE,
                "iat": now,
                "exp": now + 3600,
            },
            "different-wrong-signing-secret-key-at-least-32-bytes!",
            algorithm=SYNTHETIC_JWT_ALGORITHM,
        )
        ghost_uid = uuid4()
        ghost_tok, ghost_ttl = create_access_token(ghost_uid)
        self.assertIsInstance(ghost_tok, str)
        self.assertGreater(ghost_ttl, 0)
        self.assertEqual(decode_access_token(ghost_tok), ghost_uid)
        self.assertNotIn(get_current_user_id, self.app.dependency_overrides)

        async def _ghost_exists() -> bool:
            eng = create_async_engine(self.test_url)
            try:
                async with eng.connect() as conn:
                    await _verify_connected_test_db(conn)
                    row = (
                        await conn.execute(select(User.id).where(User.id == ghost_uid))
                    ).scalar_one_or_none()
                    return row is not None
            finally:
                await eng.dispose()

        self.assertFalse(asyncio.run(_ghost_exists()))

        header_cases: tuple[tuple[str, dict[str, str]], ...] = (
            ("missing", {}),
            ("basic_scheme", {"Authorization": "Basic abcdef"}),
            ("malformed_jwt", {"Authorization": "Bearer not-a-jwt"}),
            ("expired", {"Authorization": f"Bearer {expired_tok}"}),
            ("bad_sig", {"Authorization": f"Bearer {bad_sig_tok}"}),
            ("ghost_user", {"Authorization": f"Bearer {ghost_tok}"}),
        )
        ghost_results: list[tuple[str, int, str]] = []
        with TestClient(self.app) as client:
            for label, hdrs in header_cases:
                calls = (
                    ("GET /api/cart", client.get("/api/cart", headers=hdrs)),
                    ("POST /api/cart/items", client.post("/api/cart/items", headers=hdrs, json={"dish_id": "D0001"})),
                    ("PATCH /api/cart/items/D0001", client.patch("/api/cart/items/D0001", headers=hdrs, json={"quantity": 2})),
                    ("DELETE /api/cart/items/D0001", client.delete("/api/cart/items/D0001", headers=hdrs)),
                    ("DELETE /api/cart", client.delete("/api/cart", headers=hdrs)),
                )
                for op_name, resp in calls:
                    self.assertEqual(resp.status_code, 401, f"{label} {op_name}: {resp.text}")
                    self.assertEqual(resp.json()["error"]["code"], "UNAUTHENTICATED")
                    self.assertEqual(resp.headers.get("www-authenticate"), "Bearer")
                    self.assertNotIn(SYNTHETIC_JWT_SECRET, resp.text)
                    self.assertNotIn("Traceback", resp.text)
                    if "Authorization" in hdrs:
                        tok_val = hdrs["Authorization"].split(" ", 1)[-1]
                        if len(tok_val) > 10:
                            self.assertNotIn(tok_val, resp.text)
                    if label == "ghost_user":
                        ghost_results.append((op_name, resp.status_code, resp.json()["error"]["code"]))
        print(f"F-01 ghost_user results: {ghost_results}")

    def test_02_normal_lifecycle_and_response_contracts(self) -> None:
        with patch("app.services.availability.datetime", _fixed_datetime_class(_OPEN_DAY_IST)):
            with TestClient(self.app) as client:
                uid, hdr = self._register_and_login(client, "cart_life_user", budget=5000)

                # Empty GET returns version 0 and creates no DB row
                r0 = client.get("/api/cart", headers=hdr)
                self.assertEqual(r0.status_code, 200, r0.text)
                self.assertEqual(
                    r0.json(),
                    {"restaurant": None, "items": [], "subtotal": 0, "warnings": [], "version": 0},
                )
                self._assert_cart_shape(r0.json())
                self.assertEqual(asyncio.run(self._snapshot_cart_db(uid))["carts"], [])

                # First POST returns 201 with default quantity=1, confirm_switch=false
                r1 = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001"})
                self.assertEqual(r1.status_code, 201, r1.text)
                d1 = r1.json()
                self._assert_cart_shape(d1)
                self.assertEqual(d1["version"], 1)
                self.assertEqual(d1["restaurant"], {"id": "R001", "name": "Chaat Hub 1", "is_open": True})
                self.assertEqual(d1["subtotal"], 343)
                self.assertEqual(d1["items"][0]["quantity"], 1)

                # Duplicate POST is additive
                r2 = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001", "quantity": 2})
                self.assertEqual(r2.status_code, 201, r2.text)
                self.assertEqual(r2.json()["items"][0]["quantity"], 3)
                self.assertEqual(r2.json()["version"], 2)
                self.assertEqual(r2.json()["subtotal"], 1029)

                # Second dish from same restaurant
                r3 = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0013", "quantity": 1})
                self.assertEqual(r3.status_code, 201, r3.text)
                self.assertEqual([i["dish_id"] for i in r3.json()["items"]], ["D0001", "D0013"])
                self.assertEqual(r3.json()["version"], 3)

                # GET persisted contents
                rg = client.get("/api/cart", headers=hdr)
                self.assertEqual(rg.status_code, 200)
                self._assert_cart_shape(rg.json())
                self.assertEqual(rg.json(), r3.json())

                # PATCH replaces quantity; identical quantity preserves version
                rp_noop = client.patch("/api/cart/items/D0013", headers=hdr, json={"quantity": 1})
                self.assertEqual(rp_noop.status_code, 200)
                self.assertEqual(rp_noop.json()["version"], 3)

                rp = client.patch("/api/cart/items/D0001", headers=hdr, json={"quantity": 2})
                self.assertEqual(rp.status_code, 200)
                self.assertEqual(rp.json()["version"], 4)
                self.assertEqual(rp.json()["items"][0]["quantity"], 2)
                self.assertEqual(rp.json()["subtotal"], 2 * 343 + 286)

                # PATCH quantity 0 removes item
                rz = client.patch("/api/cart/items/D0013", headers=hdr, json={"quantity": 0})
                self.assertEqual(rz.status_code, 200)
                self.assertEqual([i["dish_id"] for i in rz.json()["items"]], ["D0001"])
                self.assertEqual(rz.json()["version"], 5)

                # DELETE final item returns empty 204 and resets restaurant_id to NULL
                rd_item = client.delete("/api/cart/items/D0001", headers=hdr)
                self.assertEqual(rd_item.status_code, 204)
                self.assertEqual(rd_item.content, b"")
                snap = asyncio.run(self._snapshot_cart_db(uid))
                self.assertEqual(len(snap["carts"]), 1)  # type: ignore[arg-type]
                self.assertIsNone(snap["carts"][0]["restaurant_id"])  # type: ignore[index]
                self.assertEqual(snap["carts"][0]["version"], 6)  # type: ignore[index]

                # Add again then DELETE /api/cart returns empty 204; repeat clear is idempotent
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001"}).status_code,
                    201,
                )
                rc1 = client.delete("/api/cart", headers=hdr)
                self.assertEqual(rc1.status_code, 204)
                self.assertEqual(rc1.content, b"")
                self.assertEqual(asyncio.run(self._snapshot_cart_db(uid))["carts"][0]["version"], 8)  # type: ignore[index]
                rc2 = client.delete("/api/cart", headers=hdr)
                self.assertEqual(rc2.status_code, 204)
                self.assertEqual(rc2.content, b"")
                self.assertEqual(asyncio.run(self._snapshot_cart_db(uid))["carts"][0]["version"], 8)  # type: ignore[index]

    def test_03_ownership_isolation(self) -> None:
        with patch("app.services.availability.datetime", _fixed_datetime_class(_OPEN_DAY_IST)):
            with TestClient(self.app) as client:
                ua, hdr_a = self._register_and_login(client, "cart_owner_a")
                ub, hdr_b = self._register_and_login(client, "cart_owner_b")

                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr_a, json={"dish_id": "D0001", "quantity": 1}).status_code,
                    201,
                )
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr_b, json={"dish_id": "D0027", "quantity": 2}).status_code,
                    201,
                )
                # User A cannot modify or remove User B's D0027
                self.assertEqual(
                    client.patch("/api/cart/items/D0027", headers=hdr_a, json={"quantity": 5}).status_code,
                    404,
                )
                self.assertEqual(
                    client.delete("/api/cart/items/D0027", headers=hdr_a).status_code,
                    404,
                )
                # Clearing User A leaves User B untouched
                self.assertEqual(client.delete("/api/cart", headers=hdr_a).status_code, 204)
                b_cart = client.get("/api/cart", headers=hdr_b).json()
                self.assertEqual(b_cart["restaurant"]["id"], "R002")
                self.assertEqual([(i["dish_id"], i["quantity"]) for i in b_cart["items"]], [("D0027", 2)])

                # Same dish ID D0027 in both users' carts stays isolated
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr_a, json={"dish_id": "D0027", "quantity": 1}).status_code,
                    201,
                )
                self.assertEqual(client.get("/api/cart", headers=hdr_a).json()["items"][0]["quantity"], 1)
                self.assertEqual(client.get("/api/cart", headers=hdr_b).json()["items"][0]["quantity"], 2)

                # Client-supplied user_id / cart_id rejected
                for bad in ({"dish_id": "D0001", "user_id": ub}, {"dish_id": "D0001", "cart_id": str(uuid4())}):
                    resp = client.post("/api/cart/items", headers=hdr_a, json=bad)
                    self.assertEqual(resp.status_code, 422)
                    self.assertEqual(resp.json()["error"]["code"], "VALIDATION")

                self.assertEqual(asyncio.run(self._snapshot_cart_db(ua))["items"], [("D0027", 1, 341)])
                self.assertEqual(asyncio.run(self._snapshot_cart_db(ub))["items"], [("D0027", 2, 341)])

    def test_04_dietary_and_allergen_safety(self) -> None:
        with patch("app.services.availability.datetime", _fixed_datetime_class(_OPEN_DAY_IST)):
            with TestClient(self.app) as client:
                _, hdr_veg = self._register_and_login(client, "diet_veg_u", diet="veg", allergens=["peanut"])
                _, hdr_jain = self._register_and_login(client, "diet_jain_u", diet="jain")
                _, hdr_egg = self._register_and_login(client, "diet_egg_u", diet="egg", allergens=["egg"])
                _, hdr_multi = self._register_and_login(client, "diet_multi_u", diet="nonveg", allergens=["peanut", "gluten"])

                for hdr, did, expected_code in (
                    (hdr_veg, "D0002", "DIET_VIOLATION"),
                    (hdr_jain, "D0001", "DIET_VIOLATION"),
                    (hdr_egg, "D0002", "DIET_VIOLATION"),
                    (hdr_veg, "D0010", "ALLERGEN_VIOLATION"),
                    (hdr_egg, "D9941", "ALLERGEN_VIOLATION"),
                ):
                    resp = client.post("/api/cart/items", headers=hdr, json={"dish_id": did})
                    self.assertEqual(resp.status_code, 422, f"{did}: {resp.text}")
                    self.assertEqual(resp.json()["error"]["code"], expected_code)

                rmulti = client.post("/api/cart/items", headers=hdr_multi, json={"dish_id": "D9942"})
                self.assertEqual(rmulti.status_code, 422)
                self.assertEqual(rmulti.json()["error"]["details"]["allergen"], "gluten")
                self.assertEqual(rmulti.json()["error"]["details"]["allergens"], ["gluten", "peanut"])

                # Add clean veg D0001 then tighten profile to jain -> live violation, positive PATCH blocked, removal allowed
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr_veg, json={"dish_id": "D0001"}).status_code,
                    201,
                )
                self.assertEqual(client.patch("/api/me", headers=hdr_veg, json={"diet": "jain"}).status_code, 200)
                live = client.get("/api/cart", headers=hdr_veg).json()
                self.assertEqual([v["code"] for v in live["items"][0]["violations"]], ["DIET_VIOLATION"])
                self.assertEqual(
                    client.patch("/api/cart/items/D0001", headers=hdr_veg, json={"quantity": 2}).status_code,
                    422,
                )
                self.assertEqual(client.delete("/api/cart/items/D0001", headers=hdr_veg).status_code, 204)

    def test_05_restaurant_availability_ist(self) -> None:
        with TestClient(self.app) as client:
            _, hdr = self._register_and_login(client, "avail_cart_u")

            with patch("app.services.availability.datetime", _fixed_datetime_class(_OPEN_DAY_IST)):
                r_closed = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0305"})
                self.assertEqual(r_closed.status_code, 409)
                self.assertEqual(r_closed.json()["error"]["code"], "RESTAURANT_CLOSED")

            with patch("app.services.availability.datetime", _fixed_datetime_class(_EARLY_MORNING_IST)):
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001"}).status_code,
                    409,
                )

            with patch("app.services.availability.datetime", _fixed_datetime_class(_OVERNIGHT_LATE_IST)):
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0226"}).status_code,
                    201,
                )
            with patch("app.services.availability.datetime", _fixed_datetime_class(_OVERNIGHT_EARLY_IST)):
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0226"}).status_code,
                    201,
                )
            with patch("app.services.availability.datetime", _fixed_datetime_class(_OVERNIGHT_CLOSED_IST)):
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0226"}).status_code,
                    409,
                )
                self.assertFalse(client.get("/api/cart", headers=hdr).json()["restaurant"]["is_open"])
                self.assertEqual(
                    client.patch("/api/cart/items/D0226", headers=hdr, json={"quantity": 3}).status_code,
                    409,
                )
                self.assertEqual(client.delete("/api/cart/items/D0226", headers=hdr).status_code, 204)

    def test_06_restaurant_switching_and_rollback(self) -> None:
        with patch("app.services.availability.datetime", _fixed_datetime_class(_OPEN_DAY_IST)):
            with TestClient(self.app) as client:
                uid, hdr = self._register_and_login(client, "switch_http_u", diet="veg", allergens=["peanut"])
                r1 = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001", "quantity": 1})
                self.assertEqual(r1.status_code, 201)
                snap0 = asyncio.run(self._snapshot_cart_db(uid))
                pend_id = asyncio.run(
                    self._insert_pending_confirmation(uid, snap0["carts"][0]["id"], 1, "R001")  # type: ignore[index]
                )

                # Unconfirmed switch rejected 409 + fresh independent DB readback (F-02)
                r_mis = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0027", "confirm_switch": False})
                self.assertEqual(r_mis.status_code, 409)
                self.assertEqual(r_mis.json()["error"]["code"], "CART_RESTAURANT_MISMATCH")
                mis_snap = asyncio.run(self._snapshot_cart_db(uid))
                self.assertEqual(len(mis_snap["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(mis_snap["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                self.assertEqual(mis_snap["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]
                self.assertEqual(mis_snap["carts"][0]["version"], 1)  # type: ignore[index]
                self.assertEqual(mis_snap["items"], [("D0001", 1, 343)])
                self.assertEqual(mis_snap["confirmations"][pend_id], ConfirmationStatusEnum.PENDING)  # type: ignore[index]

                # Confirmed switch to closed / diet-invalid (D0026 at R002) / allergen-invalid (D0031 at R002) rolls back
                for did, status_code, err_code in (
                    ("D0305", 409, "RESTAURANT_CLOSED"),
                    ("D0026", 422, "DIET_VIOLATION"),
                    ("D0031", 422, "ALLERGEN_VIOLATION"),
                ):
                    rb = client.post(
                        "/api/cart/items",
                        headers=hdr,
                        json={"dish_id": did, "confirm_switch": True},
                    )
                    self.assertEqual(rb.status_code, status_code, rb.text)
                    self.assertEqual(rb.json()["error"]["code"], err_code)
                    snap = asyncio.run(self._snapshot_cart_db(uid))
                    self.assertEqual(len(snap["carts"]), 1)  # type: ignore[arg-type]
                    self.assertEqual(snap["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                    self.assertEqual(snap["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]
                    self.assertEqual(snap["carts"][0]["version"], 1)  # type: ignore[index]
                    self.assertEqual(snap["items"], [("D0001", 1, 343)])
                    self.assertEqual(snap["confirmations"][pend_id], ConfirmationStatusEnum.PENDING)  # type: ignore[index]

                # Valid confirmed switch succeeds atomically + fresh DB readback matches HTTP response (F-02)
                r_ok = client.post(
                    "/api/cart/items",
                    headers=hdr,
                    json={"dish_id": "D0027", "quantity": 1, "confirm_switch": True},
                )
                self.assertEqual(r_ok.status_code, 201, r_ok.text)
                ok_body = r_ok.json()
                self._assert_cart_shape(ok_body)
                self.assertEqual(ok_body["restaurant"]["id"], "R002")
                self.assertEqual(ok_body["version"], 2)
                self.assertEqual(
                    [(i["dish_id"], i["quantity"], i["unit_price"]) for i in ok_body["items"]],
                    [("D0027", 1, 341)],
                )
                self.assertEqual(ok_body["subtotal"], 341)
                snap_after = asyncio.run(self._snapshot_cart_db(uid))
                self.assertEqual(len(snap_after["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(snap_after["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                self.assertEqual(snap_after["carts"][0]["restaurant_id"], "R002")  # type: ignore[index]
                self.assertEqual(snap_after["carts"][0]["version"], 2)  # type: ignore[index]
                self.assertEqual(snap_after["items"], [("D0027", 1, 341)])
                self.assertEqual(snap_after["confirmations"][pend_id], ConfirmationStatusEnum.EXPIRED)  # type: ignore[index]
                self.assertEqual(ok_body["restaurant"]["id"], snap_after["carts"][0]["restaurant_id"])  # type: ignore[index]
                self.assertEqual(ok_body["version"], snap_after["carts"][0]["version"])  # type: ignore[index]
                self.assertEqual(
                    [(i["dish_id"], i["quantity"], i["unit_price"]) for i in ok_body["items"]],
                    snap_after["items"],
                )

    def test_07_budget_and_price_integrity(self) -> None:
        with patch("app.services.availability.datetime", _fixed_datetime_class(_OPEN_DAY_IST)):
            with TestClient(self.app) as client:
                _, hdr = self._register_and_login(client, "budget_http_u", budget=300)

                # Profile budget fallback (300 < 343) emits soft BUDGET_WARNING
                r1 = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001"})
                self.assertEqual(r1.status_code, 201)
                self.assertEqual([w["code"] for w in r1.json()["warnings"]], ["BUDGET_WARNING"])

                # Exact equality (budget=343) and looser override (budget=500) clear warning
                for b_ok in (343, 500):
                    r_eq = client.patch("/api/cart/items/D0001", headers=hdr, json={"quantity": 1})
                    self.assertEqual(r_eq.status_code, 200)
                    r_ovr = client.post(
                        "/api/cart/items",
                        headers=hdr,
                        json={"dish_id": "D0001", "quantity": 1, "budget": b_ok * 2 if b_ok == 343 else 1000},
                    )
                    self.assertEqual(r_ovr.status_code, 201)
                    self.assertEqual(r_ovr.json()["warnings"], [])
                    # Reset to qty 1 for next check
                    self.assertEqual(
                        client.patch("/api/cart/items/D0001", headers=hdr, json={"quantity": 1}).status_code,
                        200,
                    )

                # Client price manipulation rejected
                for bad in (
                    {"dish_id": "D0001", "price": 1},
                    {"dish_id": "D0001", "unit_price": 1},
                    {"dish_id": "D0001", "unit_price_snapshot": 1},
                    {"dish_id": "D0001", "subtotal": 1},
                ):
                    self.assertEqual(client.post("/api/cart/items", headers=hdr, json=bad).status_code, 422)

                # Snapshot preservation after live dish price update on synthetic D9940
                self.assertEqual(client.delete("/api/cart", headers=hdr).status_code, 204)
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D9940", "quantity": 1}).status_code,
                    201,
                )

                async def _set_price(price: int) -> None:
                    eng = create_async_engine(self.test_url)
                    try:
                        async with eng.begin() as conn:
                            await _verify_connected_test_db(conn)
                            await conn.execute(update(Dish).where(Dish.id == "D9940").values(price=price))
                    finally:
                        await eng.dispose()

                try:
                    asyncio.run(_set_price(999))
                    r_dup = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D9940", "quantity": 1})
                    self.assertEqual(r_dup.status_code, 201)
                    self.assertEqual(r_dup.json()["items"][0]["unit_price"], 150)
                    self.assertEqual(r_dup.json()["subtotal"], 300)
                    r_pat = client.patch("/api/cart/items/D9940", headers=hdr, json={"quantity": 3})
                    self.assertEqual(r_pat.status_code, 200)
                    self.assertEqual(r_pat.json()["items"][0]["unit_price"], 150)
                    self.assertEqual(r_pat.json()["subtotal"], 450)
                finally:
                    asyncio.run(_set_price(150))

    def test_08_strict_validation_and_query_param_rejection(self) -> None:
        with patch("app.services.availability.datetime", _fixed_datetime_class(_OPEN_DAY_IST)):
            with TestClient(self.app) as client:
                uid, hdr = self._register_and_login(client, "valid_http_u")

                # Unsupported query parameters rejected across all 5 endpoints without reflecting name/value
                secret_param = "SyntheticParamSecret99"
                secret_val = "SyntheticValSecret88"
                for resp in (
                    client.get(f"/api/cart?{secret_param}={secret_val}", headers=hdr),
                    client.get("/api/cart?budget=100", headers=hdr),
                    client.post(f"/api/cart/items?{secret_param}={secret_val}", headers=hdr, json={"dish_id": "D0001"}),
                    client.patch(f"/api/cart/items/D0001?budget=100", headers=hdr, json={"quantity": 1}),
                    client.delete(f"/api/cart/items/D0001?now=2026-06-15T19:30:00Z", headers=hdr),
                    client.delete(f"/api/cart?user_id={uuid4()}", headers=hdr),
                ):
                    self.assertEqual(resp.status_code, 422, resp.text)
                    self.assertEqual(resp.json()["error"]["code"], "VALIDATION")
                    self.assertNotIn(secret_param, resp.text)
                    self.assertNotIn(secret_val, resp.text)

                # Invalid POST bodies (types, bounds, extras, NUL)
                for bad_body in (
                    {"dish_id": "D0001", "quantity": True},
                    {"dish_id": "D0001", "quantity": False},
                    {"dish_id": "D0001", "quantity": 0},
                    {"dish_id": "D0001", "quantity": -1},
                    {"dish_id": "D0001", "quantity": 51},
                    {"dish_id": "D0001", "quantity": 2.0},
                    {"dish_id": "D0001", "quantity": "2"},
                    {"dish_id": "D0001", "quantity": None},
                    {"dish_id": "D0001", "budget": 0},
                    {"dish_id": "D0001", "budget": -1},
                    {"dish_id": "D0001", "budget": True},
                    {"dish_id": "D0001", "budget": "300"},
                    {"dish_id": "D0001", "budget": 300.0},
                    {"dish_id": "D0001", "budget": 2147483648},
                    {"dish_id": "D0001", "confirm_switch": "true"},
                    {"dish_id": "D0001", "confirm_switch": 1},
                    {"dish_id": "D0001", "confirm_switch": None},
                    {"dish_id": "D001"},
                    {"dish_id": "D0001\x00"},
                    {"dish_id": "D0001", "version": 99},
                    {"dish_id": "D0001", "warnings": []},
                    {"dish_id": "D0001", "violations": []},
                    {"dish_id": "D0001", "now": "2026-06-15T19:30:00Z"},
                    {"dish_id": "D0001", "authorization": "Bearer override"},
                    {"dish_id": "D0001", "restaurant_id": "R001"},
                ):
                    resp = client.post("/api/cart/items", headers=hdr, json=bad_body)
                    self.assertEqual(resp.status_code, 422, f"{bad_body}: {resp.text}")
                    self.assertEqual(resp.json()["error"]["code"], "VALIDATION")

                # Invalid PATCH bodies against an existing valid item + PENDING confirmation (F-04)
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001", "quantity": 1}).status_code,
                    201,
                )
                pre_patch_snap = asyncio.run(self._snapshot_cart_db(uid))
                patch_pend_id = asyncio.run(
                    self._insert_pending_confirmation(uid, pre_patch_snap["carts"][0]["id"], 1, "R001")  # type: ignore[index]
                )
                for bad_patch in (
                    {"quantity": True},
                    {"quantity": False},
                    {"quantity": -1},
                    {"quantity": 51},
                    {"quantity": 2.0},
                    {"quantity": 2.5},
                    {"quantity": "2"},
                    {"quantity": None},
                    [],
                    {},
                    {"price": 1},
                    {"quantity": 2, "extra": 1},
                    {"quantity": 2, "unit_price": 1},
                ):
                    rp = client.patch("/api/cart/items/D0001", headers=hdr, json=bad_patch)
                    self.assertEqual(rp.status_code, 422, f"{bad_patch!r}: {rp.text}")
                    body = rp.json()
                    self.assertEqual(set(body.keys()), {"error"})
                    self.assertEqual(set(body["error"].keys()), {"code", "message", "details"})
                    self.assertEqual(body["error"]["code"], "VALIDATION")
                    self.assertNotIn("Traceback", rp.text)
                    self.assertNotIn("SELECT", rp.text)

                after_bad_patch = asyncio.run(self._snapshot_cart_db(uid))
                self.assertEqual(len(after_bad_patch["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(after_bad_patch["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]
                self.assertEqual(after_bad_patch["carts"][0]["version"], 1)  # type: ignore[index]
                self.assertEqual(after_bad_patch["items"], [("D0001", 1, 343)])
                self.assertEqual(after_bad_patch["confirmations"][patch_pend_id], ConfirmationStatusEnum.PENDING)  # type: ignore[index]

                # Encoded NUL path delivery verified to reach application handler (F-04)
                from app.api.routes import cart as cart_route_mod

                delivered_nul: list[tuple[str, str]] = []
                orig_update = cart_route_mod.update_cart_item
                orig_remove = cart_route_mod.remove_cart_item

                async def _spy_update(session, user_id, dish_id, payload, **kwargs):
                    delivered_nul.append(("PATCH", dish_id))
                    return await orig_update(session, user_id, dish_id, payload, **kwargs)

                async def _spy_remove(session, user_id, dish_id):
                    delivered_nul.append(("DELETE", dish_id))
                    return await orig_remove(session, user_id, dish_id)

                with (
                    patch.object(cart_route_mod, "update_cart_item", side_effect=_spy_update),
                    patch.object(cart_route_mod, "remove_cart_item", side_effect=_spy_remove),
                ):
                    r_nul_patch = client.patch(
                        "/api/cart/items/D0001%00", headers=hdr, json={"quantity": 1}
                    )
                    r_nul_del = client.delete("/api/cart/items/D0001%00", headers=hdr)

                self.assertEqual(
                    delivered_nul,
                    [("PATCH", "D0001\x00"), ("DELETE", "D0001\x00")],
                )
                for label, resp in (("PATCH %00", r_nul_patch), ("DELETE %00", r_nul_del)):
                    self.assertEqual(resp.status_code, 404, f"{label}: {resp.text}")
                    self.assertEqual(resp.json()["error"]["code"], "DISH_NOT_FOUND")
                    self.assertNotIn("Traceback", resp.text)
                    self.assertNotIn("SELECT", resp.text)
                print(f"F-04 encoded NUL delivered={delivered_nul!r} statuses={[r_nul_patch.status_code, r_nul_del.status_code]}")

                # Valid PATCH quantity=0 still removes item and expires PENDING confirmation
                r_zero = client.patch("/api/cart/items/D0001", headers=hdr, json={"quantity": 0})
                self.assertEqual(r_zero.status_code, 200)
                self.assertEqual(r_zero.json()["items"], [])
                self.assertEqual(r_zero.json()["version"], 2)
                after_zero = asyncio.run(self._snapshot_cart_db(uid))
                self.assertIsNone(after_zero["carts"][0]["restaurant_id"])  # type: ignore[index]
                self.assertEqual(after_zero["confirmations"][patch_pend_id], ConfirmationStatusEnum.EXPIRED)  # type: ignore[index]

                # Combined quantity overflow (>50) -> 422 QUANTITY_LIMIT
                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001", "quantity": 45}).status_code,
                    201,
                )
                r_ov = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001", "quantity": 6})
                self.assertEqual(r_ov.status_code, 422)
                self.assertEqual(r_ov.json()["error"]["code"], "QUANTITY_LIMIT")

                # Unknown and malformed path dish IDs -> 404 DISH_NOT_FOUND
                for bad_id in ("D9999", "not-a-dish"):
                    self.assertEqual(
                        client.patch(f"/api/cart/items/{bad_id}", headers=hdr, json={"quantity": 1}).status_code,
                        404,
                    )
                    self.assertEqual(
                        client.patch(f"/api/cart/items/{bad_id}", headers=hdr, json={"quantity": 1}).json()["error"]["code"],
                        "DISH_NOT_FOUND",
                    )
                    self.assertEqual(
                        client.delete(f"/api/cart/items/{bad_id}", headers=hdr).status_code,
                        404,
                    )

                self.assertEqual(
                    client.post("/api/cart/items", headers=hdr, json={"dish_id": "D9999"}).status_code,
                    404,
                )

    def test_09_error_handling_and_redaction(self) -> None:
        with TestClient(self.app, raise_server_exceptions=False) as client:
            _, hdr = self._register_and_login(client, "err_http_u")

            driver_exc = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("connection lost")
            driver_exc.__cause__ = asyncpg.ConnectionDoesNotExistError("connection lost")
            shared_dbapi = DBAPIError("SELECT 1", {}, driver_exc)
            shared_dbapi.__cause__ = driver_exc

            try:
                for conn_exc in (
                    socket.gaierror(-2, "dns fail"),
                    OperationalError("SELECT 1", {}, socket.gaierror(-2, "dns fail")),
                    shared_dbapi,
                ):
                    self.app.dependency_overrides[get_db] = _make_failing_db_override(conn_exc)
                    r503 = client.get("/api/cart", headers=hdr)
                    self.assertEqual(r503.status_code, 503, r503.text)
                    self.assertEqual(r503.json()["error"]["code"], "DATABASE_UNAVAILABLE")
                    self.assertNotIn("Traceback", r503.text)
                    self.assertNotIn("SELECT 1", r503.text)

                for internal_exc in (
                    ProgrammingError("SELECT secret_col", {}, Exception("bad sql")),
                    IntegrityError("INSERT secret_tbl", {}, Exception("unique err")),
                ):
                    self.app.dependency_overrides[get_db] = _make_failing_db_override(internal_exc)
                    r500 = client.get("/api/cart", headers=hdr)
                    self.assertEqual(r500.status_code, 500, r500.text)
                    self.assertEqual(r500.json()["error"]["code"], "INTERNAL_ERROR")
                    self.assertNotIn("secret_col", r500.text)
                    self.assertNotIn("secret_tbl", r500.text)
                    self.assertNotIn("Traceback", r500.text)
            finally:
                self.app.dependency_overrides.clear()

    def test_10_http_concurrency_and_openapi_contract(self) -> None:
        # 1. Dependency ownership & OpenAPI contract (11 paths / 14 operations)
        cart_routes = [r for r in cart_router.routes if isinstance(r, APIRoute)]
        self.assertEqual(len(cart_routes), 5)
        for route in cart_routes:
            dep_calls = {d.call for d in route.dependant.dependencies}
            self.assertIn(get_current_user_id, dep_calls, route.path)
            self.assertIn(get_db, dep_calls, route.path)
            self.assertNotIn(get_current_user, dep_calls, route.path)

        schema = self.app.openapi()
        paths = schema["paths"]
        self.assertEqual(len(paths), 18)
        ops = sorted(
            f"{m.upper()} {p}"
            for p, item in paths.items()
            for m in item.keys()
            if m.lower() in {"get", "post", "patch", "put", "delete"}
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
        for path, method, expected_status in (
            ("/api/cart", "get", "200"),
            ("/api/cart/items", "post", "201"),
            ("/api/cart/items/{dish_id}", "patch", "200"),
            ("/api/cart/items/{dish_id}", "delete", "204"),
            ("/api/cart", "delete", "204"),
        ):
            op = paths[path][method]
            self.assertTrue(any("HTTPBearer" in entry for entry in op.get("security", [])))
            self.assertIn(expected_status, op["responses"])
            query_params = [p for p in op.get("parameters", []) if p.get("in") == "query"]
            self.assertEqual(query_params, [], f"Unexpected query params on {method} {path}")

        # 2. HTTP-level concurrency (same-dish additive & cross-restaurant mismatch)
        with TestClient(self.app) as client:
            u_same, hdr_same = self._register_and_login(client, "conc_same_http")
            u_diff, hdr_diff = self._register_and_login(client, "conc_diff_http")

        async def _run_http_concurrency() -> None:
            eng = create_async_engine(self.test_url, pool_size=8, max_overflow=8)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

            async def _test_db():
                async with sf() as session:
                    yield session

            self.app.dependency_overrides[get_db] = _test_db
            try:
                transport = httpx.ASGITransport(app=self.app)
                with patch("app.services.availability.datetime", _fixed_datetime_class(_OPEN_DAY_IST)):
                    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                        # Same-dish concurrent additions: initial 1 + concurrent (+2, +3) = 6, v3 (F-03)
                        init = await ac.post("/api/cart/items", headers=hdr_same, json={"dish_id": "D0001", "quantity": 1})
                        self.assertEqual(init.status_code, 201)
                        b_same = asyncio.Barrier(2)

                        async def _post_same(qty: int):
                            await b_same.wait()
                            return await ac.post(
                                "/api/cart/items",
                                headers=hdr_same,
                                json={"dish_id": "D0001", "quantity": qty},
                            )

                        ts1 = asyncio.create_task(_post_same(2))
                        ts2 = asyncio.create_task(_post_same(3))
                        try:
                            rs1, rs2 = await asyncio.wait_for(
                                asyncio.gather(ts1, ts2), timeout=10.0
                            )
                        finally:
                            unfinished = [t for t in (ts1, ts2) if not t.done()]
                            for t in unfinished:
                                t.cancel()
                            if unfinished:
                                await asyncio.gather(*unfinished, return_exceptions=True)

                        self.assertEqual(rs1.status_code, 201)
                        self.assertEqual(rs2.status_code, 201)
                        body_p2, body_p3 = rs1.json(), rs2.json()
                        self.assertEqual(sorted([body_p2["version"], body_p3["version"]]), [2, 3])
                        if body_p2["version"] == 2:
                            first_same, second_same, first_qty = body_p2, body_p3, 3
                        else:
                            first_same, second_same, first_qty = body_p3, body_p2, 4
                        self.assertEqual(first_same["restaurant"]["id"], "R001")
                        self.assertEqual(
                            [(i["dish_id"], i["quantity"], i["unit_price"]) for i in first_same["items"]],
                            [("D0001", first_qty, 343)],
                        )
                        self.assertEqual(first_same["subtotal"], first_qty * 343)
                        self.assertEqual(second_same["restaurant"]["id"], "R001")
                        self.assertEqual(
                            [(i["dish_id"], i["quantity"], i["unit_price"]) for i in second_same["items"]],
                            [("D0001", 6, 343)],
                        )
                        self.assertEqual(second_same["subtotal"], 2058)

                        # Cross-restaurant concurrent additions (confirm_switch=False) (F-03)
                        b_diff = asyncio.Barrier(2)

                        async def _post_diff(did: str):
                            await b_diff.wait()
                            return await ac.post(
                                "/api/cart/items",
                                headers=hdr_diff,
                                json={"dish_id": did, "quantity": 1},
                            )

                        td1 = asyncio.create_task(_post_diff("D0001"))
                        td2 = asyncio.create_task(_post_diff("D0027"))
                        try:
                            rd1, rd2 = await asyncio.wait_for(
                                asyncio.gather(td1, td2), timeout=10.0
                            )
                        finally:
                            unfinished = [t for t in (td1, td2) if not t.done()]
                            for t in unfinished:
                                t.cancel()
                            if unfinished:
                                await asyncio.gather(*unfinished, return_exceptions=True)

                        statuses = sorted([rd1.status_code, rd2.status_code])
                        self.assertEqual(statuses, [201, 409])
                        if rd1.status_code == 201:
                            winner_body = rd1.json()
                            self.assertEqual(rd2.json()["error"]["code"], "CART_RESTAURANT_MISMATCH")
                            expected_diff = ("R001", [("D0001", 1, 343)], 343)
                        else:
                            winner_body = rd2.json()
                            self.assertEqual(rd1.json()["error"]["code"], "CART_RESTAURANT_MISMATCH")
                            expected_diff = ("R002", [("D0027", 1, 341)], 341)
                        self._assert_cart_shape(winner_body)
                        self.assertEqual(winner_body["restaurant"]["id"], expected_diff[0])
                        self.assertEqual(winner_body["version"], 1)
                        self.assertEqual(winner_body["subtotal"], expected_diff[2])
                        self.assertEqual(
                            [(i["dish_id"], i["quantity"], i["unit_price"]) for i in winner_body["items"]],
                            expected_diff[1],
                        )

                # Fresh-session DB verification
                same_snap = await self._snapshot_cart_db(u_same)
                self.assertEqual(len(same_snap["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(same_snap["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                self.assertEqual(same_snap["carts"][0]["restaurant_id"], "R001")  # type: ignore[index]
                self.assertEqual(same_snap["carts"][0]["version"], 3)  # type: ignore[index]
                self.assertEqual(same_snap["items"], [("D0001", 6, 343)])

                diff_snap = await self._snapshot_cart_db(u_diff)
                self.assertEqual(len(diff_snap["carts"]), 1)  # type: ignore[arg-type]
                self.assertEqual(diff_snap["carts"][0]["status"], "ACTIVE")  # type: ignore[index]
                self.assertEqual(diff_snap["carts"][0]["restaurant_id"], expected_diff[0])  # type: ignore[index]
                self.assertEqual(diff_snap["carts"][0]["version"], 1)  # type: ignore[index]
                self.assertEqual(diff_snap["items"], expected_diff[1])
                print(
                    f"F-03 HTTP concurrency: same=(v2_qty={first_qty},v3_qty=6,subtotal=2058) "
                    f"diff_winner=({expected_diff[0]},{expected_diff[1][0][0]},subtotal={expected_diff[2]})"
                )
            finally:
                self.app.dependency_overrides.clear()
                await eng.dispose()

        asyncio.run(_run_http_concurrency())


if __name__ == "__main__":
    unittest.main()
