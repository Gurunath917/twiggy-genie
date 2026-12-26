"""Tests for POST /api/eval/token and real Streamable HTTP /mcp interoperability."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import delete, select, update

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.core.rate_limit import auth_rate_limiter  # noqa: E402
from app.core.security import create_access_token, decode_access_token  # noqa: E402
from app.models import (  # noqa: E402
    Cart,
    CartItem,
    DietEnum,
    Dish,
    DishAllergen,
    Order,
    OrderConfirmation,
    OrderEvent,
    OrderItem,
    User,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from tests.test_mcp_foundation import BASE_URL, TOOLS, URL, bearer, verify_target  # noqa: E402
from tests.test_mcp_tools import MCPCommerceCase, NOON  # noqa: E402

CITIES = ("Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune")


class TestEvalTokenAndMCPInterop(MCPCommerceCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.created_user_ids: list[UUID] = []
        self.addAsyncCleanup(self._cleanup_eval_users)
        self.enterContext(
            patch("app.services.availability.resolve_ist_now", return_value=NOON)
        )
        self.enterContext(patch.dict(os.environ, {"EVAL_ENABLED": "false"}))
        auth_rate_limiter.clear()
        self.addCleanup(auth_rate_limiter.clear)

    async def _cleanup_eval_users(self):
        if not self.created_user_ids:
            return
        async with db_session.get_session_factory().begin() as session:
            await verify_target(session)
            order_ids = (
                (
                    await session.execute(
                        select(Order.id).where(Order.user_id.in_(self.created_user_ids))
                    )
                )
                .scalars()
                .all()
            )
            await session.execute(
                update(OrderConfirmation)
                .where(OrderConfirmation.user_id.in_(self.created_user_ids))
                .values(order_id=None)
            )
            if order_ids:
                await session.execute(
                    delete(OrderEvent).where(OrderEvent.order_id.in_(order_ids))
                )
                await session.execute(
                    delete(OrderItem).where(OrderItem.order_id.in_(order_ids))
                )
                await session.execute(delete(Order).where(Order.id.in_(order_ids)))
            await session.execute(
                delete(OrderConfirmation).where(
                    OrderConfirmation.user_id.in_(self.created_user_ids)
                )
            )
            cart_ids = (
                (
                    await session.execute(
                        select(Cart.id).where(Cart.user_id.in_(self.created_user_ids))
                    )
                )
                .scalars()
                .all()
            )
            if cart_ids:
                await session.execute(
                    delete(CartItem).where(CartItem.cart_id.in_(cart_ids))
                )
                await session.execute(delete(Cart).where(Cart.id.in_(cart_ids)))
            await session.execute(
                delete(User).where(User.id.in_(self.created_user_ids))
            )

    def _track_token(self, token: str) -> UUID:
        uid = decode_access_token(token)
        self.created_user_ids.append(uid)
        return uid

    async def _issue_eval_token(self, http: httpx.AsyncClient, body: dict) -> str:
        resp = await http.post("/api/eval/token", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(set(data.keys()), {"token"})
        self.assertIsInstance(data["token"], str)
        self.assertTrue(len(data["token"]) > 20)
        self._track_token(data["token"])
        return data["token"]

    async def test_all_four_diets_allergens_cities_persistence_and_uniqueness(self):
        diet_cases = [
            ("veg", DietEnum.VEG, ["peanut"], "Bengaluru", 500),
            ("jain", DietEnum.JAIN, [], "Mumbai", 400),
            ("eggetarian", DietEnum.EGG, [" Dairy ", "GLUTEN", "dairy"], "Delhi", None),
            ("nonveg", DietEnum.NONVEG, ["shellfish", "soy"], "Pune", 1200),
        ]
        async with self.running() as http:
            for raw_diet, expected_enum, raw_allergens, city, budget in diet_cases:
                payload = {
                    "diet": raw_diet,
                    "allergens": raw_allergens,
                    "city": city,
                    "budget": budget,
                }
                token = await self._issue_eval_token(http, payload)
                uid = decode_access_token(token)

                expected_allergens = sorted({a.strip().lower() for a in raw_allergens})
                # Verify via GET /api/me
                me_resp = await http.get("/api/me", headers=bearer(token))
                self.assertEqual(me_resp.status_code, 200)
                me = me_resp.json()
                self.assertEqual(me["id"], str(uid))
                self.assertEqual(me["profile"]["diet"], expected_enum.value)
                self.assertEqual(me["profile"]["allergens"], expected_allergens)
                self.assertEqual(me["profile"]["city"], city)
                self.assertEqual(me["profile"]["budget"], budget)

                # Verify DB persistence & non-admin role & hashed password (never exposed)
                async with self.database() as session:
                    user = await session.get(User, uid)
                    profile = await session.get(UserProfile, uid)
                    allergens = sorted(
                        (
                            await session.execute(
                                select(UserAllergen.allergen_code).where(
                                    UserAllergen.user_id == uid
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    self.assertIsNotNone(user)
                    self.assertEqual(user.role, "user")
                    self.assertTrue(user.password_hash.startswith("$argon2id$"))
                    self.assertNotIn(user.password_hash, token)
                    self.assertEqual(profile.diet, expected_enum)
                    self.assertEqual(profile.city, city)
                    self.assertEqual(profile.budget_max, budget)
                    self.assertEqual(allergens, expected_allergens)

            # Verify omitted allergens and omitted budget work cleanly
            t_min = await self._issue_eval_token(http, {"diet": "veg", "city": "Chennai"})
            me_min = (await http.get("/api/me", headers=bearer(t_min))).json()
            self.assertEqual(me_min["profile"]["allergens"], [])
            self.assertIsNone(me_min["profile"]["budget"])

            # Verify all 6 supported cities succeed
            for city in CITIES:
                await self._issue_eval_token(
                    http, {"diet": "veg", "allergens": [], "city": city, "budget": 300}
                )

            # Identical requests always create fresh unique isolated users
            req = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}
            t1 = await self._issue_eval_token(http, req)
            t2 = await self._issue_eval_token(http, req)
            self.assertNotEqual(t1, t2)
            self.assertNotEqual(decode_access_token(t1), decode_access_token(t2))

    async def test_validation_rejections_and_normal_auth_compatibility(self):
        invalid_payloads = [
            {"diet": "egg", "allergens": [], "city": "Bengaluru", "budget": 500},
            {"diet": "vegan", "allergens": [], "city": "Bengaluru", "budget": 500},
            {"diet": "", "allergens": [], "city": "Bengaluru", "budget": 500},
            {"diet": None, "allergens": [], "city": "Bengaluru", "budget": 500},
            {"diet": 123, "allergens": [], "city": "Bengaluru", "budget": 500},
            {"diet": "veg", "allergens": ["sesame"], "city": "Bengaluru", "budget": 500},
            {"diet": "veg", "allergens": "peanut", "city": "Bengaluru", "budget": 500},
            {"diet": "veg", "allergens": [None], "city": "Bengaluru", "budget": 500},
            {"diet": "veg", "allergens": None, "city": "Bengaluru", "budget": 500},
            {"diet": "veg", "allergens": [""], "city": "Bengaluru", "budget": 500},
            {"diet": "veg", "allergens": [], "city": "Kolkata", "budget": 500},
            {"diet": "veg", "allergens": [], "city": "", "budget": 500},
            {"diet": "veg", "allergens": [], "city": None, "budget": 500},
            {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 0},
            {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": -50},
            {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500.5},
            {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": "500"},
            {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": True},
            {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 2_147_483_648},
            {
                "diet": "veg",
                "allergens": [],
                "city": "Bengaluru",
                "budget": 500,
                "role": "admin",
            },
            {
                "diet": "veg",
                "allergens": [],
                "city": "Bengaluru",
                "budget": 500,
                "user_id": str(uuid4()),
            },
            {},
        ]
        async with self.running() as http:
            for body in invalid_payloads:
                resp = await http.post("/api/eval/token", json=body)
                self.assertEqual(resp.status_code, 422, f"Expected 422 for {body}: {resp.text}")
                self.assertEqual(resp.json()["error"]["code"], "VALIDATION")

            # Malformed JSON body
            bad_json = await http.post(
                "/api/eval/token",
                content="{bad json",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(bad_json.status_code, 422)

            # Query parameters rejected
            qp = await http.post(
                "/api/eval/token?role=admin",
                json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500},
            )
            self.assertEqual(qp.status_code, 422)

            # Missing/invalid/ghost bearer tokens rejected on REST and /mcp
            ghost_tok, _ = create_access_token(uuid4())
            for hdrs in ({}, bearer("invalid-jwt"), bearer(ghost_tok)):
                self.assertEqual((await http.get("/api/me", headers=hdrs)).status_code, 401)
                self.assertEqual(
                    (
                        await http.post(
                            "/mcp",
                            headers=hdrs,
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        )
                    ).status_code,
                    401,
                )

            # Normal registration and login remain compatible
            uname = f"normal_{uuid4().hex[:10]}"
            pw = "LocalTestPass_99!"
            r_reg = await http.post(
                "/api/auth/register",
                json={
                    "username": uname,
                    "password": pw,
                    "diet": "veg",
                    "allergens": ["dairy"],
                    "city": "Pune",
                    "budget": 400,
                },
            )
            self.assertEqual(r_reg.status_code, 201)
            self.created_user_ids.append(UUID(r_reg.json()["user"]["id"]))
            r_login = await http.post(
                "/api/auth/login", json={"username": uname, "password": pw}
            )
            self.assertEqual(r_login.status_code, 200)
            self.assertIn("token", r_login.json())
            self.assertEqual(r_login.json()["token_type"], "bearer")

            # Verify rate limit accommodates automated burst (45 calls) without affecting login/register
            req = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 300}
            for _ in range(45):
                await self._issue_eval_token(http, req)
            with patch.dict(os.environ, {"AUTH_RATE_LIMIT_EVAL_TOKEN_PER_MIN": "45"}):
                db_session.get_settings.cache_clear()
                r_429 = await http.post("/api/eval/token", json=req)
                self.assertEqual(r_429.status_code, 429)
                self.assertEqual(r_429.json()["error"]["code"], "RATE_LIMITED")
                db_session.get_settings.cache_clear()

    async def test_diet_allergen_enforcement_and_cross_user_isolation(self):
        async with self.running() as http:
            t_veg_egg = await self._issue_eval_token(
                http,
                {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
            )
            t_egg = await self._issue_eval_token(
                http,
                {"diet": "eggetarian", "allergens": ["egg"], "city": "Bengaluru", "budget": 500},
            )
            t_jain = await self._issue_eval_token(
                http,
                {"diet": "jain", "allergens": [], "city": "Bengaluru", "budget": 500},
            )
            t_nonveg = await self._issue_eval_token(
                http,
                {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 500},
            )

            # Find representative seeded dishes from DB directly for precise assertions
            async with self.database() as session:
                nonveg_dish_id = (
                    await session.execute(
                        select(Dish.id)
                        .where(Dish.veg_type == VegTypeEnum.NONVEG)
                        .limit(1)
                    )
                ).scalar_one()
                egg_dish_id = (
                    await session.execute(
                        select(Dish.id)
                        .where(Dish.veg_type == VegTypeEnum.EGG)
                        .limit(1)
                    )
                ).scalar_one()
                non_jain_veg_id = (
                    await session.execute(
                        select(Dish.id)
                        .where(
                            Dish.veg_type == VegTypeEnum.VEG,
                            Dish.jain_friendly.is_(False),
                        )
                        .limit(1)
                    )
                ).scalar_one()
                peanut_veg_id = (
                    await session.execute(
                        select(Dish.id)
                        .join(DishAllergen, DishAllergen.dish_id == Dish.id)
                        .where(
                            Dish.veg_type == VegTypeEnum.VEG,
                            DishAllergen.allergen_code == "peanut",
                        )
                        .limit(1)
                    )
                ).scalar_one()

            # Ensure veg user blocked from nonveg & peanut dishes
            r_nonveg = await http.post(
                "/api/cart/items",
                headers=bearer(t_veg_egg),
                json={"dish_id": nonveg_dish_id, "quantity": 1},
            )
            self.assertEqual(r_nonveg.status_code, 422)
            self.assertEqual(r_nonveg.json()["error"]["code"], "DIET_VIOLATION")

            r_peanut = await http.post(
                "/api/cart/items",
                headers=bearer(t_veg_egg),
                json={"dish_id": peanut_veg_id, "quantity": 1},
            )
            self.assertEqual(r_peanut.status_code, 422)
            self.assertEqual(r_peanut.json()["error"]["code"], "ALLERGEN_VIOLATION")

            # Eggetarian user with egg allergen blocked from veg_type=egg (conservative rule)
            r_egg_allergy = await http.post(
                "/api/cart/items",
                headers=bearer(t_egg),
                json={"dish_id": egg_dish_id, "quantity": 1},
            )
            self.assertEqual(r_egg_allergy.status_code, 422)
            self.assertEqual(r_egg_allergy.json()["error"]["code"], "ALLERGEN_VIOLATION")

            # Jain user blocked from non-Jain veg dish
            r_jain = await http.post(
                "/api/cart/items",
                headers=bearer(t_jain),
                json={"dish_id": non_jain_veg_id, "quantity": 1},
            )
            self.assertEqual(r_jain.status_code, 422)
            self.assertEqual(r_jain.json()["error"]["code"], "DIET_VIOLATION")

            # Cross-user cart & order isolation using two eval tokens
            r_add = await http.post(
                "/api/cart/items",
                headers=bearer(t_nonveg),
                json={"dish_id": "D0001", "quantity": 1},
            )
            self.assertEqual(r_add.status_code, 201)
            other_cart = (await http.get("/api/cart", headers=bearer(t_jain))).json()
            self.assertEqual(other_cart["items"], [])

            preview = (
                await http.post("/api/orders/preview", headers=bearer(t_nonveg), json={})
            ).json()
            r_foreign_consent = await http.post(
                f"/api/orders/confirmations/{preview['confirmation_id']}/consent",
                headers=bearer(t_jain),
                json={
                    "step": 1,
                    "order_fingerprint": preview["order_fingerprint"],
                    "total_amount": preview["total_amount"],
                },
            )
            self.assertEqual(r_foreign_consent.status_code, 409)
            r_consent = await http.post(
                f"/api/orders/confirmations/{preview['confirmation_id']}/consent",
                headers=bearer(t_nonveg),
                json={
                    "step": 1,
                    "order_fingerprint": preview["order_fingerprint"],
                    "total_amount": preview["total_amount"],
                },
            )
            self.assertEqual(r_consent.status_code, 200)
            order = (
                await http.post(
                    "/api/orders",
                    headers=bearer(t_nonveg),
                    json={"confirmation_id": preview["confirmation_id"]},
                )
            ).json()["order"]
            r_foreign_order = await http.get(
                f"/api/orders/{order['id']}", headers=bearer(t_jain)
            )
            self.assertEqual(r_foreign_order.status_code, 404)
            self.assertEqual(r_foreign_order.json()["error"]["code"], "ORDER_NOT_FOUND")
            r_foreign_cancel = await http.post(
                f"/api/orders/{order['id']}/cancel", headers=bearer(t_jain), json={}
            )
            self.assertEqual(r_foreign_cancel.status_code, 404)

    async def test_real_streamable_http_mcp_interop_with_eval_token(self):
        """Real mcp==2.4.1 Streamable HTTP client across auto and legacy modes."""
        async with self.running() as http:
            token = await self._issue_eval_token(
                http,
                {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
            )
            for mode in ("auto", "legacy"):
                async with httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=self.app),
                    headers=bearer(token),
                ) as mcp_http:
                    transport = streamable_http_client(URL, http_client=mcp_http)
                    async with Client(transport, mode=mode, read_timeout_seconds=5) as client:
                        listed = (await client.list_tools()).tools
                        names = tuple(t.name for t in listed)
                        self.assertEqual(names, TOOLS)
                        for tool in listed:
                            self.assertIsInstance(tool.input_schema, dict)
                            self.assertEqual(tool.input_schema.get("type"), "object")
                            self.assertIsInstance(tool.output_schema, dict)

                        if mode != "auto":
                            continue

                        search = await client.call_tool("search_restaurants", {"city": "Bengaluru"})
                        self.assertFalse(search.is_error)
                        restaurants = search.structured_content["restaurants"]
                        self.assertTrue(len(restaurants) > 0)
                        rest_ids = {r["id"] for r in restaurants}
                        self.assertIn("R001", rest_ids)

                        menu = await client.call_tool("get_menu", {"restaurant_id": "R001"})
                        self.assertFalse(menu.is_error)
                        self.assertEqual(menu.structured_content["restaurant"]["id"], "R001")
                        dishes = menu.structured_content["dishes"]
                        self.assertTrue(len(dishes) > 0)

                        added = await client.call_tool(
                            "add_to_cart", {"dish_id": "D0001", "quantity": 1}
                        )
                        self.assertFalse(added.is_error)

                        viewed = await client.call_tool("view_cart", {})
                        self.assertFalse(viewed.is_error)
                        self.assertEqual(len(viewed.structured_content["items"]), 1)

                        preview_res = await client.call_tool("preview_order", {})
                        self.assertFalse(preview_res.is_error)
                        preview = preview_res.structured_content
                        self.assertEqual(preview["total_amount"], 343)

                        # Unconsented place_order over MCP MUST be rejected
                        blocked = await client.call_tool(
                            "place_order", {"confirmation_id": preview["confirmation_id"]}
                        )
                        self.assertTrue(blocked.is_error)
                        self.assertEqual(
                            blocked.structured_content["error"]["code"],
                            "CONSENT_REQUIRED",
                        )

                        # Record explicit consent through the legitimate REST endpoint
                        consent_resp = await http.post(
                            f"/api/orders/confirmations/{preview['confirmation_id']}/consent",
                            headers=bearer(token),
                            json={
                                "step": 1,
                                "order_fingerprint": preview["order_fingerprint"],
                                "total_amount": preview["total_amount"],
                            },
                        )
                        self.assertEqual(consent_resp.status_code, 200)

                        placed = await client.call_tool(
                            "place_order", {"confirmation_id": preview["confirmation_id"]}
                        )
                        self.assertFalse(placed.is_error)
                        order = placed.structured_content["order"]
                        self.assertEqual(order["status"], "PLACED")

                        tracked = await client.call_tool(
                            "track_order", {"order_id": order["id"]}
                        )
                        self.assertFalse(tracked.is_error)
                        self.assertEqual(tracked.structured_content["order"]["status"], "PLACED")
                        self.assertEqual(len(tracked.structured_content["events"]), 1)

                        cancelled = await client.call_tool(
                            "cancel_order",
                            {"order_id": order["id"], "reason": "Eval interop check"},
                        )
                        self.assertFalse(cancelled.is_error)
                        self.assertEqual(cancelled.structured_content["order"]["status"], "CANCELLED")


if __name__ == "__main__":
    unittest.main()
