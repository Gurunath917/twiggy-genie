"""Deterministic tests for the automatic order status simulator (M8.3D).

Uses injectable UTC timestamps and fast lifespan intervals (zero 90-second waits)
against the isolated disposable database ``twiggy_genie_m12_test`` only.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import delete, select, update

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.core.errors import AppError  # noqa: E402
from app.core.rate_limit import auth_rate_limiter  # noqa: E402
from app.core.security import decode_access_token  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    Cart,
    CartItem,
    Order,
    OrderConfirmation,
    OrderEvent,
    OrderItem,
    OrderStatusEnum,
    User,
)
from app.schemas.order import OrderCancelRequest  # noqa: E402
from app.services.order_service import cancel_order, get_order_detail  # noqa: E402
from app.services.order_simulator import (  # noqa: E402
    OrderStatusSimulator,
    SimulatorSchedule,
    tick_order_simulator_once,
)
from tests.test_mcp_foundation import URL, bearer, verify_target  # noqa: E402
from tests.test_mcp_tools import MCPCommerceCase, NOON  # noqa: E402


class TestOrderSimulatorUnit(unittest.TestCase):
    def test_schedule_defaults_and_monotonic_validation(self):
        s = SimulatorSchedule()
        self.assertEqual(
            (s.accepted_seconds, s.preparing_seconds, s.out_for_delivery_seconds, s.delivered_seconds),
            (10, 25, 50, 90),
        )
        self.assertEqual(s.next_stage(OrderStatusEnum.PLACED), (OrderStatusEnum.ACCEPTED, 10))
        self.assertEqual(s.next_stage(OrderStatusEnum.ACCEPTED), (OrderStatusEnum.PREPARING, 25))
        self.assertEqual(s.next_stage(OrderStatusEnum.PREPARING), (OrderStatusEnum.OUT_FOR_DELIVERY, 50))
        self.assertEqual(s.next_stage(OrderStatusEnum.OUT_FOR_DELIVERY), (OrderStatusEnum.DELIVERED, 90))
        self.assertIsNone(s.next_stage(OrderStatusEnum.DELIVERED))
        self.assertIsNone(s.next_stage(OrderStatusEnum.CANCELLED))

        with self.assertRaises(ValueError):
            SimulatorSchedule(accepted_seconds=30, preparing_seconds=20)
        with self.assertRaises(ValueError):
            SimulatorSchedule(accepted_seconds=-1)
        with self.assertRaises(ValueError):
            Settings(
                database_url="postgresql+asyncpg://u:p@localhost:5433/twiggy_genie_m12_test",
                order_simulator_accepted_seconds=30,
                order_simulator_preparing_seconds=10,
            )


class TestOrderSimulatorIntegration(MCPCommerceCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.created_user_ids: list[UUID] = []
        self.addAsyncCleanup(self._cleanup_created_users)
        self.enterContext(
            patch("app.services.availability.resolve_ist_now", return_value=NOON)
        )
        self.enterContext(patch.dict(os.environ, {"ORDER_SIMULATOR_ENABLED": "false"}))
        get_settings.cache_clear()
        auth_rate_limiter.clear()
        self.addCleanup(auth_rate_limiter.clear)

    async def _cleanup_created_users(self):
        if not self.created_user_ids:
            return
        async with db_session.get_session_factory().begin() as session:
            await verify_target(session)
            await session.execute(
                update(OrderConfirmation)
                .where(OrderConfirmation.user_id.in_(self.created_user_ids))
                .values(order_id=None)
            )
            oids = (
                (
                    await session.execute(
                        select(Order.id).where(Order.user_id.in_(self.created_user_ids))
                    )
                )
                .scalars()
                .all()
            )
            if oids:
                await session.execute(delete(OrderEvent).where(OrderEvent.order_id.in_(oids)))
                await session.execute(delete(OrderItem).where(OrderItem.order_id.in_(oids)))
                await session.execute(delete(Order).where(Order.id.in_(oids)))
            await session.execute(
                delete(OrderConfirmation).where(
                    OrderConfirmation.user_id.in_(self.created_user_ids)
                )
            )
            cids = (
                (
                    await session.execute(
                        select(Cart.id).where(Cart.user_id.in_(self.created_user_ids))
                    )
                )
                .scalars()
                .all()
            )
            if cids:
                await session.execute(delete(CartItem).where(CartItem.cart_id.in_(cids)))
                await session.execute(delete(Cart).where(Cart.id.in_(cids)))
            await session.execute(delete(User).where(User.id.in_(self.created_user_ids)))

    async def _place_order_via_rest(
        self, http, *, city: str = "Bengaluru", placed_at: datetime | None = None
    ) -> tuple[str, UUID, UUID]:
        tok_resp = await http.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": ["peanut"], "city": city, "budget": 500},
        )
        self.assertEqual(tok_resp.status_code, 200, tok_resp.text)
        token = tok_resp.json()["token"]
        uid = decode_access_token(token)
        self.created_user_ids.append(uid)

        r_add = await http.post(
            "/api/cart/items", headers=bearer(token), json={"dish_id": "D0001", "quantity": 1}
        )
        self.assertEqual(r_add.status_code, 201, r_add.text)
        preview = (
            await http.post("/api/orders/preview", headers=bearer(token), json={})
        ).json()
        r_con = await http.post(
            f"/api/orders/confirmations/{preview['confirmation_id']}/consent",
            headers=bearer(token),
            json={
                "step": 1,
                "order_fingerprint": preview["order_fingerprint"],
                "total_amount": preview["total_amount"],
            },
        )
        self.assertEqual(r_con.status_code, 200, r_con.text)
        order_resp = await http.post(
            "/api/orders",
            headers=bearer(token),
            json={"confirmation_id": preview["confirmation_id"]},
        )
        self.assertEqual(order_resp.status_code, 201, order_resp.text)
        oid = UUID(order_resp.json()["order"]["id"])
        if placed_at is not None:
            async with self.database() as session:
                await session.execute(
                    update(Order)
                    .where(Order.id == oid)
                    .values(placed_at=placed_at, updated_at=placed_at)
                )
                await session.execute(
                    update(OrderEvent)
                    .where(OrderEvent.order_id == oid, OrderEvent.from_status.is_(None))
                    .values(occurred_at=placed_at)
                )
        return token, uid, oid

    async def _raw_events(self, oid: UUID) -> list[OrderEvent]:
        async with self.database() as session:
            return list(
                (
                    await session.execute(
                        select(OrderEvent)
                        .where(OrderEvent.order_id == oid)
                        .order_by(OrderEvent.occurred_at.asc(), OrderEvent.id.asc())
                    )
                )
                .scalars()
                .all()
            )

    async def test_stepwise_lifecycle_no_premature_progression_and_immutability(self):
        base = datetime(2026, 6, 15, 6, 30, 0, tzinfo=timezone.utc)
        sf = db_session.get_session_factory()
        async with self.running() as http:
            token, uid, oid = await self._place_order_via_rest(http, placed_at=base)

            # Before 10s -> stays PLACED
            res0 = await tick_order_simulator_once(sf, now=base + timedelta(seconds=9))
            self.assertEqual(res0.transitioned, 0)
            self.assertEqual((await self._raw_events(oid))[-1].to_status, OrderStatusEnum.PLACED)

            # Step-by-step exact offsets: 10s, 25s, 50s, 90s (and verify no premature jump)
            for premature_s, due_s, expected in (
                (9, 10, OrderStatusEnum.ACCEPTED),
                (24, 25, OrderStatusEnum.PREPARING),
                (49, 50, OrderStatusEnum.OUT_FOR_DELIVERY),
                (89, 90, OrderStatusEnum.DELIVERED),
            ):
                await tick_order_simulator_once(sf, now=base + timedelta(seconds=premature_s))
                evs_before = await self._raw_events(oid)
                self.assertNotEqual(evs_before[-1].to_status, expected)

                res = await tick_order_simulator_once(sf, now=base + timedelta(seconds=due_s))
                self.assertEqual(res.transitioned, 1)
                evs_after = await self._raw_events(oid)
                self.assertEqual(evs_after[-1].to_status, expected)

            # Duplicate tick & terminal immutability
            res_dup = await tick_order_simulator_once(sf, now=base + timedelta(seconds=300))
            self.assertEqual(res_dup.transitioned, 0)
            evs = await self._raw_events(oid)
            self.assertEqual(
                [(e.from_status, e.to_status) for e in evs],
                [
                    (None, OrderStatusEnum.PLACED),
                    (OrderStatusEnum.PLACED, OrderStatusEnum.ACCEPTED),
                    (OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING),
                    (OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY),
                    (OrderStatusEnum.OUT_FOR_DELIVERY, OrderStatusEnum.DELIVERED),
                ],
            )
            # Chronological monotonic timestamps; internal note never leaked in REST/MCP
            for i in range(len(evs) - 1):
                self.assertLessEqual(evs[i].occurred_at, evs[i + 1].occurred_at)

            # REST vs MCP tracking consistency
            rest_det = (await http.get(f"/api/orders/{oid}", headers=bearer(token))).json()
            self.assertEqual(rest_det["order"]["status"], "DELIVERED")
            self.assertEqual(len(rest_det["events"]), 5)
            self.assertNotIn("Simulated", str(rest_det))
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=self.app), headers=bearer(token)
            ) as mcp_http:
                async with Client(
                    streamable_http_client(URL, http_client=mcp_http),
                    mode="auto",
                    read_timeout_seconds=5,
                ) as client:
                    mcp_det = (
                        await client.call_tool("track_order", {"order_id": str(oid)})
                    ).structured_content
            self.assertEqual(mcp_det["order"]["status"], rest_det["order"]["status"])
            self.assertEqual(len(mcp_det["events"]), len(rest_det["events"]))
            self.assertEqual(
                [e["to_status"] for e in mcp_det["events"]],
                [e["to_status"] for e in rest_det["events"]],
            )
            self.assertNotIn("Simulated", str(mcp_det))

    async def test_restart_recovery_catchup_preserves_intermediate_events_and_no_backdating(self):
        base = datetime(2026, 6, 15, 6, 30, 0, tzinfo=timezone.utc)
        catchup_now = base + timedelta(seconds=120)
        sf = db_session.get_session_factory()
        async with self.running() as http:
            token, uid, oid = await self._place_order_via_rest(http, placed_at=base)
            # Simulate process restart well after 90s elapsed: single tick catches up every stage
            res = await tick_order_simulator_once(sf, now=catchup_now)
            self.assertEqual(res.transitioned, 4)
            evs = await self._raw_events(oid)
            self.assertEqual(
                [e.to_status for e in evs],
                [
                    OrderStatusEnum.PLACED,
                    OrderStatusEnum.ACCEPTED,
                    OrderStatusEnum.PREPARING,
                    OrderStatusEnum.OUT_FOR_DELIVERY,
                    OrderStatusEnum.DELIVERED,
                ],
            )
            # Actual transition timestamps are catchup_now (never fabricated past offsets)
            for ev in evs[1:]:
                self.assertEqual(ev.occurred_at, catchup_now)

            # Equal-timestamp catch-up ordering must remain deterministic across REST & MCP
            rest_det = (await http.get(f"/api/orders/{oid}", headers=bearer(token))).json()
            expected_chain = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
            self.assertEqual([e["to_status"] for e in rest_det["events"]], expected_chain)
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=self.app), headers=bearer(token)
            ) as mcp_http:
                async with Client(
                    streamable_http_client(URL, http_client=mcp_http),
                    mode="auto",
                    read_timeout_seconds=5,
                ) as client:
                    mcp_det = (
                        await client.call_tool("track_order", {"order_id": str(oid)})
                    ).structured_content
            self.assertEqual([e["to_status"] for e in mcp_det["events"]], expected_chain)

    async def test_batch_fairness_with_not_due_failing_and_locked_orders(self):
        """Oldest failing, locked, or not-yet-due orders cannot starve newer eligible orders."""
        base = datetime(2026, 6, 15, 6, 30, 0, tzinfo=timezone.utc)
        sf = db_session.get_session_factory()
        async with self.running() as http:
            _, _, o_fail1 = await self._place_order_via_rest(http, placed_at=base)
            _, _, o_fail2 = await self._place_order_via_rest(http, placed_at=base + timedelta(seconds=1))
            _, _, o_due = await self._place_order_via_rest(http, placed_at=base + timedelta(seconds=2))
            _, _, o_not_due = await self._place_order_via_rest(http, placed_at=base + timedelta(seconds=12))

            from app.services import order_service
            real_transition = order_service.transition_order_status

            async def _fail_oldest(session, order_id, to_status, **kwargs):
                if order_id in (o_fail1, o_fail2):
                    raise RuntimeError("persistent fault")
                return await real_transition(session, order_id, to_status, **kwargs)

            with patch("app.services.order_simulator.transition_order_status", side_effect=_fail_oldest):
                r1 = await tick_order_simulator_once(sf, now=base + timedelta(seconds=15), batch_size=2)
                self.assertEqual(r1.errors, 2)
                self.assertEqual(set(r1.failed_ids), {o_fail1, o_fail2})
                # Deferral excludes persistently failing oldest rows so o_due advances next tick!
                r2 = await tick_order_simulator_once(
                    sf,
                    now=base + timedelta(seconds=15),
                    batch_size=2,
                    exclude_ids=r1.failed_ids,
                )
            # o_not_due (only 3s elapsed) is excluded by SQL due-filter, so only o_due is scanned
            self.assertEqual((r2.scanned, r2.transitioned), (1, 1))
            self.assertEqual((await self._raw_events(o_due))[-1].to_status, OrderStatusEnum.ACCEPTED)
            self.assertEqual((await self._raw_events(o_not_due))[-1].to_status, OrderStatusEnum.PLACED)

    async def test_cancellation_before_and_during_progression_and_concurrent_cancel_race(self):
        base = datetime(2026, 6, 15, 6, 30, 0, tzinfo=timezone.utc)
        sf = db_session.get_session_factory()
        async with self.running() as http:
            # A. Cancel in PLACED before progression
            tok_a, uid_a, oid_a = await self._place_order_via_rest(http, placed_at=base)
            r_ca = await http.post(
                f"/api/orders/{oid_a}/cancel",
                headers=bearer(tok_a),
                json={"reason": "Changed mind"},
            )
            self.assertEqual(r_ca.status_code, 200)
            await tick_order_simulator_once(sf, now=base + timedelta(seconds=200))
            det_a = (await http.get(f"/api/orders/{oid_a}", headers=bearer(tok_a))).json()
            self.assertEqual(det_a["order"]["status"], "CANCELLED")
            self.assertEqual(len(det_a["events"]), 2)

            # B. Cancel during ACCEPTED (eligible intermediate state)
            tok_b, uid_b, oid_b = await self._place_order_via_rest(http, placed_at=base)
            await tick_order_simulator_once(sf, now=base + timedelta(seconds=12))
            self.assertEqual(
                (await http.get(f"/api/orders/{oid_b}", headers=bearer(tok_b))).json()["order"]["status"],
                "ACCEPTED",
            )
            r_cb = await http.post(
                f"/api/orders/{oid_b}/cancel", headers=bearer(tok_b), json={}
            )
            self.assertEqual(r_cb.status_code, 200)
            await tick_order_simulator_once(sf, now=base + timedelta(seconds=200))
            det_b = (await http.get(f"/api/orders/{oid_b}", headers=bearer(tok_b))).json()
            self.assertEqual(det_b["order"]["status"], "CANCELLED")
            self.assertEqual(
                [e["to_status"] for e in det_b["events"]],
                ["PLACED", "ACCEPTED", "CANCELLED"],
            )

            # C. Concurrent cancel vs simulator tick (atomic, no resurrection, no duplicate events)
            _, uid_c, oid_c = await self._place_order_via_rest(http, placed_at=base)

            async def _do_cancel():
                try:
                    async with sf() as s:
                        return await cancel_order(s, uid_c, oid_c, OrderCancelRequest(reason="race"))
                except AppError as exc:
                    return exc

            async def _do_sim():
                return await tick_order_simulator_once(sf, now=base + timedelta(seconds=120))

            c_res, _ = await asyncio.gather(_do_cancel(), _do_sim())
            async with sf() as s:
                det_c = await get_order_detail(s, uid_c, oid_c)
            if isinstance(c_res, AppError):
                # Simulator moved order past ACCEPTED first; final state must be DELIVERED
                self.assertEqual(c_res.code, "INVALID_STATE_TRANSITION")
                self.assertEqual(det_c.order.status, OrderStatusEnum.DELIVERED)
                self.assertEqual(len(det_c.events), 5)
            else:
                self.assertEqual(det_c.order.status, OrderStatusEnum.CANCELLED)
                self.assertNotIn(
                    OrderStatusEnum.DELIVERED, [e.to_status for e in det_c.events]
                )
            # Zero duplicate to_status events
            to_statuses = [e.to_status for e in det_c.events]
            self.assertEqual(len(to_statuses), len(set(to_statuses)))

    async def test_concurrent_ticks_batch_bounds_multi_user_and_worker_error_recovery(self):
        base = datetime(2026, 6, 15, 6, 30, 0, tzinfo=timezone.utc)
        sf = db_session.get_session_factory()
        async with self.running() as http:
            _, _, o1 = await self._place_order_via_rest(http, placed_at=base)
            _, _, o2 = await self._place_order_via_rest(http, placed_at=base + timedelta(seconds=1))
            _, _, o3 = await self._place_order_via_rest(http, placed_at=base + timedelta(seconds=2))

            # Batch bound = 2 advances only first 2 orders in first tick
            r_b1 = await tick_order_simulator_once(
                sf, now=base + timedelta(seconds=15), batch_size=2
            )
            self.assertEqual((r_b1.scanned, r_b1.transitioned), (2, 2))
            self.assertEqual((await self._raw_events(o3))[-1].to_status, OrderStatusEnum.PLACED)

            # 3 concurrent ticks: zero duplicate events, valid monotonic prefix, and
            # one follow-up tick finishes any row skipped while concurrently locked.
            await asyncio.gather(
                tick_order_simulator_once(sf, now=base + timedelta(seconds=120)),
                tick_order_simulator_once(sf, now=base + timedelta(seconds=120)),
                tick_order_simulator_once(sf, now=base + timedelta(seconds=120)),
            )
            full_chain = [
                OrderStatusEnum.PLACED,
                OrderStatusEnum.ACCEPTED,
                OrderStatusEnum.PREPARING,
                OrderStatusEnum.OUT_FOR_DELIVERY,
                OrderStatusEnum.DELIVERED,
            ]
            for oid in (o1, o2, o3):
                evs_mid = [e.to_status for e in await self._raw_events(oid)]
                self.assertEqual(evs_mid, full_chain[: len(evs_mid)])
                self.assertEqual(len(evs_mid), len(set(evs_mid)))
            await tick_order_simulator_once(sf, now=base + timedelta(seconds=120))
            for oid in (o1, o2, o3):
                evs = await self._raw_events(oid)
                self.assertEqual([e.to_status for e in evs], full_chain)

            # Worker error recovery: one failing order does not prevent advancing healthy order
            _, _, o_bad = await self._place_order_via_rest(http, placed_at=base)
            _, _, o_ok = await self._place_order_via_rest(http, placed_at=base + timedelta(seconds=1))
            from app.services import order_service

            real_transition = order_service.transition_order_status

            async def _flaky(session, order_id, to_status, **kwargs):
                if order_id == o_bad:
                    raise RuntimeError("injected simulator fault")
                return await real_transition(session, order_id, to_status, **kwargs)

            with patch("app.services.order_simulator.transition_order_status", side_effect=_flaky):
                err_res = await tick_order_simulator_once(sf, now=base + timedelta(seconds=15))
            self.assertEqual(err_res.errors, 1)
            self.assertEqual(err_res.transitioned, 1)
            self.assertEqual((await self._raw_events(o_bad))[-1].to_status, OrderStatusEnum.PLACED)
            self.assertEqual((await self._raw_events(o_ok))[-1].to_status, OrderStatusEnum.ACCEPTED)

    async def test_lifespan_auto_progression_and_disabled_setting(self):
        # 1. Disabled simulator does not start background task
        with patch.dict(os.environ, {"ORDER_SIMULATOR_ENABLED": "false"}):
            get_settings.cache_clear()
            disabled_app = create_app()
            async with disabled_app.router.lifespan_context(disabled_app):
                self.assertFalse(disabled_app.state.order_simulator.running)

        # 2. Enabled simulator with accelerated poll & 0s offsets advances automatically
        with patch.dict(
            os.environ,
            {
                "ORDER_SIMULATOR_ENABLED": "true",
                "ORDER_SIMULATOR_POLL_SECONDS": "0.05",
                "ORDER_SIMULATOR_ACCEPTED_SECONDS": "0",
                "ORDER_SIMULATOR_PREPARING_SECONDS": "0",
                "ORDER_SIMULATOR_OUT_FOR_DELIVERY_SECONDS": "0",
                "ORDER_SIMULATOR_DELIVERED_SECONDS": "0",
            },
        ):
            get_settings.cache_clear()
            auto_app = create_app()
            async with self.running(auto_app) as http:
                self.assertTrue(auto_app.state.order_simulator.running)
                token, _, oid = await self._place_order_via_rest(http)
                # Poll briefly until background worker finishes (no manual tick call!)
                status_val = None
                for _ in range(40):
                    det = (await http.get(f"/api/orders/{oid}", headers=bearer(token))).json()
                    status_val = det["order"]["status"]
                    if status_val == "DELIVERED":
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual(status_val, "DELIVERED")
                self.assertEqual(len(det["events"]), 5)
            self.assertIsNone(auto_app.state.order_simulator)
        get_settings.cache_clear()


if __name__ == "__main__":
    unittest.main()
