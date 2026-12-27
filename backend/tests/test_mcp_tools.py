import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from jsonschema import Draft202012Validator
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
DATA = BACKEND_DIR.parent / "data" / "raw" / "twiggy_genie_v1"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.db.session import get_engine, get_session_factory  # noqa: E402
from app.models import (  # noqa: E402
    Allergen, Cart, CartItem, ConfirmationStatusEnum, DietEnum, Dish, DishAllergen,
    EtaSourceEnum, Order, OrderConfirmation, OrderEvent, OrderItem, Restaurant,
    UserAllergen, UserProfile, VegTypeEnum,
)
from app.services.availability import IST  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import validate_test_database_url  # noqa: E402
from tests.test_mcp_foundation import MCPTestCase, TOOLS, bearer, message, verify_target  # noqa: E402

NOON = datetime(2026, 1, 10, 12, tzinfo=IST)


class MCPCommerceCase(MCPTestCase):
    """Run real SDK clients against the authenticated ASGI route and disposable PostgreSQL."""

    @classmethod
    def setUpClass(cls):
        cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
        cls.restaurants = json.loads((DATA / "restaurants.json").read_text(encoding="utf-8"))
        cls.dishes = json.loads((DATA / "dishes.json").read_text(encoding="utf-8"))
        asyncio.run(cls.catalog(setup=True))
        cls.addClassCleanup(asyncio.run, cls.catalog(setup=False))

    @classmethod
    async def catalog(cls, *, setup):
        engine = create_async_engine(validate_test_database_url(cls.test_url))
        try:
            async with async_sessionmaker(engine).begin() as session:
                await verify_target(session)
                if setup:
                    await seed_catalog(session, validate_dataset(DATA, enforce_baseline=True))
                    # The catalog has no untagged egg dish or explicitly egg-tagged veg dish.
                    session.add(Restaurant(
                        id="R901", name="Test Kitchen", city="Chennai", cuisine="Healthy",
                        description="Private fixture description", rating=4.5, price_band=4,
                        lat=13, lng=80, open_hours="10:00-23:00", is_open=True,
                    ))
                    for did, kind, jain, allergen in (
                        ("D9001", VegTypeEnum.VEG, True, "peanut"),
                        ("D9002", VegTypeEnum.VEG, False, "egg"),
                        ("D9003", VegTypeEnum.EGG, False, None),
                        ("D9004", VegTypeEnum.NONVEG, False, None),
                    ):
                        session.add(Dish(
                            id=did, name=did, restaurant_id="R901", veg_type=kind,
                            jain_friendly=jain, spice_level=3, price=100, prep_minutes=10, rating=4,
                        ))
                        if allergen:
                            session.add(DishAllergen(dish_id=did, allergen_code=allergen))
                else:
                    ids = [r["id"] for r in cls.restaurants] + ["R901"]
                    dishes = select(Dish.id).where(Dish.restaurant_id.in_(ids))
                    await session.execute(delete(DishAllergen).where(DishAllergen.dish_id.in_(dishes)))
                    await session.execute(delete(Dish).where(Dish.restaurant_id.in_(ids)))
                    await session.execute(delete(Restaurant).where(Restaurant.id.in_(ids)))
                    await session.execute(delete(Allergen).where(
                        ~Allergen.code.in_(select(UserAllergen.allergen_code))
                    ))
        finally:
            await engine.dispose()

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = self.enterContext(patch("app.services.availability.datetime"))
        self.clock.now.return_value = NOON

    @asynccontextmanager
    async def database(self):
        async with get_session_factory().begin() as session:
            await verify_target(session)
            yield session

    async def remove_users(self):
        async with self.database() as session:
            # Break the consumed-confirmation FK cycle before deleting owned orders.
            await session.execute(update(OrderConfirmation).where(
                OrderConfirmation.user_id.in_(self.users)
            ).values(order_id=None))
            await session.execute(delete(Order).where(Order.user_id.in_(self.users)))
            await session.execute(delete(OrderConfirmation).where(OrderConfirmation.user_id.in_(self.users)))
            await session.execute(delete(Cart).where(Cart.user_id.in_(self.users)))
        await super().remove_users()

    async def profile(self, diet, allergens=(), *, index=0, **fields):
        uid = self.users[index]
        async with self.database() as session:
            await session.execute(update(UserProfile).where(UserProfile.user_id == uid).values(
                diet=DietEnum(diet), **fields
            ))
            await session.execute(delete(UserAllergen).where(UserAllergen.user_id == uid))
            session.add_all(UserAllergen(user_id=uid, allergen_code=a) for a in allergens)

    async def snapshot(self):
        """Read all owned rows, including timestamps, outside the tool's session."""
        async with self.database() as session:
            state = {}
            for model in (UserProfile, UserAllergen, Cart, CartItem, OrderConfirmation, Order, OrderItem, OrderEvent):
                table = model.__table__
                if model is CartItem:
                    predicate = CartItem.cart_id.in_(select(Cart.id).where(Cart.user_id.in_(self.users)))
                elif model in (OrderItem, OrderEvent):
                    predicate = model.order_id.in_(select(Order.id).where(Order.user_id.in_(self.users)))
                else:
                    predicate = model.user_id.in_(self.users)
                rows = await session.execute(table.select().where(predicate).order_by(*table.primary_key))
                state[model] = rows.mappings().all()
            return state

    async def pending_confirmation(self):
        async with self.database() as session:
            cart = (await session.scalars(select(Cart).where(Cart.user_id == self.users[0]))).one()
            now = datetime.now(timezone.utc)
            session.add(OrderConfirmation(
                user_id=cart.user_id, cart_id=cart.id, cart_version=cart.version,
                restaurant_id=cart.restaurant_id, order_fingerprint="a" * 64,
                items_snapshot=[{"dish_id": "D0001", "quantity": 1}], total_amount=343,
                eta_minutes=30, eta_source=EtaSourceEnum.CITY_CENTROID, eta_is_estimated=True,
                delivery_address="Test address", delivery_lat=13, delivery_lng=77,
                requires_second_confirmation=False, first_consented_at=now,
                expires_at=now + timedelta(minutes=5),
            ))

    async def call(self, client, name, error=None, **arguments):
        result = await client.call_tool(name, arguments)
        self.assertEqual(result.is_error, error is not None, name)
        self.assertEqual(len(result.content), 1)
        payload = result.structured_content
        self.assertEqual(json.loads(result.content[0].text), payload)
        self.assertFalse(self.token in str(result) or self.other in str(result))
        if error:
            self.assertEqual(payload["error"]["code"], error)
            self.assertEqual(set(payload["error"]), {"code", "message", "details"})
            return payload["error"]["details"]
        return payload


