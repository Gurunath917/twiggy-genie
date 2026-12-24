import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import delete, event, update

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.db.session import get_engine, get_session_factory  # noqa: E402
from app.models import (  # noqa: E402
    Cart, CartItem, Dish, DishAllergen, Order, OrderConfirmation, OrderEvent,
    OrderItem, OrderStatusEnum, Restaurant, VegTypeEnum,
)
from app.services.order_service import transition_order_status  # noqa: E402
from tests.test_mcp_foundation import bearer, verify_target  # noqa: E402
from tests.test_mcp_tools import MCPCommerceCase, NOON  # noqa: E402

ORDER_FIELDS = {
    "id", "restaurant_id", "status", "total_amount", "eta_minutes",
    "eta_source", "eta_is_estimated", "placed_at",
}


class TestMCPOrders(MCPCommerceCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Order availability also receives the DB timestamp. Fix only the IST
        # opening-hours clock, leaving consent and expiry on PostgreSQL time.
        self.enterContext(patch("app.services.availability.resolve_ist_now", return_value=NOON))

    async def edit_kitchen(self, *, price=100, kind=VegTypeEnum.VEG, opened=True):
        """Only alter synthetic fixtures, never the seeded dataset records."""
        async with self.database() as session:
            await session.execute(update(Restaurant).where(Restaurant.id == "R901").values(is_open=opened))
            await session.execute(update(Dish).where(Dish.id == "D9001").values(price=price, veg_type=kind))

    async def consent(self, http, preview, step=1, token=None):
        response = await http.post(
            f"/api/orders/confirmations/{preview['confirmation_id']}/consent",
            headers=bearer(token or self.token),
            json={
                "step": step, "order_fingerprint": preview["order_fingerprint"],
                "total_amount": preview["total_amount"],
            },
        )
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["confirmation_id"], preview["confirmation_id"])
        self.assertEqual(result["step"], step)
        self.assertTrue(result["consented"])
        self.assertEqual(result["ready_to_place"], step == 2 or preview["total_amount"] <= 2000)

    async def approved(self, http, client, dish_id="D0001"):
        await self.call(client, "add_to_cart", dish_id=dish_id)
        preview = await self.call(client, "preview_order")
        await self.consent(http, preview)
        return preview["confirmation_id"]

    async def advance(self, order_id, status):
        """Use the existing internal service only to arrange tracking test states."""
        async with get_session_factory()() as session:
            await verify_target(session)
            await session.rollback()
            await transition_order_status(session, UUID(order_id), OrderStatusEnum(status), note="internal note")

    async def test_order_arguments_are_strict_and_cannot_confer_consent(self):
        async with self.running(), self.sdk_client(self.token) as client:
            await self.call(client, "add_to_cart", dish_id="D0001")
            preview = await self.call(client, "preview_order")
            cid = preview["confirmation_id"]
            before = await self.snapshot()
            for budget in (0, -1, 1.5, "300", True, 2**31):
                await self.call(client, "preview_order", "VALIDATION", budget=budget)
            for name, field in (("place_order", "confirmation_id"), ("track_order", "order_id"),
                                ("cancel_order", "order_id")):
                await self.call(client, name, "VALIDATION")
                for value in (None, False, 123, "invalid", UUID(cid).hex, "{" + cid + "}"):
                    await self.call(client, name, "VALIDATION", **{field: value})
            for field in ("user_id", "cart_id", "restaurant_id", "total_amount", "price",
                          "delivery_lat", "delivery_lng", "status", "confirmed", "consent",
                          "approval", "second_consent", "order_fingerprint"):
                await self.call(client, "place_order", "VALIDATION", confirmation_id=cid, **{field: True})
            for reason in (False, 1, "x" * 256, "bad\x00note"):
                await self.call(client, "cancel_order", "VALIDATION", order_id=cid, reason=reason)
            await self.call(client, "place_order", "CONSENT_REQUIRED", confirmation_id=cid)
            self.assertEqual(await self.snapshot(), before)

    async def test_preview_refresh_supersession_budget_and_expiration(self):
        self.addAsyncCleanup(self.edit_kitchen)
        await self.profile("veg", budget_max=180, lat=13, lng=80)
        async with self.running() as http, self.sdk_client(self.token) as client:
            await self.call(client, "preview_order", "EMPTY_CART")
            cart = await self.call(client, "add_to_cart", dish_id="D9001", quantity=2)
            await self.edit_kitchen(price=150)
            first = await self.call(client, "preview_order")
            self.assertEqual(first["items"], [{"dish_id": "D9001", "quantity": 2, "unit_price": 150}])
            self.assertEqual(first["total_amount"], 300)
            self.assertEqual(first["warnings"][0]["code"], "BUDGET_WARNING")
            self.assertEqual((first["eta_minutes"], first["eta_source"], first["eta_is_estimated"]),
                             (15, "user_coordinates", False))
            self.assertEqual(first["consent_url"], "/orders/confirm/" + first["confirmation_id"])
            self.assertEqual(first["expires_in_seconds"], 300)
            self.assertRegex(first["order_fingerprint"], r"^[0-9a-f]{64}$")
            state = await self.snapshot()
            self.assertEqual(state[CartItem][0]["unit_price_snapshot"], 150)
            self.assertEqual(state[Cart][0]["version"], cart["version"] + 1)
            confirmation, = state[OrderConfirmation]
            self.assertEqual(confirmation["cart_version"], state[Cart][0]["version"])
            self.assertEqual(confirmation["expires_at"] - confirmation["created_at"], timedelta(seconds=300))
            self.assertEqual(datetime.fromisoformat(first["expires_at"]), confirmation["expires_at"])
            for field in ("first_consented_at", "second_consented_at", "consent_channel", "order_id"):
                self.assertIsNone(confirmation[field])
            for table in (Order, OrderItem, OrderEvent):
                self.assertEqual(state[table], [])
            await self.consent(http, first)
            second = await self.call(client, "preview_order", budget=300)
            self.assertEqual(second["warnings"], [])
            self.assertEqual(second["order_fingerprint"], first["order_fingerprint"])
            self.assertNotEqual(second["confirmation_id"], first["confirmation_id"])
            await self.call(client, "place_order", "CONFIRMATION_EXPIRED", confirmation_id=first["confirmation_id"])
            await self.call(client, "place_order", "CONSENT_REQUIRED", confirmation_id=second["confirmation_id"])
            async with self.database() as session:
                past = datetime.now(timezone.utc) - timedelta(minutes=10)
                await session.execute(update(OrderConfirmation).where(
                    OrderConfirmation.confirmation_id == UUID(second["confirmation_id"])
                ).values(created_at=past, expires_at=past + timedelta(seconds=300)))
            await self.call(client, "place_order", "CONFIRMATION_EXPIRED", confirmation_id=second["confirmation_id"])
            self.assertEqual((await self.snapshot())[Order], [])

    async def test_explicit_rest_consent_thresholds_and_replay(self):
        self.addAsyncCleanup(self.edit_kitchen)
        async with self.running() as http, self.sdk_client(self.token, "legacy") as client:
            for count, total in enumerate((1999, 2000, 2001), start=1):
                await self.edit_kitchen(price=total)
                await self.call(client, "add_to_cart", dish_id="D9001")
                preview = await self.call(client, "preview_order")
                cid = preview["confirmation_id"]
                self.assertEqual(preview["total_amount"], total)
                self.assertIs(preview["requires_second_confirmation"], total > 2000)
                await self.call(client, "place_order", "CONSENT_REQUIRED", confirmation_id=cid)
                await self.consent(http, preview)
                if total > 2000:
                    await self.call(client, "place_order", "SECOND_CONSENT_REQUIRED", confirmation_id=cid)
                    self.assertEqual(len((await self.snapshot())[Order]), count - 1)
                    await self.consent(http, preview, 2)
                placed = await self.call(client, "place_order", confirmation_id=cid)
                self.assertEqual(placed["order"]["total_amount"], total)
                await self.call(client, "place_order", "CONFIRMATION_REPLAYED", confirmation_id=cid)
                state = await self.snapshot()
                self.assertEqual(len(state[Order]), count)
                row = next(c for c in state[OrderConfirmation] if str(c["confirmation_id"]) == cid)
                self.assertEqual(row["consent_channel"], "rest_consent")
                self.assertIsNotNone(row["first_consented_at"])
                self.assertEqual(row["second_consented_at"] is not None, total > 2000)

    async def test_cart_profile_and_price_freshness(self):
        self.addAsyncCleanup(self.edit_kitchen)
        async with self.running() as http, self.sdk_client(self.token) as client:
            cid = await self.approved(http, client, "D9001")
            async with self.database() as session:
                await session.execute(update(Cart).where(Cart.user_id == self.users[0]).values(
                    version=Cart.version + 1
                ))
            await self.call(client, "place_order", "CART_CHANGED", confirmation_id=cid)
            preview = await self.call(client, "preview_order")
            await self.consent(http, preview)
            await self.profile("nonveg", address_line="Changed delivery address")
            await self.call(client, "place_order", "CONFIRMATION_STALE", confirmation_id=preview["confirmation_id"])
            preview = await self.call(client, "preview_order")
            await self.consent(http, preview)
            await self.edit_kitchen(price=110)
            await self.call(client, "place_order", "CONFIRMATION_STALE", confirmation_id=preview["confirmation_id"])
            preview = await self.call(client, "preview_order")
            await self.consent(http, preview)
            await self.call(client, "add_to_cart", dish_id="D9001")
            await self.call(client, "place_order", "CONFIRMATION_EXPIRED", confirmation_id=preview["confirmation_id"])
            self.assertEqual((await self.snapshot())[Order], [])

    async def test_preview_and_placement_recheck_live_guards(self):
        self.addAsyncCleanup(self.edit_kitchen)
        await self.profile("veg", ["egg"])
        async with self.running() as http, self.sdk_client(self.token) as client:
            cid = await self.approved(http, client, "D9001")

            async def blocked(code):
                before = await self.snapshot()
                await self.call(client, "preview_order", code)
                await self.call(client, "place_order", code, confirmation_id=cid)
                self.assertEqual(await self.snapshot(), before)

            await self.edit_kitchen(opened=False)
            await blocked("RESTAURANT_CLOSED")
            await self.edit_kitchen(kind=VegTypeEnum.NONVEG)
            await blocked("DIET_VIOLATION")
            await self.edit_kitchen()
            async with self.database() as session:
                session.add(DishAllergen(dish_id="D9001", allergen_code="egg"))
            try:
                await blocked("ALLERGEN_VIOLATION")
            finally:
                async with self.database() as session:
                    await session.execute(delete(DishAllergen).where(
                        DishAllergen.dish_id == "D9001", DishAllergen.allergen_code == "egg"
                    ))

    async def test_full_journey_and_read_only_tracking_in_both_protocol_modes(self):
        async with self.running() as http:
            for mode, token in (("legacy", self.token), ("auto", self.other)):
                async with self.sdk_client(token, mode) as client:
                    search = await self.call(client, "search_restaurants", name_query="Chaat Hub 1")
                    rid = search["restaurants"][0]["id"]
                    self.assertEqual(rid, "R001")
                    menu = await self.call(client, "get_menu", restaurant_id=rid)
                    dish = menu["dishes"][0]
                    self.assertEqual(dish["id"], "D0001")
                    added = await self.call(client, "add_to_cart", dish_id=dish["id"], quantity=2)
                    self.assertEqual(await self.call(client, "view_cart"), added)
                    preview = await self.call(client, "preview_order")
                    self.assertEqual(preview["total_amount"], 686)
                    self.assertEqual((preview["eta_minutes"], preview["eta_source"], preview["eta_is_estimated"]),
                                     (37, "city_centroid", True))
                    self.assertNotIn("restaurant", preview)
                    self.assertNotIn("cart_version", preview)
                    await self.consent(http, preview, token=token)
                    placed = await self.call(client, "place_order", confirmation_id=preview["confirmation_id"])
                    order = placed["order"]
                    self.assertEqual(set(order), ORDER_FIELDS)
                    self.assertEqual(order["status"], "PLACED")
                    self.assertEqual((order["total_amount"], order["eta_minutes"]), (686, 37))
                    oid = order["id"]
                    before = await self.snapshot()
                    tracked = await self.call(client, "track_order", order_id=oid)
                    self.assertEqual(tracked, {"order": order, "events": [{
                        "from_status": None, "to_status": "PLACED", "occurred_at": order["placed_at"]
                    }]})
                    self.assertEqual(await self.snapshot(), before)
                    cancelled = await self.call(client, "cancel_order", order_id=oid, reason="x" * 255)
                    self.assertEqual(cancelled, {"order": {**order, "status": "CANCELLED"}})
                    tracked = await self.call(client, "track_order", order_id=oid)
                    self.assertEqual(tracked["order"], cancelled["order"])
                    self.assertEqual([e["to_status"] for e in tracked["events"]], ["PLACED", "CANCELLED"])
                    self.assertEqual(tracked["events"][1]["from_status"], "PLACED")
                    for entry in tracked["events"]:
                        self.assertEqual(set(entry), {"from_status", "to_status", "occurred_at"})
                    await self.call(client, "cancel_order", "INVALID_STATE_TRANSITION", order_id=oid)
            state = await self.snapshot()
            self.assertEqual({o["user_id"] for o in state[Order]}, set(self.users))
            self.assertEqual(len(state[OrderEvent]), 4)

    async def test_injected_failure_rolls_back_claim_order_and_cart(self):
        async with self.running() as http, self.sdk_client(self.token) as client:
            cid = await self.approved(http, client)
            before = await self.snapshot()
            injected = []

            def after_delete(_conn, _cursor, statement, *_args):
                # This DELETE follows the order, item, event and confirmation writes.
                if statement.strip().lower().startswith("delete from cart_items"):
                    injected.append(True)
                    raise RuntimeError("private rollback marker")

            engine = get_engine().sync_engine
            event.listen(engine, "after_cursor_execute", after_delete)
            try:
                failure = await client.call_tool("place_order", {"confirmation_id": cid})
            finally:
                event.remove(engine, "after_cursor_execute", after_delete)
            self.assertEqual(injected, [True])
            self.assertTrue(failure.is_error)
            self.assertEqual(failure.structured_content["error"]["code"], "INTERNAL_ERROR")
            self.assertNotIn("private rollback marker", str(failure))
            self.assertEqual(await self.snapshot(), before)
            await self.call(client, "place_order", confirmation_id=cid)
            self.assertEqual(len((await self.snapshot())[Order]), 1)

    async def test_concurrent_placement_and_cancellation_single_effect(self):
        async with (
            self.running() as http,
            self.sdk_client(self.token, "legacy") as first,
            self.sdk_client(self.token, "auto") as second,
        ):
            async def race(name, args, rejected):
                pair = await asyncio.gather(first.call_tool(name, args), second.call_tool(name, args))
                self.assertCountEqual([r.is_error for r in pair], [True, False])
                failure = next(r for r in pair if r.is_error)
                self.assertEqual(failure.structured_content["error"]["code"], rejected)
                return next(r.structured_content["order"] for r in pair if not r.is_error)

            cid = await self.approved(http, first)
            before = await self.snapshot()
            order = await race("place_order", {"confirmation_id": cid}, "CONFIRMATION_REPLAYED")
            oid = UUID(order["id"])
            state = await self.snapshot()
            persisted, = state[Order]
            self.assertEqual((persisted["id"], persisted["user_id"], persisted["confirmation_id"]),
                             (oid, self.users[0], UUID(cid)))
            self.assertEqual(persisted["total_amount"], 343)
            self.assertEqual(persisted["placed_at"], datetime.fromisoformat(order["placed_at"]))
            item, = state[OrderItem]
            self.assertEqual((item["order_id"], item["dish_id"], item["dish_name"], item["quantity"], item["unit_price"]),
                             (oid, "D0001", "Mysore Masala Dosa", 1, 343))
            initial, = state[OrderEvent]
            self.assertEqual((initial["order_id"], initial["from_status"], initial["to_status"]), (oid, None, "PLACED"))
            confirmation, = state[OrderConfirmation]
            self.assertEqual((confirmation["status"], confirmation["order_id"]), ("CONSUMED", oid))
            self.assertIsNotNone(confirmation["consumed_at"])
            self.assertEqual(state[CartItem], [])
            self.assertIsNone(state[Cart][0]["restaurant_id"])
            self.assertEqual(state[Cart][0]["version"], before[Cart][0]["version"] + 1)
            cancelled = await race("cancel_order", {"order_id": str(oid)}, "INVALID_STATE_TRANSITION")
            self.assertEqual(cancelled, {**order, "status": "CANCELLED"})
            after = await self.snapshot()
            self.assertEqual([e["to_status"] for e in after[OrderEvent]], ["PLACED", "CANCELLED"])
            self.assertEqual(after[OrderEvent][0], initial)
            self.assertEqual(after[OrderConfirmation], state[OrderConfirmation])
            self.assertEqual(after[OrderItem], state[OrderItem])
            self.assertEqual(get_engine().pool.checkedout(), 0)

    async def test_cross_user_and_unknown_confirmations_and_orders(self):
        async with (
            self.running() as http,
            self.sdk_client(self.token) as owner,
            self.sdk_client(self.other) as other,
        ):
            cid = await self.approved(http, owner)
            await self.call(other, "place_order", "CONFIRMATION_INVALID", confirmation_id=cid)
            await self.call(owner, "place_order", "CONFIRMATION_INVALID", confirmation_id=str(uuid4()))
            placed = await self.call(owner, "place_order", confirmation_id=cid)
            oid = placed["order"]["id"]
            before = await self.snapshot()
            for name in ("track_order", "cancel_order"):
                forbidden, unknown = await asyncio.gather(
                    self.call(other, name, "ORDER_NOT_FOUND", order_id=oid),
                    self.call(owner, name, "ORDER_NOT_FOUND", order_id=str(uuid4())),
                )
                self.assertEqual(forbidden, unknown)
            self.assertEqual(await self.snapshot(), before)

    async def test_accepted_cancellation_preserves_new_cart_and_snapshots(self):
        async with self.running() as http, self.sdk_client(self.token) as client:
            cid = await self.approved(http, client)
            placed = await self.call(client, "place_order", confirmation_id=cid)
            oid = placed["order"]["id"]
            await self.advance(oid, "ACCEPTED")
            cart = await self.call(client, "add_to_cart", dish_id="D0027", quantity=3)
            await self.call(client, "preview_order")
            before = await self.snapshot()
            cancelled = await self.call(client, "cancel_order", order_id=oid)
            self.assertEqual(cancelled["order"], {**placed["order"], "status": "CANCELLED"})
            self.assertEqual(await self.call(client, "view_cart"), cart)
            after = await self.snapshot()
            for table in (Cart, CartItem, OrderItem, OrderConfirmation):
                self.assertEqual(after[table], before[table])
            self.assertEqual(after[OrderEvent][:-1], before[OrderEvent])
            final = after[OrderEvent][-1]
            self.assertEqual((final["from_status"], final["to_status"]), ("ACCEPTED", "CANCELLED"))
            self.assertIsNone(final["note"])

    async def test_late_cancellation_and_chronological_public_timeline(self):
        async with self.running() as http, self.sdk_client(self.token) as client:
            cid = await self.approved(http, client)
            placed = await self.call(client, "place_order", confirmation_id=cid)
            oid = placed["order"]["id"]
            sequence = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
            for status in sequence[1:]:
                await self.advance(oid, status)
                if status != "ACCEPTED":
                    before = await self.snapshot()
                    await self.call(client, "cancel_order", "INVALID_STATE_TRANSITION", order_id=oid)
                    self.assertEqual(await self.snapshot(), before)
            tracked = await self.call(client, "track_order", order_id=oid)
            self.assertEqual(tracked["order"], {**placed["order"], "status": "DELIVERED"})
            self.assertEqual([e["to_status"] for e in tracked["events"]], sequence)
            times = [datetime.fromisoformat(e["occurred_at"]) for e in tracked["events"]]
            self.assertEqual(times, sorted(times))
            self.assertNotIn("internal note", str(tracked))
