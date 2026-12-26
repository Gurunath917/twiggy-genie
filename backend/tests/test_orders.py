import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import httpx
import jwt
from sqlalchemy import delete, exists, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
RAW_DATASET_DIR = PROJECT_ROOT / "data" / "raw" / "twiggy_genie_v1"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.api.deps import get_current_user, get_current_user_id  # noqa: E402
from app.api.routes.orders import router as orders_router  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.rate_limit import auth_rate_limiter  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    Allergen,
    Cart,
    CartItem,
    ConfirmationStatusEnum,
    Dish,
    DishAllergen,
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
from app.services.order_service import transition_order_status  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

SYNTHETIC_JWT_SECRET = "synthetic-m4-part-d-orders-jwt-secret-key-at-least-32chars"


async def _verify_connected_test_db(conn_or_session) -> None:
    db_name = (await conn_or_session.execute(text("SELECT current_database()"))).scalar_one()
    if db_name != APPROVED_TEST_DB:
        raise RuntimeError(
            f"Unsafe target database: {db_name!r}; expected {APPROVED_TEST_DB!r}."
        )


async def _cleanup_tasks(*tasks: asyncio.Task[object]) -> None:
    unfinished = [t for t in tasks if not t.done()]
    for task in unfinished:
        task.cancel()
    if unfinished:
        await asyncio.gather(*unfinished, return_exceptions=True)