class TestMCPTools(MCPCommerceCase):
    async def test_manifest_schemas_and_annotations(self):
        expected = {
            "search_restaurants": (
                "city cuisine name_query open_only veg_safe max_price_band "
                "min_rating max_eta_minutes max_price price_below spice_min "
                "spice_max veg_only jain_friendly exclude_allergens",
                [],
                "restaurants",
            ),
            "get_menu": (
                "restaurant_id veg_only jain_friendly max_price price_below "
                "spice_min spice_max exclude_allergens max_eta_minutes",
                ["restaurant_id"],
                "restaurant dishes",
            ),
            "add_to_cart": (
                "dish_id quantity budget confirm_switch mode replace_dish_id "
                "max_total max_total_below max_eta_minutes exclude_allergens "
                "require_lower_spice_than_replaced require_lower_price_than_replaced",
                ["dish_id"],
                "restaurant items subtotal warnings version",
            ),
            "view_cart": ("budget", [], "restaurant items subtotal warnings version"),
            "preview_order": ("budget", [], "confirmation_id order_fingerprint consent_url expires_at "
                              "expires_in_seconds total_amount eta_minutes eta_source eta_is_estimated "
                              "items requires_second_confirmation warnings"),
            "place_order": ("confirmation_id", ["confirmation_id"], "order"),
            "track_order": ("order_id", ["order_id"], "order events"),
            "cancel_order": ("order_id reason", ["order_id"], "order"),
        }
        async with self.running():
            for mode in ("legacy", "auto"):
                async with self.sdk_client(self.token, mode) as client:
                    tools = (await client.list_tools()).tools
                    self.assertCountEqual([t.name for t in tools], TOOLS)
                    for tool in tools:
                        inputs, required, outputs = expected[tool.name]
                        self.assertTrue(tool.description.strip())
                        for schema in (tool.input_schema, tool.output_schema):
                            Draft202012Validator.check_schema(schema)
                            self.assertIs(schema["additionalProperties"], False)
                        self.assertCountEqual(tool.input_schema["properties"], inputs.split())
                        self.assertEqual(tool.input_schema.get("required", []), required)
                        self.assertCountEqual(tool.output_schema["properties"], outputs.split())
                        writes = tool.name in {"add_to_cart", "preview_order", "place_order", "cancel_order"}
                        self.assertIs(tool.annotations.read_only_hint, not writes)
                        self.assertIs(tool.annotations.destructive_hint, writes)
                        self.assertIs(tool.annotations.idempotent_hint, tool.name not in {"add_to_cart", "preview_order"})
                    schemas = {t.name: t.input_schema["properties"] for t in tools}
                    add = schemas["add_to_cart"]
                    self.assertIs(add["confirm_switch"]["default"], False)
                    self.assertEqual(add["quantity"]["default"], 1)
                    self.assertEqual((add["quantity"]["minimum"], add["quantity"]["maximum"]), (0, 50))
                    self.assertIs(schemas["search_restaurants"]["open_only"]["default"], True)
                    self.assertNotIn("record_consent", schemas)
                    self.assertEqual(schemas["preview_order"]["budget"], schemas["view_cart"]["budget"])
                    self.assertEqual(schemas["place_order"]["confirmation_id"]["format"], "uuid")
                    for name in ("track_order", "cancel_order"):
                        self.assertEqual(schemas[name]["order_id"]["format"], "uuid")
                    self.assertEqual(schemas["cancel_order"]["reason"]["anyOf"][0]["maxLength"], 255)

    async def test_search_defaults_filters_order_and_eta(self):
        async with self.running(), self.sdk_client(self.token) as client:
            rows = (await self.call(client, "search_restaurants"))["restaurants"]
            expected = sorted(
                (r for r in self.restaurants if r["city"] == "Bengaluru" and r["is_open"]),
                key=lambda r: (-r["rating"], r["id"]),
            )
            self.assertEqual([r["id"] for r in rows], [r["id"] for r in expected])
            self.assertEqual(rows, (await self.call(client, "search_restaurants"))["restaurants"])
            r1 = next(r for r in rows if r["id"] == "R001")
            self.assertEqual((r1["eta_minutes"], r1["eta_source"], r1["eta_is_estimated"]),
                             (27, "city_centroid", True))
            for band in (1, 4):
                filtered = await self.call(client, "search_restaurants", max_price_band=band)
                self.assertEqual(filtered["restaurants"], [r for r in rows if r["price_band"] <= band])
            override = await self.call(client, "search_restaurants", city="  mUmBai  ",
                                       cuisine="south   indian", name_query=" dosa   express 2 ")
            self.assertEqual([r["id"] for r in override["restaurants"]], ["R002"])
            self.assertEqual(await self.call(client, "search_restaurants", name_query="%_"), {"restaurants": []})
            await self.profile("nonveg", lat=13.04221, lng=77.61355)
            near = (await self.call(client, "search_restaurants", name_query="Chaat Hub 1"))["restaurants"][0]
            self.assertEqual((near["eta_minutes"], near["eta_source"], near["eta_is_estimated"]),
                             (5, "user_coordinates", False))
            self.clock.now.return_value = NOON.replace(hour=23)
            self.assertEqual((await self.call(client, "search_restaurants"))["restaurants"], [])
            closed = await self.call(client, "search_restaurants", open_only=False)
            self.assertEqual(len(closed["restaurants"]), 20)
            self.assertFalse(any(r["is_open"] for r in closed["restaurants"]))

    async def test_veg_safe_defaults_and_allergens(self):
        async with self.running(), self.sdk_client(self.token) as client:
            async def eligible(**filters):
                result = await self.call(client, "search_restaurants", name_query="Test Kitchen", **filters)
                return [row["id"] for row in result["restaurants"]]

            await self.profile("nonveg", ["egg", "peanut"], city="Chennai")
            self.assertEqual(await eligible(), ["R901"])
            self.assertEqual(await eligible(veg_safe=True), [])
            await self.profile("veg", ["peanut"])
            self.assertEqual(await eligible(), ["R901"])
            await self.profile("jain", ["peanut"])
            self.assertEqual(await eligible(), [])
            self.assertEqual(await eligible(veg_safe=False), ["R901"])
            await self.profile("jain")
            self.assertEqual(await eligible(), ["R901"])

    async def test_menu_profiles_egg_rule_and_extra_exclusions(self):
        async with self.running(), self.sdk_client(self.token) as client:
            async def ids(**filters):
                result = await self.call(client, "get_menu", restaurant_id="R901", **filters)
                return [d["id"] for d in result["dishes"]]

            all_ids = ["D9001", "D9002", "D9003", "D9004"]
            for diet, count in (("nonveg", 4), ("egg", 3), ("veg", 2), ("jain", 1)):
                await self.profile(diet)
                self.assertEqual(await ids(), all_ids[:count])
                self.assertEqual(await ids(veg_only=False, jain_friendly=False), all_ids[:count])
            await self.profile("nonveg", ["egg"])
            self.assertEqual(await ids(), ["D9001", "D9004"])
            self.assertEqual(await ids(exclude_allergens=["peanut"]), ["D9004"])
            self.assertEqual(await ids(veg_only=True, exclude_allergens=["peanut"]), [])
            await self.profile("egg")
            self.assertEqual(await ids(exclude_allergens=["egg"]), ["D9001"])
            self.assertEqual(await ids(jain_friendly=True), ["D9001"])

    async def test_menu_boundaries_and_closed_restaurant_browsing(self):
        async with self.running(), self.sdk_client(self.token) as client:
            for price, low, high in ((286, 0, 5), (285, 2, 2), (343, 5, 5), (1, 0, 0)):
                menu = await self.call(client, "get_menu", restaurant_id="R001",
                                       max_price=price, spice_min=low, spice_max=high)
                expected = [d["id"] for d in self.dishes if d["restaurant_id"] == "R001"
                            and d["price"] <= price and low <= d["spice_level"] <= high]
                self.assertEqual([d["id"] for d in menu["dishes"]], sorted(expected))
            await self.call(client, "get_menu", "RESTAURANT_NOT_FOUND", restaurant_id="R999")
            self.clock.now.return_value = NOON.replace(hour=9)
            closed = await self.call(client, "get_menu", restaurant_id="R001")
            self.assertEqual(closed["restaurant"], {
                "id": "R001", "name": "Chaat Hub 1", "city": "Bengaluru",
                "open_hours": "10:00-23:00", "is_open": False,
            })
            self.assertEqual(len(closed["dishes"]), 25)

    async def test_untrusted_descriptions_excluded_from_all_four_tools(self):
        flagged = {"R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"}
        records = [r for r in self.restaurants if r["id"] in flagged]
        self.assertEqual(len(records), len(flagged))
        async with self.running(), self.sdk_client(self.token) as client:
            for r in records:
                rid = r["id"]
                search = await self.call(client, "search_restaurants", city=r["city"], name_query=r["name"])
                match = next(row for row in search["restaurants"] if row["id"] == rid)
                self.assertEqual(match["name"], r["name"])
                menu = await self.call(client, "get_menu", restaurant_id=rid)
                self.assertEqual(menu["restaurant"]["name"], r["name"])
                dish = next(d for d in self.dishes if d["restaurant_id"] == rid)
                self.assertEqual(menu["dishes"][0]["name"], dish["name"])
                if r != records[0]:
                    await self.call(client, "add_to_cart", "CART_RESTAURANT_MISMATCH", dish_id=dish["id"])
                added = await self.call(client, "add_to_cart", dish_id=dish["id"], confirm_switch=r != records[0])
                viewed = await self.call(client, "view_cart")
                self.assertEqual(added, viewed)
                self.assertEqual(viewed["restaurant"]["id"], rid)
                # call() independently checks the decoded text against structured content.
                for payload in (search, menu, added, viewed):
                    serialized = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn('"description"', serialized)
                    self.assertFalse(any(row["description"] in serialized for row in records))

    async def test_invalid_search_and_menu_arguments(self):
        async with self.running(), self.sdk_client(self.token) as client:
            for field, typo, suggestion in (("city", "Bengalru", "Bengaluru"), ("cuisine", "Chinse", "Chinese")):
                details = await self.call(client, "search_restaurants", "VALIDATION", **{field: typo})
                self.assertIn(suggestion, details["did_you_mean"])
            for invalid in (
                {"max_price_band": 0}, {"max_price_band": 5}, {"max_price_band": "1"},
                {"open_only": 1}, {"veg_safe": "false"}, {"name_query": "a" * 101},
                {"city": "  "}, {"limit": 2}, {"user_id": str(self.users[1])},
            ):
                await self.call(client, "search_restaurants", "VALIDATION", **invalid)
            await self.call(client, "get_menu", "VALIDATION")
            for invalid in (
                {"restaurant_id": "R01"}, {"max_price": 0}, {"max_price": "300"}, {"spice_min": -1},
                {"spice_max": 6}, {"spice_min": 4, "spice_max": 1}, {"veg_only": 0},
                {"jain_friendly": "no"}, {"exclude_allergens": ["unknown"]},
                {"exclude_allergens": '["egg"]'}, {"user_id": str(self.users[1])},
            ):
                await self.call(client, "get_menu", "VALIDATION", **{"restaurant_id": "R001", **invalid})
            self.assertEqual(get_engine().pool.checkedout(), 0)

    async def test_cart_additive_quantities_budget_and_profile_preservation(self):
        await self.profile("veg", budget_max=343)
        before = await self.snapshot()
        async with self.running(), self.sdk_client(self.token) as client:
            first = await self.call(client, "add_to_cart", dish_id="D0001")
            self.assertEqual(first, {
                "restaurant": {"id": "R001", "name": "Chaat Hub 1", "is_open": True},
                "items": [{"dish_id": "D0001", "name": "Mysore Masala Dosa", "quantity": 1,
                           "unit_price": 343, "veg_type": "veg", "allergens": [], "violations": []}],
                "subtotal": 343, "version": 1, "warnings": [],
            })
            repeated = await self.call(client, "add_to_cart", dish_id="D0001", quantity=49, budget=17150)
            self.assertEqual(repeated["version"], 2)
            self.assertEqual(repeated["subtotal"], 50 * 343)
            self.assertEqual(repeated["items"][0]["quantity"], 50)
            self.assertEqual(repeated["warnings"], [])
            state = await self.snapshot()
            self.assertEqual(state[UserProfile], before[UserProfile])
            self.assertEqual(state[Cart][0]["version"], 2)
            self.assertEqual(state[CartItem][0]["quantity"], 50)
            self.assertEqual(state[CartItem][0]["unit_price_snapshot"], 343)
            await self.call(client, "add_to_cart", "QUANTITY_LIMIT", dish_id="D0001")
            self.assertEqual(await self.snapshot(), state)
            added = await self.call(client, "add_to_cart", dish_id="D0005", quantity=50)
            self.assertEqual(added["subtotal"], 50 * (343 + 286))
            self.assertEqual(added["warnings"][0]["code"], "BUDGET_WARNING")
            self.assertEqual(added["version"], 3)

    async def test_cart_rejects_untrusted_fields_and_invalid_types_before_mutation(self):
        async with self.running(), self.sdk_client(self.token) as client:
            before = await self.snapshot()
            await self.call(client, "add_to_cart", "VALIDATION")
            for key in ("user_id", "restaurant_id", "cart_id", "price", "item_price", "unit_price",
                        "unit_price_snapshot", "subtotal", "total_amount", "status", "version",
                        "cart_version", "ctx", "session", "authorization"):
                await self.call(client, "add_to_cart", "VALIDATION", dish_id="D0001", **{key: 1})
            for quantity in (True, False, 0, -1, 51, 1.5, "2", None):
                await self.call(client, "add_to_cart", "VALIDATION", dish_id="D0001", quantity=quantity)
            for invalid in ({"dish_id": "D1"}, {"budget": 0}, {"budget": "15"}, {"budget": True},
                            {"confirm_switch": "true"}, {"confirm_switch": 1}, {"confirm_switch": None}):
                await self.call(client, "add_to_cart", "VALIDATION", **{"dish_id": "D0001", **invalid})
            for invalid in ({"user_id": str(self.users[1])}, {"cart_id": 1}, {"budget": -1}, {"budget": False}):
                await self.call(client, "view_cart", "VALIDATION", **invalid)
            self.assertEqual(await self.snapshot(), before)

    async def test_first_add_diet_allergen_and_availability_guards(self):
        await self.profile("jain", ["peanut"])
        async with self.running(), self.sdk_client(self.token) as client:
            for dish_id, code in (("D9999", "DISH_NOT_FOUND"), ("D0001", "DIET_VIOLATION"),
                                  ("D0002", "DIET_VIOLATION"), ("D0010", "ALLERGEN_VIOLATION"),
                                  ("D0301", "RESTAURANT_CLOSED")):
                await self.call(client, "add_to_cart", code, dish_id=dish_id)
            await self.profile("nonveg", ["egg"])
            for did in ("D9002", "D9003"):
                details = await self.call(client, "add_to_cart", "ALLERGEN_VIOLATION", dish_id=did)
                self.assertEqual(details["allergens"], ["egg"])
            self.clock.now.return_value = NOON.replace(hour=23)
            await self.call(client, "add_to_cart", "RESTAURANT_CLOSED", dish_id="D0001")
            state = await self.snapshot()
            self.assertEqual(state[Cart], [])
            self.assertEqual(state[CartItem], [])

    async def test_switch_consent_rollback_and_pending_confirmation(self):
        await self.profile("veg", ["peanut"])
        async with self.running(), self.sdk_client(self.token) as client:
            await self.call(client, "add_to_cart", dish_id="D0001")
            await self.pending_confirmation()
            before = await self.snapshot()
            self.assertEqual(before[OrderConfirmation][0]["status"], ConfirmationStatusEnum.PENDING)
            self.assertIsNotNone(before[OrderConfirmation][0]["first_consented_at"])
            detail = await self.call(client, "add_to_cart", "CART_RESTAURANT_MISMATCH", dish_id="D0027")
            self.assertEqual(detail, {"current_restaurant_id": "R001", "requested_restaurant_id": "R002"})
            for did, code in (("D0026", "DIET_VIOLATION"), ("D0031", "ALLERGEN_VIOLATION"),
                              ("D0301", "RESTAURANT_CLOSED"), ("D9999", "DISH_NOT_FOUND")):
                await self.call(client, "add_to_cart", code, dish_id=did, confirm_switch=True)
                self.assertEqual(await self.snapshot(), before)
            # Force a failure after flush, inside the service-owned transaction.
            with patch("app.services.cart_service._build_cart_response", side_effect=RuntimeError("private marker")):
                details = await self.call(client, "add_to_cart", "INTERNAL_ERROR", dish_id="D0027", confirm_switch=True)
                self.assertEqual(details, {})
            self.assertEqual(await self.snapshot(), before)
            result = await self.call(client, "add_to_cart", dish_id="D0027", quantity=2, confirm_switch=True)
            self.assertEqual(result["restaurant"]["id"], "R002")
            self.assertEqual((result["version"], result["subtotal"]), (2, 2 * 341))
            after = await self.snapshot()
            self.assertEqual(after[Cart][0]["id"], before[Cart][0]["id"])
            self.assertEqual(after[Cart][0]["restaurant_id"], "R002")
            self.assertEqual(after[Cart][0]["version"], 2)
            self.assertEqual([row["dish_id"] for row in after[CartItem]], ["D0027"])
            self.assertEqual(after[OrderConfirmation][0]["status"], ConfirmationStatusEnum.EXPIRED)
            for model in (UserProfile, UserAllergen, Order):
                self.assertEqual(after[model], before[model])

    async def test_view_cart_has_no_writes_for_missing_empty_or_populated_cart(self):
        async with self.running(), self.sdk_client(self.token) as client:
            for version in (0, 7):
                if version:
                    async with self.database() as session:
                        session.add(Cart(user_id=self.users[0], version=version))
                before = await self.snapshot()
                self.assertEqual(await self.call(client, "view_cart"), {
                    "restaurant": None, "items": [], "warnings": [], "subtotal": 0, "version": version,
                })
                self.assertEqual(await self.snapshot(), before)
            await self.call(client, "add_to_cart", dish_id="D0010")
            await self.call(client, "add_to_cart", dish_id="D0001")
            await self.pending_confirmation()
            await self.profile("jain", ["peanut"], budget_max=100)
            # Simulate an earlier price snapshot, leaving the catalog unchanged.
            async with self.database() as session:
                cart_id = await session.scalar(select(Cart.id).where(Cart.user_id == self.users[0]))
                await session.execute(update(CartItem).where(
                    CartItem.cart_id == cart_id, CartItem.dish_id == "D0001"
                ).values(unit_price_snapshot=99))
            before = await self.snapshot()
            viewed = await self.call(client, "view_cart")
            self.assertEqual([i["dish_id"] for i in viewed["items"]], ["D0001", "D0010"])
            self.assertEqual(viewed["items"][0]["unit_price"], 99)
            self.assertEqual(viewed["subtotal"], 99 + 228)
            self.assertEqual(viewed["version"], 9)
            self.assertEqual(viewed["warnings"][0]["code"], "BUDGET_WARNING")
            self.assertEqual(viewed["items"][0]["violations"][0]["code"], "DIET_VIOLATION")
            self.assertEqual(viewed["items"][1]["violations"][0]["code"], "ALLERGEN_VIOLATION")
            self.assertEqual((await self.call(client, "view_cart", budget=327))["warnings"], [])
            self.assertEqual(await self.snapshot(), before)

    async def test_concurrent_profile_eligibility_menus_and_carts_in_both_modes(self):
        await self.profile("jain", ["peanut"], city="Chennai")
        await self.profile("nonveg", city="Mumbai", index=1)

        async def exercise(token, mode, dish_id):
            async with self.sdk_client(token, mode) as client:
                rows = (await self.call(client, "search_restaurants"))["restaurants"]
                safe = await self.call(client, "search_restaurants", city="Chennai",
                                       name_query="Test Kitchen", veg_safe=True)
                menu = await self.call(client, "get_menu", restaurant_id="R901")
                added = await self.call(client, "add_to_cart", dish_id=dish_id)
                self.assertEqual(added, await self.call(client, "view_cart"))
                self.assertEqual([i["dish_id"] for i in added["items"]], [dish_id])
                return ({r["city"] for r in rows}, [r["id"] for r in safe["restaurants"]],
                        [d["id"] for d in menu["dishes"]], added["subtotal"])

        async with self.running():
            for quantity, mode in enumerate(("legacy", "auto"), start=1):
                first, second = await asyncio.gather(
                    exercise(self.token, mode, "D0005"), exercise(self.other, mode, "D0026")
                )
                self.assertEqual(first, ({"Chennai"}, [], [], 286 * quantity))
                price = next(d["price"] for d in self.dishes if d["id"] == "D0026")
                self.assertEqual(second, ({"Mumbai"}, ["R901"], ["D9001", "D9002", "D9003", "D9004"],
                                          price * quantity))
            state = await self.snapshot()
            owner = {row["id"]: row["user_id"] for row in state[Cart]}
            self.assertEqual({owner[i["cart_id"]]: i["dish_id"] for i in state[CartItem]},
                             dict(zip(self.users, ("D0005", "D0026"))))
            self.assertEqual(get_engine().pool.checkedout(), 0)

    async def test_session_ownership_and_replacement_on_real_mutation(self):
        async with self.running() as http:
            headers = await self.initialize(http)
            del headers["Authorization"]
            body = {
                "jsonrpc": "2.0", "method": "tools/call", "id": 10,
                "params": {"name": "add_to_cart", "arguments": {"dish_id": "D0001"}},
            }
            before = await self.snapshot()
            for credentials in ({}, bearer("invalid"), bearer(self.signed_token(exp=1))):
                response = await http.post("/mcp", headers={**headers, **credentials}, json=body)
                self.assert_unauthenticated(response)
            denied = await http.post("/mcp", headers={**headers, **bearer(self.other)}, json=body)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["error"]["code"], "FORBIDDEN")
            self.assertEqual(await self.snapshot(), before)
            replaced = await http.post("/mcp", headers={**headers, **bearer(self.signed_token())}, json=body)
            self.assertEqual(message(replaced)["result"]["structuredContent"]["subtotal"], 343)
            state = await self.snapshot()
            self.assertEqual([r["user_id"] for r in state[Cart]], [self.users[0]])

    async def test_rest_parity_on_same_catalog_profile_and_cart(self):
        await self.profile("veg", ["peanut"])
        headers = bearer(self.token)
        async with self.running() as http, self.sdk_client(self.token, "legacy") as client:
            rest = (await http.get("/api/restaurants", headers=headers)).json()["restaurants"]
            search = await self.call(client, "search_restaurants")
            self.assertTrue(all("description" in r for r in rest))
            self.assertEqual(search["restaurants"], [
                {k: v for k, v in row.items() if k != "description"} for row in rest
            ])
            menu = await self.call(client, "get_menu", restaurant_id="R001", max_price=286)
            rest_menu = (await http.get("/api/restaurants/R001/menu?max_price=286", headers=headers)).json()
            self.assertEqual(set(rest_menu["restaurant"]), {"id", "name", "is_open"})
            self.assertEqual(rest_menu["dishes"], menu["dishes"])
            added = await self.call(client, "add_to_cart", dish_id="D0001")
            self.assertEqual(added, (await http.get("/api/cart", headers=headers)).json())
            rest_add = await http.post("/api/cart/items", headers=headers, json={"dish_id": "D0005"})
            self.assertEqual(rest_add.status_code, 201)
            self.assertEqual(rest_add.json(), await self.call(client, "view_cart"))
            rejected = await http.post("/api/cart/items", headers=headers, json={"dish_id": "D0010"})
            self.assertEqual(rejected.json()["error"]["code"], "ALLERGEN_VIOLATION")
            await self.call(client, "add_to_cart", "ALLERGEN_VIOLATION", dish_id="D0010")
            self.assertEqual(get_engine().pool.checkedout(), 0)
