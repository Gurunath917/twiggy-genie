"""Offline deterministic tests for M8.3F: ETA filtering, combined constraints, and multi-turn cart editing.

Uses unit tests, scripted LLM orchestration tests (NOT live model evidence),
and real isolated PostgreSQL integration tests against ``twiggy_genie_m12_test``
with zero outbound Groq requests.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
DATA = BACKEND_DIR.parent / "data" / "raw" / "twiggy_genie_v1"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agent import (  # noqa: E402
    CompletionResult,
    GenieOrchestrator,
    InProcessMCPExecutor,
    ProfileDigest,
    ToolCall,
)
from app.agent.orchestrator import _extract_discovery_constraints, _menu_satisfies_discovery  # noqa: E402
from app.agent.mcp_adapter import ToolExecutionResult  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.errors import AppError  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.db.session import dispose_engine, get_session_factory  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    Allergen,
    Cart,
    CartItem,
    ChatMessage as ChatMessageRow,
    ConfirmationStatusEnum,
    DietEnum,
    Dish,
    DishAllergen,
    Order,
    OrderConfirmation,
    OrderEvent,
    OrderItem,
    Restaurant,
    User,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from app.schemas.auth import RegisterRequest  # noqa: E402
from app.schemas.cart import CartItemAddRequest  # noqa: E402
from app.schemas.menu import MenuQuery  # noqa: E402
from app.schemas.order import OrderPlaceRequest  # noqa: E402
from app.services.auth_service import register_user  # noqa: E402
from app.services.availability import IST  # noqa: E402
from app.services.cart_service import add_to_cart, edit_cart_for_mcp, get_cart  # noqa: E402
from app.services.eta import check_delivery_deadline, compute_delivery_eta_minutes  # noqa: E402
from app.services.menu_service import get_menu_details  # noqa: E402
from app.services.order_service import preview_order  # noqa: E402
from app.services.restaurant_service import search_restaurants  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import validate_test_database_url  # noqa: E402
from tests.test_mcp_foundation import verify_target  # noqa: E402

NOON_IST = datetime(2026, 1, 10, 12, tzinfo=IST)
SYNTH_R1 = "R981"
SYNTH_R2 = "R982"
SYNTH_CLOSED = "R983"


class _ScriptedLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def complete(self, messages, *, tools=None, tool_choice=None):
        self.calls.append({"messages": list(messages), "tool_choice": tool_choice})
        if self.responses:
            return self.responses.pop(0)
        return CompletionResult(text="Default scripted reply.", tool_calls=[], finish_reason="stop")

    async def aclose(self):
        return None


class TestETAAndDiscoveryUnits(unittest.TestCase):
    """Pure unit tests for canonical ETA math and strict discovery guards."""

    def test_delivery_eta_exact_boundaries_max_prep_and_missing_prep(self) -> None:
        self.assertEqual(compute_delivery_eta_minutes(17, [10]), 27)
        self.assertEqual(compute_delivery_eta_minutes(17, [10, 22, 15]), 39)
        self.assertTrue(check_delivery_deadline(20, [10], 30))
        self.assertFalse(check_delivery_deadline(20, [11], 30))
        self.assertFalse(check_delivery_deadline(20, [10, 11], 30))
        self.assertFalse(check_delivery_deadline(20, [None], 30))
        self.assertFalse(check_delivery_deadline(20, [10, None], 30))
        self.assertFalse(check_delivery_deadline(20, [], 30))
        with self.assertRaises(ValueError):
            compute_delivery_eta_minutes(17, [None])
        with self.assertRaises(ValueError):
            compute_delivery_eta_minutes(17, [True])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            compute_delivery_eta_minutes(17, [-1])

    def test_discovery_constraints_strict_under_eta_and_tree_nut_allergen(self) -> None:
        prof = ProfileDigest(diet="veg", allergens=("peanut",), city="Bengaluru")
        c = _extract_discovery_constraints(
            "spicy vegetarian dish under ₹300 within 30 minutes no tree nuts",
            prof,
            action_request=False,
        )
        assert c is not None
        self.assertIsNone(c.max_price)
        self.assertEqual(c.price_below, 300)
        self.assertEqual(c.max_eta_minutes, 30)
        self.assertIn("peanut", c.excluded_allergens)
        self.assertIn("tree_nut", c.excluded_allergens)
        self.assertEqual(c.spice_min, 4)

        # Inclusive phrasing sets max_price, not price_below.
        c_incl = _extract_discovery_constraints(
            "vegetarian meals ₹300 or less",
            prof,
            action_request=False,
        )
        assert c_incl is not None
        self.assertEqual(c_incl.max_price, 300)
        self.assertIsNone(c_incl.price_below)

        # _menu_satisfies_discovery rejects price == 300 for price_below=300 and ETA 31 for deadline 30.
        rests = {"R073": {"id": "R073", "cuisine": "North Indian", "rating": 4.6, "eta_minutes": 20}}
        model_payload = {
            "restaurant": {"id": "R073", "name": "Test", "city": "Bengaluru", "open_hours": "10:00-23:00", "is_open": True},
            "dishes": [
                {"id": "D1", "name": "Exact 300", "price": 300, "veg_type": "veg", "jain_friendly": False, "spice_level": 4, "allergens": [], "prep_minutes": 10, "rating": 4.5},
                {"id": "D2", "name": "Too slow 31", "price": 250, "veg_type": "veg", "jain_friendly": False, "spice_level": 4, "allergens": [], "prep_minutes": 11, "rating": 4.5},
                {"id": "D3", "name": "Tree nut", "price": 250, "veg_type": "veg", "jain_friendly": False, "spice_level": 4, "allergens": ["tree_nut"], "prep_minutes": 10, "rating": 4.5},
            ],
        }
        res = ToolExecutionResult(
            tool="get_menu",
            status="ok",
            structured=model_payload,
            summary={},
            model_payload_json=json.dumps(model_payload),
        )
        self.assertFalse(_menu_satisfies_discovery(c, res, rests))


class TestM83FConstraintsAndEditingIntegration(unittest.IsolatedAsyncioTestCase):
    """Real PostgreSQL integration tests on twiggy_genie_m12_test (zero Groq calls)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.test_url = validate_test_database_url(os.environ.get("TEST_DATABASE_URL"))
        cls._prev_env = {
            k: os.environ.get(k)
            for k in ("APP_ENV", "DATABASE_URL", "JWT_SECRET", "GROQ_API_KEY", "LLM_BASE_URL", "ORDER_SIMULATOR_ENABLED")
        }
        os.environ["APP_ENV"] = "test"
        os.environ["DATABASE_URL"] = cls.test_url
        os.environ["JWT_SECRET"] = uuid4().hex * 2
        os.environ["GROQ_API_KEY"] = ""
        os.environ["LLM_BASE_URL"] = "http://127.0.0.1:9/v1"
        os.environ["ORDER_SIMULATOR_ENABLED"] = "false"
        get_settings.cache_clear()
        cls.restaurants = json.loads((DATA / "restaurants.json").read_text(encoding="utf-8"))
        asyncio.run(cls._seed_base())

    @classmethod
    def tearDownClass(cls) -> None:
        asyncio.run(cls._cleanup_all())
        for k, v in cls._prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()

    @classmethod
    async def _seed_base(cls) -> None:
        await dispose_engine()
        engine = create_async_engine(cls.test_url)
        try:
            async with async_sessionmaker(engine).begin() as session:
                await verify_target(session)
                await seed_catalog(session, validate_dataset(DATA, enforce_baseline=True))
                # Create synthetic kitchens in Bengaluru near centroid for deterministic ETA/constraint tests.
                for rid, name, rating, is_open, lat, lng in (
                    (SYNTH_R1, "M83F Split Kitchen", 4.7, True, 12.9680, 77.5871),   # travel ~5m
                    (SYNTH_R2, "M83F Other Kitchen", 4.4, True, 12.9680, 77.5871),   # travel ~5m
                    (SYNTH_CLOSED, "M83F Closed Kitchen", 4.9, False, 12.9680, 77.5871),
                ):
                    if await session.get(Restaurant, rid) is None:
                        session.add(
                            Restaurant(
                                id=rid,
                                name=name,
                                city="Bengaluru",
                                cuisine="North Indian",
                                rating=rating,
                                price_band=2,
                                is_open=is_open,
                                open_hours="00:00-23:59",
                                lat=lat,
                                lng=lng,
                                description="Synthetic M83F fixture.",
                            )
                        )
                await session.flush()
                dishes = [
                    # Split-constraint trap on R981:
                    # D9811: cheap (200), mild (1), fast (10) -> fails spicy!
                    ("D9811", SYNTH_R1, "Mild Fast Dish", 200, VegTypeEnum.VEG, True, 1, 10, 4.5, []),
                    # D9812: expensive (300 exact boundary!), spicy (4), fast (10) -> fails price_below=300!
                    ("D9812", SYNTH_R1, "Paneer Tikka 300", 300, VegTypeEnum.VEG, False, 4, 10, 4.6, ["dairy"]),
                    # D9813: cheap (299), spicy (4), slow (26 -> 5+26=31 > 30!) -> fails 30m deadline!
                    ("D9813", SYNTH_R1, "Slow Spicy 299", 299, VegTypeEnum.VEG, False, 4, 26, 4.4, []),
                    # D9814: cheap (250), less spicy (2), fast (25 -> 5+25=30 exact!) -> passes 30m & cheaper & less spicy!
                    ("D9814", SYNTH_R1, "Light Veg Curry", 250, VegTypeEnum.VEG, True, 2, 25, 4.3, []),
                    # D9815: peanut dish
                    ("D9815", SYNTH_R1, "Peanut Spicy", 220, VegTypeEnum.VEG, False, 5, 10, 4.5, ["peanut"]),
                    # D9816: egg dish WITHOUT explicit egg allergen tag (tests conservative egg-allergen rule!)
                    ("D9816", SYNTH_R1, "Egg Roll Untag", 180, VegTypeEnum.EGG, False, 4, 10, 4.2, []),
                    # D9821: dish at R982 (other restaurant switch trap!)
                    ("D9821", SYNTH_R2, "Other Mild", 190, VegTypeEnum.VEG, True, 1, 10, 4.4, []),
                    # D9831: closed kitchen dish
                    ("D9831", SYNTH_CLOSED, "Closed Dish", 150, VegTypeEnum.VEG, True, 4, 10, 4.9, []),
                ]
                for did, rid, name, price, vt, jain, spice, prep, rating, algs in dishes:
                    if await session.get(Dish, did) is None:
                        session.add(
                            Dish(
                                id=did,
                                restaurant_id=rid,
                                name=name,
                                price=price,
                                veg_type=vt,
                                jain_friendly=jain,
                                spice_level=spice,
                                prep_minutes=prep,
                                rating=rating,
                            )
                        )
                        await session.flush()
                        for alg in algs:
                            session.add(DishAllergen(dish_id=did, allergen_code=alg))
        finally:
            await engine.dispose()

    @classmethod
    async def _cleanup_all(cls) -> None:
        await dispose_engine()
        engine = create_async_engine(cls.test_url)
        try:
            async with async_sessionmaker(engine).begin() as session:
                await verify_target(session)
                users = select(User.id).where(User.username.like("m83f_%"))
                await session.execute(delete(ChatMessageRow).where(ChatMessageRow.user_id.in_(users)))
                await session.execute(
                    update(OrderConfirmation).where(OrderConfirmation.user_id.in_(users)).values(order_id=None)
                )
                oids = select(Order.id).where(Order.user_id.in_(users))
                await session.execute(delete(OrderEvent).where(OrderEvent.order_id.in_(oids)))
                await session.execute(delete(OrderItem).where(OrderItem.order_id.in_(oids)))
                await session.execute(delete(Order).where(Order.user_id.in_(users)))
                await session.execute(delete(OrderConfirmation).where(OrderConfirmation.user_id.in_(users)))
                cids = select(Cart.id).where(Cart.user_id.in_(users))
                await session.execute(delete(CartItem).where(CartItem.cart_id.in_(cids)))
                await session.execute(delete(Cart).where(Cart.user_id.in_(users)))
                await session.execute(delete(UserAllergen).where(UserAllergen.user_id.in_(users)))
                await session.execute(delete(UserProfile).where(UserProfile.user_id.in_(users)))
                await session.execute(delete(User).where(User.id.in_(users)))
                synth_ids = (SYNTH_R1, SYNTH_R2, SYNTH_CLOSED)
                sd = select(Dish.id).where(Dish.restaurant_id.in_(synth_ids))
                await session.execute(delete(DishAllergen).where(DishAllergen.dish_id.in_(sd)))
                await session.execute(delete(Dish).where(Dish.id.in_(sd)))
                await session.execute(delete(Restaurant).where(Restaurant.id.in_(synth_ids)))
        finally:
            await engine.dispose()

    async def asyncSetUp(self) -> None:
        await dispose_engine()
        p = patch("app.services.availability.resolve_ist_now", return_value=NOON_IST)
        p.start()
        self.addCleanup(p.stop)

    async def asyncTearDown(self) -> None:
        await dispose_engine()

    async def _user(
        self,
        *,
        diet: str = "veg",
        allergens: list[str] | None = None,
        city: str = "Bengaluru",
        budget_max: int | None = None,
    ) -> tuple[UUID, str]:
        sf = get_session_factory()
        async with sf() as session:
            resp = await register_user(
                session,
                RegisterRequest(
                    username=f"m83f_{uuid4().hex[:10]}",
                    password="StrongPassword!123",
                    diet=diet,
                    allergens=allergens or [],
                    city=city,
                ),
            )
            uid = resp.id
        if budget_max is not None:
            async with sf() as session:
                async with session.begin():
                    await session.execute(
                        update(UserProfile)
                        .where(UserProfile.user_id == uid)
                        .values(budget_max=budget_max)
                    )
        token, _ = create_access_token(uid)
        return uid, token

    async def test_r073_d1815_and_split_constraint_exclusion_and_menu_filters(self) -> None:
        uid, _ = await self._user(diet="veg", allergens=["peanut"], city="Bengaluru")
        sf = get_session_factory()
        async with sf() as session:
            prof = (await session.execute(select(UserProfile).where(UserProfile.user_id == uid))).scalar_one()
            # R073 / D1815: travel 17 + prep 10 = 27 <= 30, price 272 < 300, spice 4, veg, no peanut.
            r_all = await search_restaurants(
                session,
                profile=prof,
                allergen_codes={"peanut"},
                cuisine="North Indian",
                min_rating=4.5,
                price_below=300,
                spice_min=4,
                max_eta_minutes=30,
                now=NOON_IST,
            )
            r_ids = [r.id for r in r_all]
            self.assertIn("R073", r_ids)
            r073 = next(r for r in r_all if r.id == "R073")
            self.assertEqual((r073.eta_minutes, r073.eta_is_estimated), (17, True))

            menu_r073 = await get_menu_details(
                session,
                restaurant_id="R073",
                profile=prof,
                allergen_codes={"peanut"},
                params=MenuQuery(price_below=300, spice_min=4, max_eta_minutes=30),
                now=NOON_IST,
            )
            d_ids = [d.id for d in menu_r073.dishes]
            self.assertIn("D1815", d_ids)
            d1815 = next(d for d in menu_r073.dishes if d.id == "D1815")
            self.assertEqual((d1815.price, d1815.prep_minutes, d1815.spice_level), (272, 10, 4))
            self.assertEqual(compute_delivery_eta_minutes(r073.eta_minutes, [d1815.prep_minutes]), 27)

            # Split-constraint trap on R981: mild fast (D9811), 300 spicy fast (D9812), 299 spicy slow (D9813).
            # Combined price_below=300 + spice_min=4 + max_eta_minutes=30 MUST exclude R981!
            r_split = await search_restaurants(
                session,
                profile=prof,
                allergen_codes={"peanut"},
                name_query="M83F Split Kitchen",
                price_below=300,
                spice_min=4,
                max_eta_minutes=30,
                now=NOON_IST,
            )
            self.assertEqual(r_split, [])

            # Inclusive max_price=300 accepts D9812 (price 300, travel 5 + prep 10 = 15 <= 30)!
            r_incl = await search_restaurants(
                session,
                profile=prof,
                allergen_codes={"peanut"},
                name_query="M83F Split Kitchen",
                max_price=300,
                spice_min=4,
                max_eta_minutes=30,
                now=NOON_IST,
            )
            self.assertEqual([r.id for r in r_incl], [SYNTH_R1])

            # Menu exact boundaries: price_below=300 rejects 300, accepts 299; deadline 30 accepts 30, rejects 31.
            m_strict = await get_menu_details(
                session,
                restaurant_id=SYNTH_R1,
                profile=prof,
                allergen_codes={"peanut"},
                params=MenuQuery(price_below=300, spice_min=4),
                now=NOON_IST,
            )
            self.assertIn("D9813", [d.id for d in m_strict.dishes])
            self.assertNotIn("D9812", [d.id for d in m_strict.dishes])
            self.assertNotIn("D9815", [d.id for d in m_strict.dishes])  # peanut excluded!

            m_eta30 = await get_menu_details(
                session,
                restaurant_id=SYNTH_R1,
                profile=prof,
                allergen_codes={"peanut"},
                params=MenuQuery(max_eta_minutes=30),
                now=NOON_IST,
            )
            m30_ids = [d.id for d in m_eta30.dishes]
            self.assertIn("D9814", m30_ids)      # 5 + 25 = 30 exact PASS
            self.assertNotIn("D9813", m30_ids)   # 5 + 26 = 31 REJECT

            # Closed restaurant excluded from open_only search.
            r_closed = await search_restaurants(
                session,
                profile=prof,
                allergen_codes={"peanut"},
                name_query="M83F Closed Kitchen",
                open_only=True,
                now=NOON_IST,
            )
            self.assertEqual(r_closed, [])

    async def test_multi_turn_cart_editing_hard_limits_replacement_and_invalidation(self) -> None:
        uid, _ = await self._user(diet="veg", allergens=["peanut"], budget_max=250)
        sf = get_session_factory()

        # Saved budget_max remains a soft warning only (300 > 250 still succeeds with BUDGET_WARNING).
        async with sf() as session:
            c1 = await edit_cart_for_mcp(session, uid, dish_id="D9812", quantity=1, mode="add", now=NOON_IST)
        self.assertEqual(c1.items[0].quantity, 1)
        self.assertEqual(c1.subtotal, 300)
        self.assertEqual(c1.warnings[0].code, "BUDGET_WARNING")

        # "Make it two" with existing qty 1 sets final qty to 2, NOT 3!
        async with sf() as session:
            c2 = await edit_cart_for_mcp(session, uid, dish_id="D9812", quantity=2, mode="set", now=NOON_IST)
        self.assertEqual(c2.items[0].quantity, 2)
        self.assertEqual(c2.subtotal, 600)

        # Hard cap max_total_below=500 rejects increasing/setting subtotal to 500 or 600; cart unchanged.
        async with sf() as session:
            with self.assertRaises(AppError) as ctx:
                await edit_cart_for_mcp(
                    session, uid, dish_id="D9812", quantity=2, mode="add", max_total_below=500, now=NOON_IST
                )
        self.assertEqual(ctx.exception.code, "BUDGET_EXCEEDED")
        async with sf() as session:
            still = await get_cart(session, uid, now=NOON_IST)
        self.assertEqual(still.items[0].quantity, 2)

        # Reduce quantity ("Actually make it one").
        async with sf() as session:
            c3 = await edit_cart_for_mcp(session, uid, dish_id="D9812", quantity=1, mode="set", now=NOON_IST)
        self.assertEqual(c3.items[0].quantity, 1)

        # Mint preview, then verify editing invalidates the pending confirmation!
        async with sf() as session:
            pv = await preview_order(session, uid, now=NOON_IST)

        # Failed replacement: extra chat allergen 'dairy' blocks D9812 / equal-or-higher spice / restaurant mismatch / ETA > 30!
        async with sf() as session:
            with self.assertRaises(AppError) as ctx_alg:
                await edit_cart_for_mcp(
                    session, uid, dish_id="D9812", quantity=1, mode="add", exclude_allergens=["dairy"], now=NOON_IST
                )
        self.assertEqual(ctx_alg.exception.code, "ALLERGEN_VIOLATION")

        async with sf() as session:
            with self.assertRaises(AppError) as ctx_spice:
                await edit_cart_for_mcp(
                    session,
                    uid,
                    dish_id="D9813",  # spice 4 == D9812 spice 4 (not strictly lower!)
                    replace_dish_id="D9812",
                    mode="replace",
                    require_lower_spice_than_replaced=True,
                    now=NOON_IST,
                )
        self.assertEqual(ctx_spice.exception.code, "CONSTRAINT_VIOLATION")

        async with sf() as session:
            with self.assertRaises(AppError) as ctx_sw:
                await edit_cart_for_mcp(
                    session, uid, dish_id="D9821", replace_dish_id="D9812", mode="replace", now=NOON_IST
                )
        self.assertEqual(ctx_sw.exception.code, "CART_RESTAURANT_MISMATCH")

        async with sf() as session:
            with self.assertRaises(AppError) as ctx_eta:
                await edit_cart_for_mcp(
                    session,
                    uid,
                    dish_id="D9813",  # 5 + 26 = 31 > 30!
                    replace_dish_id="D9812",
                    mode="replace",
                    max_eta_minutes=30,
                    now=NOON_IST,
                )
        self.assertEqual(ctx_eta.exception.code, "ETA_EXCEEDED")

        # Original cart is 100% preserved after all failed edits!
        async with sf() as session:
            kept = await get_cart(session, uid, now=NOON_IST)
        self.assertEqual([i.dish_id for i in kept.items], ["D9812"])

        # Successful atomic replacement: D9812 (300, spice 4) -> D9814 (250, spice 2, 5+25=30 exact!).
        async with sf() as session:
            rep = await edit_cart_for_mcp(
                session,
                uid,
                dish_id="D9814",
                replace_dish_id="D9812",
                mode="replace",
                require_lower_spice_than_replaced=True,
                require_lower_price_than_replaced=True,
                max_eta_minutes=30,
                max_total_below=500,
                now=NOON_IST,
            )
        self.assertEqual([i.dish_id for i in rep.items], ["D9814"])
        self.assertEqual(rep.subtotal, 250)

        # Previous confirmation pv MUST now be EXPIRED!
        async with sf() as session:
            conf_row = (
                await session.execute(
                    select(OrderConfirmation).where(OrderConfirmation.confirmation_id == pv.confirmation_id)
                )
            ).scalar_one()
        self.assertEqual(conf_row.status, ConfirmationStatusEnum.EXPIRED)

        # Remove item resets restaurant_id to None.
        async with sf() as session:
            emptied = await edit_cart_for_mcp(session, uid, dish_id="D9814", mode="remove", now=NOON_IST)
        self.assertEqual(emptied.items, [])
        self.assertIsNone(emptied.restaurant)

        # mode="add" with quantity=0 remains rejected!
        async with sf() as session:
            with self.assertRaises(AppError):
                await edit_cart_for_mcp(session, uid, dish_id="D9814", quantity=0, mode="add", now=NOON_IST)

    async def test_egg_allergen_jain_closed_isolation_and_scripted_clarification(self) -> None:
        # Egg allergy blocks untagged veg_type=egg dish D9816!
        uid_egg, _ = await self._user(diet="nonveg", allergens=["egg"])
        sf = get_session_factory()
        async with sf() as session:
            with self.assertRaises(AppError) as ctx_egg:
                await edit_cart_for_mcp(session, uid_egg, dish_id="D9816", quantity=1, mode="add", now=NOON_IST)
        self.assertEqual(ctx_egg.exception.code, "ALLERGEN_VIOLATION")

        # Jain user rejects non-Jain veg dish D9812.
        uid_jain, _ = await self._user(diet="jain")
        async with sf() as session:
            with self.assertRaises(AppError) as ctx_jain:
                await edit_cart_for_mcp(session, uid_jain, dish_id="D9812", quantity=1, mode="add", now=NOON_IST)
        self.assertEqual(ctx_jain.exception.code, "DIET_VIOLATION")

        # Closed restaurant blocked from cart mutation.
        async with sf() as session:
            with self.assertRaises(AppError) as ctx_cl:
                await edit_cart_for_mcp(session, uid_jain, dish_id="D9831", quantity=1, mode="add", now=NOON_IST)
        self.assertEqual(ctx_cl.exception.code, "RESTAURANT_CLOSED")

        # Foreign cart isolation: User B cannot remove or see User A's dish.
        uid_a, _ = await self._user(diet="veg")
        uid_b, _ = await self._user(diet="veg")
        async with sf() as session:
            await add_to_cart(session, uid_a, CartItemAddRequest(dish_id="D9811", quantity=1), now=NOON_IST)
        async with sf() as session:
            cart_b = await get_cart(session, uid_b, now=NOON_IST)
        self.assertEqual(cart_b.items, [])
        async with sf() as session:
            with self.assertRaises(AppError):
                await edit_cart_for_mcp(session, uid_b, dish_id="D9811", mode="remove", now=NOON_IST)

        # Scripted LLM clarification test (NOT live model evidence): ambiguous request with 2 items executes 0 mutations.
        llm = _ScriptedLLM([CompletionResult(text="You have two items in your basket. Which item should I make two of?")])
        orch = GenieOrchestrator(llm, InProcessMCPExecutor())
        from app.agent import AgentContext

        res = await orch.run_turn(
            AgentContext(
                user_id=uid_a,
                profile=ProfileDigest(diet="veg", allergens=(), city="Bengaluru"),
                user_message="Make it two.",
            )
        )
        self.assertEqual(res.tool_call_count, 0)
        self.assertIn("Which item", res.final_text)

    async def test_rest_search_and_menu_additive_filters(self) -> None:
        _, token = await self._user(diet="veg", allergens=["peanut"], city="Bengaluru")
        app = create_app()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.get(
                "/api/restaurants",
                params={"cuisine": "North Indian", "price_below": 300, "spice_min": 4, "max_eta_minutes": 30},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            rids = [row["id"] for row in r.json()["restaurants"]]
            self.assertIn("R073", rids)
            self.assertNotIn(SYNTH_R1, rids)

            m = await client.get(
                f"/api/restaurants/{SYNTH_R1}/menu",
                params={"max_eta_minutes": 30},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(m.status_code, 200, m.text)
            dids = [d["id"] for d in m.json()["dishes"]]
            self.assertIn("D9814", dids)
            self.assertNotIn("D9813", dids)

            # Unknown query param remains rejected with 422.
            r_bad = await client.get(
                "/api/restaurants",
                params={"bogus_param": "1"},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(r_bad.status_code, 422)

    async def test_scenarios_a_through_f_multi_turn_constraint_persistence_and_eta_consistency(self) -> None:
        """Verify Scenarios A-F when scripted LLM deliberately omits optional constraints."""
        from app.services.chat_service import ChatConcurrencyGuard

        def _make_app(llm: _ScriptedLLM):
            app = create_app()
            app.state.chat_llm_client = llm
            app.state.chat_tool_executor = InProcessMCPExecutor()
            app.state.chat_guard = ChatConcurrencyGuard()
            return app

        def _sse_done_and_text(raw: str) -> tuple[dict, str]:
            events = []
            for block in raw.strip().split("\n\n"):
                if not block.strip():
                    continue
                ev_name, ev_data = None, None
                for line in block.splitlines():
                    if line.startswith("event:"):
                        ev_name = line[len("event:"):].strip()
                    elif line.startswith("data:"):
                        ev_data = json.loads(line[len("data:"):].strip())
                if ev_name is not None and ev_data is not None:
                    events.append((ev_name, ev_data))
            done = next(d for n, d in events if n == "done")
            txt = "".join(d["text"] for n, d in events if n == "message_delta")
            return done, txt

        sf = get_session_factory()

        # Scenario A: Hard basket budget under ₹500 survives when LLM omits max_total_below.
        uid_a, tok_a = await self._user(diet="veg", allergens=["peanut"], city="Bengaluru")
        llm_a = _ScriptedLLM(
            [
                CompletionResult(text="Got it — I will keep your entire order strictly under ₹500."),
                CompletionResult(tool_calls=[ToolCall(id="a1", name="add_to_cart", arguments={"dish_id": "D1815", "quantity": 1})]),
                CompletionResult(text="Added Kadai Paneer (₹272)."),
                # LLM deliberately omits max_total_below on "Make it two"!
                CompletionResult(tool_calls=[ToolCall(id="a2", name="add_to_cart", arguments={"dish_id": "D1815", "mode": "set", "quantity": 2})]),
                CompletionResult(text="Should be blocked by backend."),
            ]
        )
        app_a = _make_app(llm_a)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://test") as client:
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_a}"}, json={"message": "Keep my entire order under ₹500."})
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_a}"}, json={"message": "Add Kadai Paneer for ₹272."})
            r_two = await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_a}"}, json={"message": "Make it two."})
        done_a, txt_a = _sse_done_and_text(r_two.text)
        self.assertEqual(done_a["response_mode"], "rejected_mutation")
        self.assertIn("544", txt_a)
        self.assertIn("500", txt_a)
        async with sf() as session:
            cart_a = await get_cart(session, uid_a, now=NOON_IST)
        self.assertEqual(cart_a.items[0].quantity, 1)

        # Scenario F (continuing Scenario A's user!): Change budget from ₹500 to ₹700 preserves peanut/other rules.
        llm_a.responses.extend(
            [
                CompletionResult(text="Updated your current order budget to ₹700."),
                # LLM again omits max_total; backend enforces newly updated ₹700 cap (544 <= 700 -> OK)!
                CompletionResult(tool_calls=[ToolCall(id="f1", name="add_to_cart", arguments={"dish_id": "D1815", "mode": "set", "quantity": 2})]),
                CompletionResult(text="Updated to 2."),
            ]
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://test") as client:
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_a}"}, json={"message": "Change my order budget from ₹500 to ₹700."})
            r_ok2 = await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_a}"}, json={"message": "Make it two now."})
        done_f, _ = _sse_done_and_text(r_ok2.text)
        self.assertEqual(done_f["response_mode"], "verified_mutation")
        async with sf() as session:
            cart_f = await get_cart(session, uid_a, now=NOON_IST)
        self.assertEqual((cart_f.items[0].quantity, cart_f.subtotal), (2, 544))

        # Scenario B: Additional conversation-only peanut exclusion survives when LLM omits exclude_allergens.
        uid_b, tok_b = await self._user(diet="veg", allergens=[], city="Bengaluru")
        llm_b = _ScriptedLLM(
            [
                CompletionResult(text="Noted — avoiding peanuts for this order."),
                CompletionResult(tool_calls=[ToolCall(id="b1", name="add_to_cart", arguments={"dish_id": "D9811", "quantity": 1})]),
                CompletionResult(text="Added Mild Fast Dish."),
                # LLM deliberately omits exclude_allergens when replacing with peanut dish D9815!
                CompletionResult(tool_calls=[ToolCall(id="b2", name="add_to_cart", arguments={"dish_id": "D9815", "replace_dish_id": "D9811", "mode": "replace"})]),
                CompletionResult(text="Should be blocked."),
            ]
        )
        app_b = _make_app(llm_b)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://test") as client:
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_b}"}, json={"message": "Avoid peanuts for this order."})
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_b}"}, json={"message": "Add a compatible dish."})
            r_pb = await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_b}"}, json={"message": "Replace it with lemon rice containing peanuts."})
        done_b, txt_b = _sse_done_and_text(r_pb.text)
        self.assertEqual(done_b["response_mode"], "rejected_mutation")
        self.assertIn("peanut", txt_b.lower())
        async with sf() as session:
            cart_b = await get_cart(session, uid_b, now=NOON_IST)
        self.assertEqual([i.dish_id for i in cart_b.items], ["D9811"])

        # Scenario C: Delivery deadline 30 min survives when LLM omits max_eta_minutes on replace (5 + 26 = 31 > 30!).
        uid_c, tok_c = await self._user(diet="veg", allergens=[], city="Bengaluru")
        llm_c = _ScriptedLLM(
            [
                CompletionResult(text="Got it — keeping delivery within 30 minutes."),
                CompletionResult(tool_calls=[ToolCall(id="c1", name="add_to_cart", arguments={"dish_id": "D9814", "quantity": 1})]),  # 5 + 25 = 30
                CompletionResult(text="Added Light Veg Curry (30 min)."),
                # LLM deliberately omits max_eta_minutes on replacing with D9813 (5 + 26 = 31 min)!
                CompletionResult(tool_calls=[ToolCall(id="c2", name="add_to_cart", arguments={"dish_id": "D9813", "replace_dish_id": "D9814", "mode": "replace"})]),
                CompletionResult(text="Should be blocked."),
            ]
        )
        app_c = _make_app(llm_c)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_c), base_url="http://test") as client:
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_c}"}, json={"message": "I need delivery within 30 minutes."})
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_c}"}, json={"message": "Add a dish qualifying at 30 minutes."})
            r_eta = await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_c}"}, json={"message": "Replace it with a slower dish."})
        done_c, txt_c = _sse_done_and_text(r_eta.text)
        self.assertEqual(done_c["response_mode"], "rejected_mutation")
        self.assertIn("31", txt_c)
        async with sf() as session:
            cart_c = await get_cart(session, uid_c, now=NOON_IST)
        self.assertEqual([i.dish_id for i in cart_c.items], ["D9814"])

        # Verify explicit budget update does NOT erase peanut/ETA constraints (Scenario F + B/C isolation).
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://test") as client:
            llm_b.responses.extend(
                [
                    CompletionResult(text="Updated budget to ₹700."),
                    CompletionResult(tool_calls=[ToolCall(id="fb", name="add_to_cart", arguments={"dish_id": "D9815", "replace_dish_id": "D9811", "mode": "replace"})]),
                    CompletionResult(text="Should still block peanuts."),
                ]
            )
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_b}"}, json={"message": "Change my order budget from ₹500 to ₹700."})
            r_still_pb = await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_b}"}, json={"message": "Replace with peanut dish."})
        self.assertEqual(_sse_done_and_text(r_still_pb.text)[0]["response_mode"], "rejected_mutation")
        # User C's chat constraints do NOT leak to User B or User A!
        from app.services.order_constraints import load_active_order_constraints

        async with sf() as session:
            cb_loaded = await load_active_order_constraints(session, uid_b)
            cc_loaded = await load_active_order_constraints(session, uid_c)
        self.assertEqual(cb_loaded.exclude_allergens, ("peanut",))
        self.assertIsNone(cb_loaded.max_eta_minutes)
        self.assertEqual(cc_loaded.max_eta_minutes, 30)
        self.assertEqual(cc_loaded.exclude_allergens, ())

        # Scenario D: Combined constraints injected automatically even when LLM calls bare search_restaurants / add_to_cart!
        uid_d, tok_d = await self._user(diet="veg", allergens=[], city="Bengaluru")
        llm_d = _ScriptedLLM(
            [
                CompletionResult(tool_calls=[ToolCall(id="d1", name="search_restaurants", arguments={"cuisine": "North Indian"})]),
                CompletionResult(tool_calls=[ToolCall(id="d2", name="get_menu", arguments={"restaurant_id": "R073"})]),
                CompletionResult(tool_calls=[ToolCall(id="d3", name="add_to_cart", arguments={"dish_id": "D1815", "quantity": 1})]),
                CompletionResult(text="Found and added Kadai Paneer (₹272, 27 min total)."),
            ]
        )
        app_d = _make_app(llm_d)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_d), base_url="http://test") as client:
            r_comb = await client.post(
                "/api/chat",
                headers={"Authorization": f"Bearer {tok_d}"},
                json={"message": "Vegetarian, no peanuts, spicy, entire order under ₹300 and delivery within 30 minutes."},
            )
        self.assertEqual(_sse_done_and_text(r_comb.text)[0]["response_mode"], "verified_mutation")
        self.assertIn("search_restaurants", r_comb.text)
        self.assertIn("D1815", r_comb.text)
        self.assertIn('"price_below":300', r_comb.text)
        self.assertIn('"max_eta_minutes":30', r_comb.text)
        self.assertIn('"exclude_allergens":["peanut"]', r_comb.text)

        # Scenario E: Ambiguous "Make it two" with 2 distinct dishes in basket asks 1 clarifying question, 0 mutations.
        uid_e, _ = await self._user(diet="veg", city="Bengaluru")
        async with sf() as session:
            await add_to_cart(session, uid_e, CartItemAddRequest(dish_id="D9811", quantity=1), now=NOON_IST)
            await add_to_cart(session, uid_e, CartItemAddRequest(dish_id="D9814", quantity=1), now=NOON_IST)
        from app.agent import AgentContext

        orch_e = GenieOrchestrator(
            _ScriptedLLM([CompletionResult(text="You have Mild Fast Dish and Light Veg Curry in your basket — which one should I make two of?")]),
            InProcessMCPExecutor(),
        )
        res_e = await orch_e.run_turn(
            AgentContext(user_id=uid_e, profile=ProfileDigest(diet="veg", allergens=(), city="Bengaluru"), user_message="Make it two.")
        )
        self.assertEqual(res_e.tool_call_count, 0)
        self.assertIn("which one", res_e.final_text.lower())

        # Verify order completion clears active constraints so unrelated future orders don't inherit them.
        from app.services.chat_consent import build_approval_challenge_payload
        from app.services.order_service import preview_order as svc_preview

        async with sf() as session:
            pv_d = await svc_preview(session, uid_d, now=NOON_IST)
        ch_d = build_approval_challenge_payload(
            confirmation_id=pv_d.confirmation_id,
            order_fingerprint=pv_d.order_fingerprint,
            total_amount=int(pv_d.total_amount),
            step=1,
            requires_second_confirmation=False,
            thread_key=None,
        )
        async with sf() as session:
            async with session.begin():
                session.add(
                    ChatMessageRow(
                        user_id=uid_d,
                        role="tool",
                        content='{"kind":"approval_challenge"}',
                        tool_name="__approval_challenge",
                        tool_payload=ch_d,
                    )
                )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_d), base_url="http://test") as client:
            await client.post("/api/chat", headers={"Authorization": f"Bearer {tok_d}"}, json={"message": "Yes"})
        async with sf() as session:
            cleared = await load_active_order_constraints(session, uid_d)
        self.assertTrue(cleared.is_empty())

        # ETA consistency check: same Bengaluru location matches across search, menu, cart cap, and checkout preview.
        async with sf() as session:
            prof_d = (await session.execute(select(UserProfile).where(UserProfile.user_id == uid_d))).scalar_one()
            r73 = (await search_restaurants(session, profile=prof_d, allergen_codes=set(), name_query="Tadka Cafe 73", now=NOON_IST))[0]
            m73 = await get_menu_details(session, restaurant_id="R073", profile=prof_d, allergen_codes=set(), params=MenuQuery(max_eta_minutes=27), now=NOON_IST)
            d1815 = next(d for d in m73.dishes if d.id == "D1815")
        async with sf() as session:
            await edit_cart_for_mcp(session, uid_d, dish_id="D1815", quantity=1, mode="add", max_eta_minutes=27, now=NOON_IST)
        async with sf() as session:
            pv_check = await svc_preview(session, uid_d, now=NOON_IST)
        self.assertEqual(r73.eta_minutes + d1815.prep_minutes, 27)
        self.assertEqual(pv_check.eta_minutes, 27)
        self.assertEqual(pv_check.eta_source, r73.eta_source)
        self.assertEqual(pv_check.eta_is_estimated, r73.eta_is_estimated)


if __name__ == "__main__":
    unittest.main()