class TestOrderRestEndpoints(unittest.TestCase):
    """M4 Part D authenticated HTTP order lifecycle, validation, and concurrency tests."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_env = {
            key: os.environ.get(key)
            for key in (
                "DATABASE_URL",
                "JWT_SECRET",
                "JWT_ISSUER",
                "JWT_AUDIENCE",
                "JWT_EXPIRES_SECONDS",
            )
        }
        cls._seeded = False
        try:
            cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
            os.environ["DATABASE_URL"] = cls.test_url
            os.environ["JWT_SECRET"] = SYNTHETIC_JWT_SECRET
            os.environ["JWT_ISSUER"] = "twiggy-genie"
            os.environ["JWT_AUDIENCE"] = "twiggy-genie-api"
            os.environ["JWT_EXPIRES_SECONDS"] = "3600"
            get_settings.cache_clear()
            asyncio.run(db_session.reset_db_state_async())
            asyncio.run(cls._seed_disposable_db())
            cls.app = create_app()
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
            for key, prev_val in cls._prev_env.items():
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
                    # Disjoint 24x7 synthetic restaurant/dishes for time-independent HTTP tests
                    s.add(
                        Restaurant(
                            id="R960",
                            name="Synthetic HTTP Order Kitchen",
                            city="Bengaluru",
                            cuisine="South Indian",
                            description="Synthetic 24x7 restaurant for M4 Part D HTTP tests.",
                            rating=4.6,
                            price_band=2,
                            is_open=True,
                            open_hours="00:00-23:59",
                            lat=12.97,
                            lng=77.59,
                        )
                    )
                    s.add_all(
                        [
                            Dish(
                                id="D9960",
                                restaurant_id="R960",
                                name="HTTP Order Veg Dosa",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=False,
                                spice_level=1,
                                price=350,
                                prep_minutes=12,
                                rating=4.4,
                            ),
                            Dish(
                                id="D9961",
                                restaurant_id="R960",
                                name="HTTP Order Nonveg Peanut",
                                veg_type=VegTypeEnum.NONVEG,
                                jain_friendly=False,
                                spice_level=2,
                                price=450,
                                prep_minutes=15,
                                rating=4.2,
                            ),
                            Dish(
                                id="D9962",
                                restaurant_id="R960",
                                name="HTTP Order High Value Dish",
                                veg_type=VegTypeEnum.VEG,
                                jain_friendly=True,
                                spice_level=1,
                                price=2001,
                                prep_minutes=14,
                                rating=4.5,
                            ),
                        ]
                    )
                    await s.flush()
                    s.add(DishAllergen(dish_id="D9961", allergen_code="peanut"))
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

    def setUp(self) -> None:
        auth_rate_limiter.clear()

    def tearDown(self) -> None:
        auth_rate_limiter.clear()
        self.app.dependency_overrides.clear()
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

    def _register_and_login(
        self,
        client: TestClient,
        username: str,
        *,
        diet: str = "nonveg",
        allergens: list[str] | None = None,
        city: str = "Bengaluru",
        budget: int | None = 5000,
        address_line: str | None = "12 MG Road",
        lat: float | None = 12.97,
        lng: float | None = 77.59,
    ) -> tuple[str, dict[str, str]]:
        pw = "SyntheticOrderPass!123"
        reg = client.post(
            "/api/auth/register",
            json={
                "username": username,
                "password": pw,
                "diet": diet,
                "allergens": allergens or [],
                "city": city,
                "budget": budget,
            },
        )
        self.assertEqual(reg.status_code, 201, reg.text)
        uid = reg.json()["user"]["id"]
        auth_rate_limiter.clear()
        login = client.post(
            "/api/auth/login",
            json={"username": username, "password": pw},
        )
        self.assertEqual(login.status_code, 200, login.text)
        hdr = {"Authorization": f"Bearer {login.json()['token']}"}
        if address_line is not None or lat is not None or lng is not None:
            patch_res = client.patch(
                "/api/me",
                headers=hdr,
                json={"address_line": address_line, "lat": lat, "lng": lng},
            )
            self.assertEqual(patch_res.status_code, 200, patch_res.text)
        return uid, hdr

    async def _db_exec(self, fn):
        eng = create_async_engine(self.test_url)
        sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        try:
            return await fn(eng, sf)
        finally:
            await eng.dispose()

    def test_01_openapi_dependencies_and_route_reachability(self) -> None:
        order_routes = [r for r in orders_router.routes if isinstance(r, APIRoute)]
        self.assertEqual(len(order_routes), 6)
        for route in order_routes:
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
        self.assertEqual(len(ops), 22)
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

        pub_ops = [
            (m.upper(), p)
            for p, item in paths.items()
            for m, op in item.items()
            if m.lower() in {"get", "post", "patch", "put", "delete"} and not op.get("security")
        ]
        auth_ops = [
            (m.upper(), p)
            for p, item in paths.items()
            for m, op in item.items()
            if m.lower() in {"get", "post", "patch", "put", "delete"} and op.get("security")
        ]
        self.assertEqual(len(pub_ops), 5)
        self.assertEqual(len(auth_ops), 17)

        op_ids = [
            op["operationId"]
            for item in paths.values()
            for m, op in item.items()
            if m.lower() in {"get", "post", "patch", "put", "delete"}
        ]
        self.assertEqual(len(op_ids), len(set(op_ids)))

        for path, method, expected_status in (
            ("/api/orders/preview", "post", "200"),
            ("/api/orders/confirmations/{confirmation_id}/consent", "post", "200"),
            ("/api/orders", "post", "201"),
            ("/api/orders", "get", "200"),
            ("/api/orders/{id}", "get", "200"),
            ("/api/orders/{id}/cancel", "post", "200"),
        ):
            op = paths[path][method]
            self.assertTrue(any("HTTPBearer" in entry for entry in op.get("security", [])))
            self.assertIn(expected_status, op["responses"])
            query_params = [p for p in op.get("parameters", []) if p.get("in") == "query"]
            self.assertEqual(query_params, [], f"Unexpected query params on {method} {path}")
        self.assertNotIn("/api/orders/{id}/status", paths)

    def test_02_authentication_ownership_and_zero_leakage(self) -> None:
        expired_tok = jwt.encode(
            {
                "sub": str(uuid4()),
                "iss": "twiggy-genie",
                "aud": "twiggy-genie-api",
                "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
                "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
            },
            SYNTHETIC_JWT_SECRET,
            algorithm="HS256",
        )
        ghost_tok, _ = create_access_token(uuid4())

        with TestClient(self.app) as client:
            _, hdr_a = self._register_and_login(client, "ord_auth_a")
            _, hdr_b = self._register_and_login(client, "ord_auth_b")

            # Prepare order & confirmation for user A
            self.assertEqual(client.post("/api/cart/items", headers=hdr_a, json={"dish_id": "D9960", "quantity": 1}).status_code, 201)
            prev_a = client.post("/api/orders/preview", headers=hdr_a).json()
            cid_a = prev_a["confirmation_id"]
            c_a = client.post(
                f"/api/orders/confirmations/{cid_a}/consent",
                headers=hdr_a,
                json={"step": 1, "order_fingerprint": prev_a["order_fingerprint"], "total_amount": prev_a["total_amount"]},
            )
            self.assertEqual(c_a.status_code, 200, c_a.text)
            ord_a = client.post("/api/orders", headers=hdr_a, json={"confirmation_id": cid_a})
            self.assertEqual(ord_a.status_code, 201, ord_a.text)
            oid_a = ord_a.json()["order"]["id"]

            # Prepare second unconsented confirmation for user A
            self.assertEqual(client.post("/api/cart/items", headers=hdr_a, json={"dish_id": "D9960", "quantity": 1}).status_code, 201)
            prev_a2 = client.post("/api/orders/preview", headers=hdr_a).json()
            cid_a2 = prev_a2["confirmation_id"]

            endpoints = [
                ("POST", "/api/orders/preview", {}),
                ("POST", f"/api/orders/confirmations/{cid_a2}/consent", {"step": 1, "order_fingerprint": prev_a2["order_fingerprint"], "total_amount": prev_a2["total_amount"]}),
                ("POST", "/api/orders", {"confirmation_id": cid_a2}),
                ("GET", "/api/orders", None),
                ("GET", f"/api/orders/{oid_a}", None),
                ("POST", f"/api/orders/{oid_a}/cancel", {"reason": "test"}),
            ]
            for label, hdrs in (
                ("missing", {}),
                ("invalid", {"Authorization": "Bearer not-a-jwt"}),
                ("expired", {"Authorization": f"Bearer {expired_tok}"}),
                ("ghost", {"Authorization": f"Bearer {ghost_tok}"}),
            ):
                for method, url, body in endpoints:
                    res = client.request(method, url, headers=hdrs, json=body)
                    self.assertEqual(res.status_code, 401, f"{label} {method} {url}: {res.text}")
                    self.assertEqual(res.json()["error"]["code"], "UNAUTHENTICATED")
                    self.assertEqual(res.headers.get("www-authenticate"), "Bearer")
                    self.assertNotIn(SYNTHETIC_JWT_SECRET, res.text)
                    self.assertNotIn(ghost_tok, res.text)

            # Cross-user ownership enforcement (user B cannot consent, place, view, or cancel user A's records)
            r_cc = client.post(
                f"/api/orders/confirmations/{cid_a2}/consent",
                headers=hdr_b,
                json={"step": 1, "order_fingerprint": prev_a2["order_fingerprint"], "total_amount": prev_a2["total_amount"]},
            )
            self.assertEqual((r_cc.status_code, r_cc.json()["error"]["code"]), (409, "CONFIRMATION_INVALID"))

            r_cp = client.post("/api/orders", headers=hdr_b, json={"confirmation_id": cid_a2})
            self.assertEqual((r_cp.status_code, r_cp.json()["error"]["code"]), (409, "CONFIRMATION_INVALID"))

            r_cd = client.get(f"/api/orders/{oid_a}", headers=hdr_b)
            self.assertEqual((r_cd.status_code, r_cd.json()["error"]["code"]), (404, "ORDER_NOT_FOUND"))

            r_cx = client.post(f"/api/orders/{oid_a}/cancel", headers=hdr_b, json={"reason": "cross user"})
            self.assertEqual((r_cx.status_code, r_cx.json()["error"]["code"]), (404, "ORDER_NOT_FOUND"))

    def test_03_flow_a_normal_lifecycle_and_flow_d_populated_cart_preservation(self) -> None:
        # Ensure R001 is open 24x7 for deterministic Flow A regardless of local time of day
        async def _set_r001_hours(eng, _sf, hours: str) -> None:
            async with eng.begin() as conn:
                await _verify_connected_test_db(conn)
                await conn.execute(update(Restaurant).where(Restaurant.id == "R001").values(open_hours=hours))

        asyncio.run(self._db_exec(lambda e, s: _set_r001_hours(e, s, "00:00-23:59")))
        try:
            with TestClient(self.app) as client:
                # 1-2. Register & login
                uid, hdr = self._register_and_login(
                    client, "flow_a_user", diet="veg", address_line=None, lat=None, lng=None
                )
                # 3. Profile
                prof = client.get("/api/me", headers=hdr)
                self.assertEqual(prof.status_code, 200)
                # 4. Menu for R001
                menu = client.get("/api/restaurants/R001/menu", headers=hdr)
                self.assertEqual(menu.status_code, 200)
                dish_ids = {d["id"] for d in menu.json()["dishes"]}
                self.assertIn("D0001", dish_ids)
                # 5. Add D0001 (₹343) x 2 = ₹686
                add_res = client.post("/api/cart/items", headers=hdr, json={"dish_id": "D0001", "quantity": 2})
                self.assertEqual(add_res.status_code, 201)
                # 6. Cart
                cart_res = client.get("/api/cart", headers=hdr)
                self.assertEqual(cart_res.status_code, 200)
                self.assertEqual(cart_res.json()["subtotal"], 686)
                # 7-8. Preview
                prev = client.post("/api/orders/preview", headers=hdr)
                self.assertEqual(prev.status_code, 200, prev.text)
                pj = prev.json()
                self.assertEqual(pj["total_amount"], 686)
                self.assertEqual(pj["eta_minutes"], 37)
                self.assertFalse(pj["requires_second_confirmation"])
                # 9-10. Consent
                cons = client.post(
                    f"/api/orders/confirmations/{pj['confirmation_id']}/consent",
                    headers=hdr,
                    json={"step": 1, "order_fingerprint": pj["order_fingerprint"], "total_amount": 686},
                )
                self.assertEqual(cons.status_code, 200, cons.text)
                self.assertTrue(cons.json()["ready_to_place"])
                # 11-12. Place
                placed = client.post("/api/orders", headers=hdr, json={"confirmation_id": pj["confirmation_id"]})
                self.assertEqual(placed.status_code, 201, placed.text)
                oid_a = placed.json()["order"]["id"]
                self.assertEqual(placed.json()["order"]["status"], "PLACED")
                # 13. History
                hist1 = client.get("/api/orders", headers=hdr)
                self.assertEqual(hist1.status_code, 200)
                self.assertEqual([o["id"] for o in hist1.json()["orders"]], [oid_a])
                # 14-15. Detail & initial event
                det1 = client.get(f"/api/orders/{oid_a}", headers=hdr)
                self.assertEqual(det1.status_code, 200)
                self.assertEqual([(e["from_status"], e["to_status"]) for e in det1.json()["events"]], [(None, "PLACED")])
                # 16. Cart is empty
                cart_empty = client.get("/api/cart", headers=hdr).json()
                self.assertIsNone(cart_empty["restaurant"])
                self.assertEqual(cart_empty["items"], [])
                self.assertEqual(cart_empty["subtotal"], 0)

                # Flow D: Populate new active cart B (R960/D9960) + preview before cancelling order A
                self.assertEqual(client.post("/api/cart/items", headers=hdr, json={"dish_id": "D9960", "quantity": 2}).status_code, 201)
                cart_b_before = client.get("/api/cart", headers=hdr).json()
                prev_b = client.post("/api/orders/preview", headers=hdr).json()

                async def _read_cart_row(_eng, sf):
                    async with sf() as s:
                        c = (await s.execute(select(Cart).where(Cart.user_id == uid))).scalar_one()
                        return int(c.version), c.updated_at, c.restaurant_id

                v_before, ts_before, rest_before = asyncio.run(self._db_exec(_read_cart_row))

                # 17-18. Cancel order A
                can_res = client.post(
                    f"/api/orders/{oid_a}/cancel",
                    headers=hdr,
                    json={"reason": "Secret cancellation reason"},
                )
                self.assertEqual(can_res.status_code, 200, can_res.text)
                self.assertEqual(can_res.json()["order"]["status"], "CANCELLED")
                self.assertNotIn("Secret cancellation reason", can_res.text)

                # 19-20. Cancellation event & history
                det2 = client.get(f"/api/orders/{oid_a}", headers=hdr)
                self.assertEqual(det2.status_code, 200)
                self.assertEqual(
                    [(e["from_status"], e["to_status"]) for e in det2.json()["events"]],
                    [(None, "PLACED"), ("PLACED", "CANCELLED")],
                )
                self.assertNotIn("Secret cancellation reason", det2.text)
                hist2 = client.get("/api/orders", headers=hdr).json()
                self.assertEqual(hist2["orders"][0]["status"], "CANCELLED")

                # Flow D verification: Cart B and its pending confirmation completely unchanged!
                cart_b_after = client.get("/api/cart", headers=hdr).json()
                self.assertEqual(cart_b_after, cart_b_before)
                v_after, ts_after, rest_after = asyncio.run(self._db_exec(_read_cart_row))
                self.assertEqual((v_after, ts_after, rest_after), (v_before, ts_before, rest_before))
                # Pending confirmation on cart B is still valid & consentable
                cons_b = client.post(
                    f"/api/orders/confirmations/{prev_b['confirmation_id']}/consent",
                    headers=hdr,
                    json={"step": 1, "order_fingerprint": prev_b["order_fingerprint"], "total_amount": prev_b["total_amount"]},
                )
                self.assertEqual(cons_b.status_code, 200, cons_b.text)
                print(f"M4D Flow A+D verified: order={oid_a} cart_b_v={v_after} cart_b_sub={cart_b_after['subtotal']}")
        finally:
            asyncio.run(self._db_exec(lambda e, s: _set_r001_hours(e, s, "06:00-23:00")))

    def test_04_flow_b_high_value_and_flow_c_exact_boundaries(self) -> None:
        with TestClient(self.app) as client:
            # Flow B (> 2000 using D9962 = ₹2001)
            _, hdr_hi = self._register_and_login(client, "flow_b_user")
            self.assertEqual(client.post("/api/cart/items", headers=hdr_hi, json={"dish_id": "D9962", "quantity": 1}).status_code, 201)
            pv = client.post("/api/orders/preview", headers=hdr_hi).json()
            self.assertTrue(pv["requires_second_confirmation"])
            cid = pv["confirmation_id"]

            # Place before consent -> CONSENT_REQUIRED
            r_no = client.post("/api/orders", headers=hdr_hi, json={"confirmation_id": cid})
            self.assertEqual((r_no.status_code, r_no.json()["error"]["code"]), (409, "CONSENT_REQUIRED"))

            # Step 1 -> ready_to_place=False
            c1 = client.post(
                f"/api/orders/confirmations/{cid}/consent",
                headers=hdr_hi,
                json={"step": 1, "order_fingerprint": pv["order_fingerprint"], "total_amount": 2001},
            )
            self.assertEqual(c1.status_code, 200)
            self.assertFalse(c1.json()["ready_to_place"])

            # Place after step 1 only -> SECOND_CONSENT_REQUIRED
            r_s1 = client.post("/api/orders", headers=hdr_hi, json={"confirmation_id": cid})
            self.assertEqual((r_s1.status_code, r_s1.json()["error"]["code"]), (409, "SECOND_CONSENT_REQUIRED"))

            # Duplicate step 1 -> CONSENT_ALREADY_RECORDED
            c1_dup = client.post(
                f"/api/orders/confirmations/{cid}/consent",
                headers=hdr_hi,
                json={"step": 1, "order_fingerprint": pv["order_fingerprint"], "total_amount": 2001},
            )
            self.assertEqual((c1_dup.status_code, c1_dup.json()["error"]["code"]), (409, "CONSENT_ALREADY_RECORDED"))

            # Step 2 -> ready_to_place=True
            c2 = client.post(
                f"/api/orders/confirmations/{cid}/consent",
                headers=hdr_hi,
                json={"step": 2, "order_fingerprint": pv["order_fingerprint"], "total_amount": 2001},
            )
            self.assertEqual(c2.status_code, 200)
            self.assertTrue(c2.json()["ready_to_place"])

            # Place -> 201, replay -> 409 CONFIRMATION_REPLAYED
            pl = client.post("/api/orders", headers=hdr_hi, json={"confirmation_id": cid})
            self.assertEqual(pl.status_code, 201)
            rep = client.post("/api/orders", headers=hdr_hi, json={"confirmation_id": cid})
            self.assertEqual((rep.status_code, rep.json()["error"]["code"]), (409, "CONFIRMATION_REPLAYED"))

            # Flow C: Exact 1999, 2000, 2001 boundaries
            try:
                for target_price, expected_two in ((1999, False), (2000, False), (2001, True)):
                    async def _set_price(eng, _sf, p: int = target_price) -> None:
                        async with eng.begin() as conn:
                            await _verify_connected_test_db(conn)
                            await conn.execute(update(Dish).where(Dish.id == "D9960").values(price=p))

                    asyncio.run(self._db_exec(_set_price))
                    _, hdr_b = self._register_and_login(client, f"bnd_{target_price}")
                    self.assertEqual(client.post("/api/cart/items", headers=hdr_b, json={"dish_id": "D9960", "quantity": 1}).status_code, 201)
                    pb = client.post("/api/orders/preview", headers=hdr_b).json()
                    self.assertEqual(pb["requires_second_confirmation"], expected_two)
                    cb1 = client.post(
                        f"/api/orders/confirmations/{pb['confirmation_id']}/consent",
                        headers=hdr_b,
                        json={"step": 1, "order_fingerprint": pb["order_fingerprint"], "total_amount": target_price},
                    ).json()
                    self.assertEqual(cb1["ready_to_place"], not expected_two)
                    if expected_two:
                        cb2 = client.post(
                            f"/api/orders/confirmations/{pb['confirmation_id']}/consent",
                            headers=hdr_b,
                            json={"step": 2, "order_fingerprint": pb["order_fingerprint"], "total_amount": target_price},
                        ).json()
                        self.assertTrue(cb2["ready_to_place"])
                    pl_b = client.post("/api/orders", headers=hdr_b, json={"confirmation_id": pb["confirmation_id"]})
                    self.assertEqual(pl_b.status_code, 201)
                    print(f"M4D boundary total={target_price} two_consents={expected_two} placed=201")
            finally:
                async def _reset_price(eng, _sf) -> None:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9960").values(price=350))

                asyncio.run(self._db_exec(_reset_price))

    def test_05_preview_consent_placement_validation_and_business_rules(self) -> None:
        with TestClient(self.app) as client:
            # 1. Preview validation & business rules
            _, hdr = self._register_and_login(client, "val_user", diet="nonveg", budget=200)
            r_empty = client.post("/api/orders/preview", headers=hdr)
            self.assertEqual((r_empty.status_code, r_empty.json()["error"]["code"]), (422, "EMPTY_CART"))

            # Unsupported query param does NOT reflect parameter name/value
            r_qp = client.post("/api/orders/preview?secret_param=secret_val", headers=hdr)
            self.assertEqual((r_qp.status_code, r_qp.json()["error"]["code"]), (422, "VALIDATION"))
            self.assertNotIn("secret_param", r_qp.text)
            self.assertNotIn("secret_val", r_qp.text)

            self.assertEqual(client.post("/api/cart/items", headers=hdr, json={"dish_id": "D9960", "quantity": 1}).status_code, 201)
            for bad_prev in ({"budget": 0}, {"budget": True}, {"budget": "500"}, {"extra": 1}):
                rp = client.post("/api/orders/preview", headers=hdr, json=bad_prev)
                self.assertEqual((rp.status_code, rp.json()["error"]["code"]), (422, "VALIDATION"))

            for ok_prev in ({}, {"budget": None}, {"budget": 500}):
                rp = client.post("/api/orders/preview", headers=hdr, json=ok_prev)
                self.assertEqual(rp.status_code, 200, rp.text)

            # Soft budget warning when total 350 > profile budget 200
            pw = client.post("/api/orders/preview", headers=hdr).json()
            self.assertEqual([w["code"] for w in pw["warnings"]], ["BUDGET_WARNING"])

            # Live price refresh bumps cart version
            try:
                async def _bump_price(eng, _sf) -> None:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9960").values(price=360))

                asyncio.run(self._db_exec(_bump_price))
                p_ref = client.post("/api/orders/preview", headers=hdr).json()
                self.assertEqual((p_ref["total_amount"], p_ref["cart_version"]), (360, 2))
                # Prior confirmation superseded
                r_sup = client.post(
                    f"/api/orders/confirmations/{pw['confirmation_id']}/consent",
                    headers=hdr,
                    json={"step": 1, "order_fingerprint": pw["order_fingerprint"], "total_amount": 350},
                )
                self.assertEqual((r_sup.status_code, r_sup.json()["error"]["code"]), (409, "CONFIRMATION_EXPIRED"))
            finally:
                async def _restore_p(eng, _sf) -> None:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9960").values(price=350))

                asyncio.run(self._db_exec(_restore_p))

            # 2. Consent validation errors
            p_cur = client.post("/api/orders/preview", headers=hdr).json()
            cid = p_cur["confirmation_id"]
            for bad_c in (
                {"step": 0, "order_fingerprint": p_cur["order_fingerprint"], "total_amount": 350},
                {"step": True, "order_fingerprint": p_cur["order_fingerprint"], "total_amount": 350},
                {"step": 1.0, "order_fingerprint": p_cur["order_fingerprint"], "total_amount": 350},
                {"step": "1", "order_fingerprint": p_cur["order_fingerprint"], "total_amount": 350},
                {"step": 1, "order_fingerprint": "bad", "total_amount": 350},
                {"step": 1, "order_fingerprint": p_cur["order_fingerprint"]},
                {"step": 1, "order_fingerprint": p_cur["order_fingerprint"], "total_amount": 350, "consent_channel": "rest_consent"},
            ):
                rc = client.post(f"/api/orders/confirmations/{cid}/consent", headers=hdr, json=bad_c)
                self.assertEqual((rc.status_code, rc.json()["error"]["code"]), (422, "VALIDATION"))

            # Step 2 before step 1 & step 2 on low-value order -> 422 VALIDATION
            rc_s2 = client.post(
                f"/api/orders/confirmations/{cid}/consent",
                headers=hdr,
                json={"step": 2, "order_fingerprint": p_cur["order_fingerprint"], "total_amount": 350},
            )
            self.assertEqual((rc_s2.status_code, rc_s2.json()["error"]["code"]), (422, "VALIDATION"))

            # Wrong fingerprint / total -> 409 CONFIRMATION_INVALID
            rc_fp = client.post(
                f"/api/orders/confirmations/{cid}/consent",
                headers=hdr,
                json={"step": 1, "order_fingerprint": "0" * 64, "total_amount": 350},
            )
            self.assertEqual((rc_fp.status_code, rc_fp.json()["error"]["code"]), (409, "CONFIRMATION_INVALID"))

            # 3. Placement validation, drift, closed restaurant, and DB expiry
            for bad_pl in ({}, {"confirmation_id": "not-a-uuid"}, {"confirmation_id": cid, "confirmed": True}):
                rp = client.post("/api/orders", headers=hdr, json=bad_pl)
                self.assertEqual((rp.status_code, rp.json()["error"]["code"]), (422, "VALIDATION"))

            self.assertEqual(
                client.post(
                    f"/api/orders/confirmations/{cid}/consent",
                    headers=hdr,
                    json={"step": 1, "order_fingerprint": p_cur["order_fingerprint"], "total_amount": 350},
                ).status_code,
                200,
            )

            # Profile delivery address change -> CONFIRMATION_STALE
            self.assertEqual(client.patch("/api/me", headers=hdr, json={"address_line": "99 Indiranagar"}).status_code, 200)
            r_stale = client.post("/api/orders", headers=hdr, json={"confirmation_id": cid})
            self.assertEqual((r_stale.status_code, r_stale.json()["error"]["code"]), (409, "CONFIRMATION_STALE"))

            # Restore & test closed restaurant -> RESTAURANT_CLOSED
            p_c2 = client.post("/api/orders/preview", headers=hdr).json()
            self.assertEqual(
                client.post(
                    f"/api/orders/confirmations/{p_c2['confirmation_id']}/consent",
                    headers=hdr,
                    json={"step": 1, "order_fingerprint": p_c2["order_fingerprint"], "total_amount": p_c2["total_amount"]},
                ).status_code,
                200,
            )
            try:
                async def _close_r960(eng, _sf) -> None:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Restaurant).where(Restaurant.id == "R960").values(is_open=False))

                asyncio.run(self._db_exec(_close_r960))
                r_cls = client.post("/api/orders", headers=hdr, json={"confirmation_id": p_c2["confirmation_id"]})
                self.assertEqual((r_cls.status_code, r_cls.json()["error"]["code"]), (409, "RESTAURANT_CLOSED"))
            finally:
                async def _open_r960(eng, _sf) -> None:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Restaurant).where(Restaurant.id == "R960").values(is_open=True))

                asyncio.run(self._db_exec(_open_r960))

            # Expired confirmation (created_at <= first_consented_at < expires_at <= clock_timestamp()) -> CONFIRMATION_EXPIRED
            async def _expire_conf(eng, _sf) -> None:
                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(
                        update(OrderConfirmation)
                        .where(OrderConfirmation.confirmation_id == p_c2["confirmation_id"])
                        .values(
                            created_at=text("created_at - INTERVAL '10 seconds'"),
                            first_consented_at=text("first_consented_at - INTERVAL '5 seconds'"),
                            expires_at=text("clock_timestamp() - INTERVAL '1 millisecond'"),
                        )
                    )

            asyncio.run(self._db_exec(_expire_conf))
            r_exp = client.post("/api/orders", headers=hdr, json={"confirmation_id": p_c2["confirmation_id"]})
            self.assertEqual((r_exp.status_code, r_exp.json()["error"]["code"]), (409, "CONFIRMATION_EXPIRED"))

    def test_06_history_tracking_and_cancellation_matrix(self) -> None:
        with TestClient(self.app) as client:
            _, hdr = self._register_and_login(client, "hist_can_user")
            self.assertEqual(client.get("/api/orders", headers=hdr).json(), {"orders": []})
            self.assertEqual(client.get(f"/api/orders/{uuid4()}", headers=hdr).status_code, 404)
            self.assertEqual(client.get("/api/orders/not-a-uuid", headers=hdr).status_code, 422)

            def _make_order() -> str:
                self.assertEqual(client.post("/api/cart/items", headers=hdr, json={"dish_id": "D9960", "quantity": 1}).status_code, 201)
                pv = client.post("/api/orders/preview", headers=hdr).json()
                self.assertEqual(
                    client.post(
                        f"/api/orders/confirmations/{pv['confirmation_id']}/consent",
                        headers=hdr,
                        json={"step": 1, "order_fingerprint": pv["order_fingerprint"], "total_amount": pv["total_amount"]},
                    ).status_code,
                    200,
                )
                return client.post("/api/orders", headers=hdr, json={"confirmation_id": pv["confirmation_id"]}).json()["order"]["id"]

            o_placed = _make_order()
            o_accepted = _make_order()
            o_preparing = _make_order()
            o_ofd = _make_order()
            o_delivered = _make_order()

            async def _advance(_eng, sf) -> None:
                for oid, steps in (
                    (o_accepted, [OrderStatusEnum.ACCEPTED]),
                    (o_preparing, [OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING]),
                    (o_ofd, [OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY]),
                    (o_delivered, [OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY, OrderStatusEnum.DELIVERED]),
                ):
                    for st in steps:
                        async with sf() as s:
                            await transition_order_status(s, oid, st)

            asyncio.run(self._db_exec(_advance))

            # Cancellation validation errors
            for bad_can in (
                {"reason": "x" * 256},
                {"reason": "bad\x00"},
                {"reason": 123},
                {"reason": True},
                {"status": "CANCELLED"},
                {"extra": 1},
            ):
                rc = client.post(f"/api/orders/{o_placed}/cancel", headers=hdr, json=bad_can)
                self.assertEqual((rc.status_code, rc.json()["error"]["code"]), (422, "VALIDATION"))

            # Valid cancellations: PLACED (with 255-char reason), ACCEPTED (omitted body)
            self.assertEqual(client.post(f"/api/orders/{o_placed}/cancel", headers=hdr, json={"reason": "z" * 255}).status_code, 200)
            self.assertEqual(client.post(f"/api/orders/{o_accepted}/cancel", headers=hdr).status_code, 200)
            # Repeated cancellation -> 409 INVALID_STATE_TRANSITION
            rep_c = client.post(f"/api/orders/{o_placed}/cancel", headers=hdr, json={})
            self.assertEqual((rep_c.status_code, rep_c.json()["error"]["code"]), (409, "INVALID_STATE_TRANSITION"))

            # Rejected from PREPARING, OUT_FOR_DELIVERY, DELIVERED
            for oid_rej in (o_preparing, o_ofd, o_delivered):
                rej = client.post(f"/api/orders/{oid_rej}/cancel", headers=hdr, json={"reason": None})
                self.assertEqual((rej.status_code, rej.json()["error"]["code"]), (409, "INVALID_STATE_TRANSITION"))

            # Delivered order full 5-event timeline & response allowlist
            det_del = client.get(f"/api/orders/{o_delivered}", headers=hdr)
            self.assertEqual(det_del.status_code, 200)
            dj = det_del.json()
            self.assertEqual(set(dj.keys()), {"order", "events"})
            self.assertEqual(len(dj["events"]), 5)
            for ev in dj["events"]:
                self.assertEqual(set(ev.keys()), {"from_status", "to_status", "occurred_at"})

    def test_07_concurrent_http_placement_consent_and_cancellation(self) -> None:
        with TestClient(self.app) as client:
            _, hdr = self._register_and_login(client, "http_conc_user")

        async def _run() -> None:
            eng = create_async_engine(self.test_url, pool_size=8, max_overflow=8)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

            async def _test_db():
                async with sf() as session:
                    yield session

            self.app.dependency_overrides[get_db] = _test_db
            try:
                transport = httpx.ASGITransport(app=self.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                    # A & B: Simultaneous step-1 consent, then simultaneous placement
                    self.assertEqual((await ac.post("/api/cart/items", headers=hdr, json={"dish_id": "D9960", "quantity": 1})).status_code, 201)
                    pv1 = (await ac.post("/api/orders/preview", headers=hdr)).json()
                    cid1 = pv1["confirmation_id"]
                    c_body = {"step": 1, "order_fingerprint": pv1["order_fingerprint"], "total_amount": pv1["total_amount"]}

                    b1 = asyncio.Barrier(2)

                    async def _post_c1():
                        await b1.wait()
                        return await ac.post(f"/api/orders/confirmations/{cid1}/consent", headers=hdr, json=c_body)

                    rc1, rc2 = await asyncio.wait_for(asyncio.gather(_post_c1(), _post_c1()), timeout=10.0)
                    self.assertEqual(sorted([rc1.status_code, rc2.status_code]), [200, 409])
                    err_c1 = rc1 if rc1.status_code == 409 else rc2
                    self.assertEqual(err_c1.json()["error"]["code"], "CONSENT_ALREADY_RECORDED")

                    b2 = asyncio.Barrier(2)

                    async def _post_p1():
                        await b2.wait()
                        return await ac.post("/api/orders", headers=hdr, json={"confirmation_id": cid1})

                    rp1, rp2 = await asyncio.wait_for(asyncio.gather(_post_p1(), _post_p1()), timeout=10.0)
                    self.assertEqual(sorted([rp1.status_code, rp2.status_code]), [201, 409])
                    win_p = rp1 if rp1.status_code == 201 else rp2
                    lose_p = rp2 if rp1.status_code == 201 else rp1
                    self.assertEqual(lose_p.json()["error"]["code"], "CONFIRMATION_REPLAYED")
                    oid1 = win_p.json()["order"]["id"]

                    # C: Simultaneous step-2 consent on high-value order
                    self.assertEqual((await ac.post("/api/cart/items", headers=hdr, json={"dish_id": "D9962", "quantity": 1})).status_code, 201)
                    pv2 = (await ac.post("/api/orders/preview", headers=hdr)).json()
                    cid2 = pv2["confirmation_id"]
                    self.assertEqual(
                        (
                            await ac.post(
                                f"/api/orders/confirmations/{cid2}/consent",
                                headers=hdr,
                                json={"step": 1, "order_fingerprint": pv2["order_fingerprint"], "total_amount": 2001},
                            )
                        ).status_code,
                        200,
                    )
                    b3 = asyncio.Barrier(2)

                    async def _post_c2():
                        await b3.wait()
                        return await ac.post(
                            f"/api/orders/confirmations/{cid2}/consent",
                            headers=hdr,
                            json={"step": 2, "order_fingerprint": pv2["order_fingerprint"], "total_amount": 2001},
                        )

                    rs2a, rs2b = await asyncio.wait_for(asyncio.gather(_post_c2(), _post_c2()), timeout=10.0)
                    self.assertEqual(sorted([rs2a.status_code, rs2b.status_code]), [200, 409])

                    # D: Simultaneous HTTP cancellations on oid1
                    b4 = asyncio.Barrier(2)

                    async def _post_can(oid: str):
                        await b4.wait()
                        return await ac.post(f"/api/orders/{oid}/cancel", headers=hdr, json={"reason": "race"})

                    rx1, rx2 = await asyncio.wait_for(asyncio.gather(_post_can(oid1), _post_can(oid1)), timeout=10.0)
                    self.assertEqual(sorted([rx1.status_code, rx2.status_code]), [200, 409])
                    lose_x = rx1 if rx1.status_code == 409 else rx2
                    self.assertEqual(lose_x.json()["error"]["code"], "INVALID_STATE_TRANSITION")

                    # E: HTTP cancel vs internal transition_order_status(..., PREPARING) from ACCEPTED
                    self.assertEqual(
                        (await ac.post("/api/orders", headers=hdr, json={"confirmation_id": cid2})).status_code,
                        201,
                    )
                    # Place a fresh order for E using cid2's order id
                    hist_e = (await ac.get("/api/orders", headers=hdr)).json()["orders"]
                    oid2 = hist_e[0]["id"]
                    async with sf() as s:
                        await transition_order_status(s, oid2, OrderStatusEnum.ACCEPTED)

                    b5 = asyncio.Barrier(2)

                    async def _http_cancel_e():
                        await b5.wait()
                        return await ac.post(f"/api/orders/{oid2}/cancel", headers=hdr, json={})

                    async def _internal_prep_e():
                        async with sf() as s:
                            await b5.wait()
                            try:
                                return await transition_order_status(s, oid2, OrderStatusEnum.PREPARING)
                            except Exception as exc:
                                return exc

                    t_hc = asyncio.create_task(_http_cancel_e())
                    t_ip = asyncio.create_task(_internal_prep_e())
                    try:
                        res_hc, res_ip = await asyncio.wait_for(asyncio.gather(t_hc, t_ip), timeout=10.0)
                    finally:
                        await _cleanup_tasks(t_hc, t_ip)

                    if res_hc.status_code == 200:
                        self.assertEqual(getattr(res_ip, "code", None), "INVALID_STATE_TRANSITION")
                    else:
                        self.assertEqual((res_hc.status_code, res_hc.json()["error"]["code"]), (409, "INVALID_STATE_TRANSITION"))

                    # Fresh independent DB readback
                    async with sf() as check_s:
                        ev1_ct = (await check_s.execute(select(func.count(OrderEvent.id)).where(OrderEvent.order_id == oid1))).scalar_one()
                        ev2_rows = (await check_s.execute(select(OrderEvent).where(OrderEvent.order_id == oid2).order_by(OrderEvent.id.asc()))).scalars().all()
                        conf1 = (await check_s.execute(select(OrderConfirmation).where(OrderConfirmation.confirmation_id == cid1))).scalar_one()
                    self.assertEqual(ev1_ct, 2)
                    self.assertEqual(len(ev2_rows), 3)
                    self.assertEqual(conf1.status, ConfirmationStatusEnum.CONSUMED)
                    print(f"M4D HTTP concurrency verified: oid1_events=2 oid2_final={ev2_rows[-1].to_status.value}")
            finally:
                self.app.dependency_overrides.clear()
                await eng.dispose()

        asyncio.run(_run())

    def test_08_db_error_classification_and_confidentiality(self) -> None:
        with TestClient(self.app, raise_server_exceptions=False) as client:
            _, hdr = self._register_and_login(client, "err_http_user")

            class _FailingSession:
                def __init__(self, exc: Exception) -> None:
                    self._exc = exc

                def begin(self):
                    class _BeginCtx:
                        async def __aenter__(self_inner):
                            return self

                        async def __aexit__(self_inner, exc_type, exc, tb):
                            return False

                    return _BeginCtx()

                async def execute(self, *_args, **_kwargs):
                    raise self._exc

            async def _fail_503():
                yield _FailingSession(socket.gaierror(-2, "dns"))

            self.app.dependency_overrides[get_db] = _fail_503
            try:
                r503 = client.get("/api/orders", headers=hdr)
                self.assertEqual((r503.status_code, r503.json()["error"]["code"]), (503, "DATABASE_UNAVAILABLE"))
            finally:
                self.app.dependency_overrides.clear()

            async def _fail_500():
                yield _FailingSession(RuntimeError("secret_sql_bug"))

            self.app.dependency_overrides[get_db] = _fail_500
            try:
                r500 = client.get("/api/orders", headers=hdr)
                self.assertEqual((r500.status_code, r500.json()["error"]["code"]), (500, "INTERNAL_ERROR"))
                self.assertNotIn("secret_sql_bug", r500.text)
                self.assertNotIn("Traceback", r500.text)
            finally:
                self.app.dependency_overrides.clear()


if __name__ == "__main__":
    unittest.main()
