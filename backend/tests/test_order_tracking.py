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
from pydantic import ValidationError
from sqlalchemy import delete, event, exists, func, select, text, update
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
    Cart,
    CartItem,
    ConfirmationStatusEnum,
    DietEnum,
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
from app.schemas.cart import CartItemAddRequest  # noqa: E402
from app.schemas.order import (  # noqa: E402
    OrderCancelRequest,
    OrderCancelResponse,
    OrderConsentRequest,
    OrderDetailResponse,
    OrderEventOut,
    OrderListResponse,
    OrderOut,
    OrderPlaceRequest,
)
from app.services.availability import IST  # noqa: E402
from app.services.cart_service import add_to_cart  # noqa: E402
from app.services.order_service import (  # noqa: E402
    cancel_order,
    get_order_detail,
    list_orders,
    place_order,
    preview_order,
    record_consent,
    transition_order_status,
)
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

_OPEN_DAY_IST = datetime(2026, 6, 15, 19, 30, tzinfo=IST)


class _InjectedTransitionError(RuntimeError):
    """Sentinel exception for deterministic post-SQL transition rollback tests."""


def _first_sql_keyword(statement: str) -> str:
    stripped = statement.lstrip()
    return stripped.split(None, 1)[0].upper() if stripped else ""


async def _verify_connected_test_db(conn_or_session) -> None:
    db_name = (await conn_or_session.execute(text("SELECT current_database()"))).scalar_one()
    if db_name != APPROVED_TEST_DB:
        raise RuntimeError(
            f"Unsafe target database: {db_name!r}; expected {APPROVED_TEST_DB!r}."
        )


async def _cleanup_tasks(
    *tasks: asyncio.Task[object], gates: tuple[asyncio.Event, ...] = ()
) -> None:
    for gate in gates:
        gate.set()
    unfinished = [t for t in tasks if not t.done()]
    for task in unfinished:
        task.cancel()
    if unfinished:
        await asyncio.gather(*unfinished, return_exceptions=True)


def _attach_pid_listener(engine, pids: list[int]) -> None:
    def _on_checkout(dbapi_conn, _conn_record, _conn_proxy) -> None:
        driver_conn = getattr(dbapi_conn, "driver_connection", None)
        if driver_conn is not None and hasattr(driver_conn, "get_server_pid"):
            pid = int(driver_conn.get_server_pid())
            if not pids or pids[-1] != pid:
                pids.append(pid)

    event.listen(engine.sync_engine, "checkout", _on_checkout)


async def _wait_for_specific_blocking_pair(
    observer_engine,
    *,
    waiter_pids: list[int],
    holder_pids: list[int],
    timeout_seconds: float = 5.0,
) -> dict[str, object]:
    stmt = text(
        "SELECT a.pid, a.datname, pg_blocking_pids(a.pid) AS blockers, l.locktype "
        "FROM pg_stat_activity a "
        "JOIN pg_locks l ON l.pid = a.pid "
        "WHERE a.datname = current_database() "
        "AND a.pid = :waiter_pid "
        "AND NOT l.granted "
        "AND :holder_pid = ANY(pg_blocking_pids(a.pid))"
    )
    async with asyncio.timeout(timeout_seconds):
        while True:
            if waiter_pids and holder_pids:
                waiter_pid = waiter_pids[-1]
                holder_pid = holder_pids[-1]
                async with observer_engine.connect() as conn:
                    row = (
                        await conn.execute(
                            stmt,
                            {"waiter_pid": waiter_pid, "holder_pid": holder_pid},
                        )
                    ).first()
                if row is not None and str(row.datname) == APPROVED_TEST_DB:
                    return {
                        "db": str(row.datname),
                        "waiter_pid": int(row.pid),
                        "holder_pid": holder_pid,
                        "blockers": [int(p) for p in row.blockers],
                        "locktype": str(row.locktype),
                    }
            await asyncio.sleep(0.02)


class TestOrderTrackingUnits(unittest.TestCase):
    """Pure unit tests for M4 Part C history, detail, and cancellation schemas."""

    def test_01_tracking_and_cancellation_schemas(self) -> None:
        self.assertEqual(set(OrderListResponse.model_fields.keys()), {"orders"})
        self.assertEqual(set(OrderDetailResponse.model_fields.keys()), {"order", "events"})
        self.assertEqual(
            set(OrderEventOut.model_fields.keys()),
            {"from_status", "to_status", "occurred_at"},
        )
        self.assertEqual(set(OrderCancelResponse.model_fields.keys()), {"order"})
        self.assertEqual(set(OrderCancelRequest.model_fields.keys()), {"reason"})
        self.assertEqual(
            set(OrderOut.model_fields.keys()),
            {
                "id",
                "status",
                "restaurant_id",
                "total_amount",
                "eta_minutes",
                "eta_source",
                "eta_is_estimated",
                "placed_at",
            },
        )

        # Valid cancellation reasons: omitted, None, empty string, exact 255 chars
        self.assertIsNone(OrderCancelRequest().reason)
        self.assertIsNone(OrderCancelRequest(reason=None).reason)
        self.assertEqual(OrderCancelRequest(reason="").reason, "")
        r255 = "x" * 255
        self.assertEqual(OrderCancelRequest(reason=r255).reason, r255)

        # Invalid cancellation payloads
        for bad in (
            {"reason": "x" * 256},
            {"reason": "bad\x00reason"},
            {"reason": 123},
            {"reason": True},
            {"reason": 1.5},
            {"reason": ["a"]},
            {"reason": {"a": 1}},
            {"reason": "ok", "extra": 1},
            {"status": "CANCELLED"},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad!r}"):
                OrderCancelRequest(**bad)  # type: ignore[arg-type]


class TestOrderTrackingAndCancellationIntegration(unittest.TestCase):
    """M4 Part C PostgreSQL integration tests for history, detail, transitions, and cancel."""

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
                    asyncio.run(cls._cleanup_all_test_data())
            finally:
                cls._restore_env()
            raise

    @classmethod
    def _restore_env(cls) -> None:
        try:
            prev_url = getattr(cls, "_prev_database_url", None)
            if prev_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = prev_url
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
                    s.add(
                        Restaurant(
                            id="R955",
                            name="Synthetic Tracking Kitchen",
                            city="Bengaluru",
                            cuisine="South Indian",
                            description="Synthetic restaurant for M4 Part C tracking tests.",
                            rating=4.5,
                            price_band=2,
                            is_open=True,
                            open_hours="06:00-23:00",
                            lat=12.97,
                            lng=77.59,
                        )
                    )
                    s.add(
                        Dish(
                            id="D9955",
                            restaurant_id="R955",
                            name="Tracking Masala Dosa",
                            veg_type=VegTypeEnum.VEG,
                            jain_friendly=False,
                            spice_level=1,
                            price=220,
                            prep_minutes=12,
                            rating=4.3,
                        )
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

    def tearDown(self) -> None:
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

    async def _create_user(self, sf: async_sessionmaker[AsyncSession]) -> UUID:
        uid = uuid4()
        async with sf() as s:
            async with s.begin():
                await _verify_connected_test_db(s)
                s.add(
                    User(
                        id=uid,
                        username=f"trk_u_{uid.hex[:12]}",
                        password_hash="synthetic-argon2id-placeholder-hash",
                    )
                )
                s.add(
                    UserProfile(
                        user_id=uid,
                        diet=DietEnum.VEG,
                        city="Bengaluru",
                        budget_max=5000,
                        address_line="42 Residency Road",
                        lat=12.97,
                        lng=77.59,
                    )
                )
        return uid

    async def _place_synthetic_order(
        self, sf: async_sessionmaker[AsyncSession], uid: UUID, *, qty: int = 1
    ) -> OrderOut:
        async with sf() as s:
            await add_to_cart(s, uid, CartItemAddRequest(dish_id="D9955", quantity=qty), now=_OPEN_DAY_IST)
        async with sf() as s:
            prev = await preview_order(s, uid, now=_OPEN_DAY_IST)
        async with sf() as s:
            await record_consent(
                s,
                uid,
                prev.confirmation_id,
                OrderConsentRequest(
                    step=1,
                    order_fingerprint=prev.order_fingerprint,
                    total_amount=prev.total_amount,
                ),
                now=_OPEN_DAY_IST,
            )
        async with sf() as s:
            placed = await place_order(
                s,
                uid,
                OrderPlaceRequest(confirmation_id=prev.confirmation_id),
                now=_OPEN_DAY_IST,
            )
        return placed.order

    def test_01_order_history_and_detail_contracts(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # Nonexistent authenticated user -> 401 UNAUTHENTICATED
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_mu:
                        await list_orders(s, uuid4())
                self.assertEqual((ctx_mu.exception.status_code, ctx_mu.exception.code), (401, "UNAUTHENTICATED"))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_md:
                        await get_order_detail(s, uuid4(), uuid4())
                self.assertEqual((ctx_md.exception.status_code, ctx_md.exception.code), (401, "UNAUTHENTICATED"))

                u1 = await self._create_user(sf)
                u2 = await self._create_user(sf)

                # Empty history
                async with sf() as s:
                    empty_res = await list_orders(s, u1)
                self.assertEqual(empty_res.orders, [])

                # Single & multiple orders across statuses
                o1 = await self._place_synthetic_order(sf, u1, qty=1)
                o2 = await self._place_synthetic_order(sf, u1, qty=2)
                o3 = await self._place_synthetic_order(sf, u1, qty=1)
                o_other = await self._place_synthetic_order(sf, u2, qty=1)

                # Advance o1 -> DELIVERED, cancel o2 -> CANCELLED, keep o3 -> PLACED
                for st in (
                    OrderStatusEnum.ACCEPTED,
                    OrderStatusEnum.PREPARING,
                    OrderStatusEnum.OUT_FOR_DELIVERY,
                    OrderStatusEnum.DELIVERED,
                ):
                    async with sf() as s:
                        await transition_order_status(s, o1.id, st, note=f"internal {st.value}")
                async with sf() as s:
                    await cancel_order(s, u1, o2.id, OrderCancelRequest(reason="Private reason secret"))

                # Force equal placed_at on o2 and o3 to test deterministic id DESC tie-break
                tie_ts = datetime(2026, 6, 15, 14, 0, 0, tzinfo=timezone.utc)
                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(update(Order).where(Order.id == o1.id).values(placed_at=tie_ts - timedelta(seconds=10)))
                    await conn.execute(update(Order).where(Order.id.in_([o2.id, o3.id])).values(placed_at=tie_ts))

                async with sf() as s:
                    hist = await list_orders(s, u1)
                expected_tie = sorted([o2.id, o3.id], reverse=True) + [o1.id]
                self.assertEqual([o.id for o in hist.orders], expected_tie)
                self.assertNotIn(o_other.id, {o.id for o in hist.orders})
                statuses_by_id = {o.id: o.status for o in hist.orders}
                self.assertEqual(statuses_by_id[o1.id], OrderStatusEnum.DELIVERED)
                self.assertEqual(statuses_by_id[o2.id], OrderStatusEnum.CANCELLED)
                self.assertEqual(statuses_by_id[o3.id], OrderStatusEnum.PLACED)
                for item in hist.orders:
                    dumped = item.model_dump()
                    self.assertEqual(
                        set(dumped.keys()),
                        {"id", "status", "restaurant_id", "total_amount", "eta_minutes", "eta_source", "eta_is_estimated", "placed_at"},
                    )
                print(f"M4C list_orders ordering verified: count={len(hist.orders)} tie_ids={[str(x)[:8] for x in expected_tie]}")

                # Historical financial snapshot preserved even if dish price changes later
                try:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9955").values(price=999))
                    async with sf() as s:
                        hist_after_price = await list_orders(s, u1)
                        det_o2 = await get_order_detail(s, u1, o2.id)
                    self.assertEqual({o.id: o.total_amount for o in hist_after_price.orders}[o2.id], 440)
                    self.assertEqual(det_o2.order.total_amount, 440)
                finally:
                    async with eng.begin() as conn:
                        await _verify_connected_test_db(conn)
                        await conn.execute(update(Dish).where(Dish.id == "D9955").values(price=220))

                # Detail retrieval: chronological chain, no notes or private delivery info exposed
                async with sf() as s:
                    det1 = await get_order_detail(s, u1, o1.id)
                self.assertEqual(det1.order.status, OrderStatusEnum.DELIVERED)
                self.assertEqual(
                    [(e.from_status, e.to_status) for e in det1.events],
                    [
                        (None, OrderStatusEnum.PLACED),
                        (OrderStatusEnum.PLACED, OrderStatusEnum.ACCEPTED),
                        (OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING),
                        (OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY),
                        (OrderStatusEnum.OUT_FOR_DELIVERY, OrderStatusEnum.DELIVERED),
                    ],
                )
                for idx in range(1, len(det1.events)):
                    self.assertGreaterEqual(det1.events[idx].occurred_at, det1.events[idx - 1].occurred_at)
                detail_json = det1.model_dump_json()
                self.assertNotIn("internal", detail_json)
                self.assertNotIn("42 Residency Road", detail_json)

                # Equal occurred_at tie-breaking by OrderEvent.id ASC
                same_ev_ts = datetime(2026, 6, 15, 14, 5, 0, tzinfo=timezone.utc)
                async with eng.begin() as conn:
                    await _verify_connected_test_db(conn)
                    await conn.execute(update(OrderEvent).where(OrderEvent.order_id == o1.id).values(occurred_at=same_ev_ts))
                async with sf() as s:
                    det_tie = await get_order_detail(s, u1, o1.id)
                self.assertEqual(
                    [(e.from_status, e.to_status) for e in det_tie.events],
                    [
                        (None, OrderStatusEnum.PLACED),
                        (OrderStatusEnum.PLACED, OrderStatusEnum.ACCEPTED),
                        (OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING),
                        (OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY),
                        (OrderStatusEnum.OUT_FOR_DELIVERY, OrderStatusEnum.DELIVERED),
                    ],
                )

                # Unknown & cross-user order detail -> 404 ORDER_NOT_FOUND
                for target_oid in (uuid4(), o_other.id):
                    async with sf() as s:
                        with self.assertRaises(AppError) as ctx_nf:
                            await get_order_detail(s, u1, target_oid)
                    self.assertEqual((ctx_nf.exception.status_code, ctx_nf.exception.code), (404, "ORDER_NOT_FOUND"))
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_02_state_machine_matrix_and_cancellation(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                u1 = await self._create_user(sf)
                u2 = await self._create_user(sf)

                allowed_map = {
                    OrderStatusEnum.PLACED: {OrderStatusEnum.ACCEPTED, OrderStatusEnum.CANCELLED},
                    OrderStatusEnum.ACCEPTED: {OrderStatusEnum.PREPARING, OrderStatusEnum.CANCELLED},
                    OrderStatusEnum.PREPARING: {OrderStatusEnum.OUT_FOR_DELIVERY},
                    OrderStatusEnum.OUT_FOR_DELIVERY: {OrderStatusEnum.DELIVERED},
                    OrderStatusEnum.DELIVERED: set(),
                    OrderStatusEnum.CANCELLED: set(),
                }

                async def _make_in_status(target: OrderStatusEnum) -> UUID:
                    o = await self._place_synthetic_order(sf, u1)
                    path = {
                        OrderStatusEnum.PLACED: [],
                        OrderStatusEnum.ACCEPTED: [OrderStatusEnum.ACCEPTED],
                        OrderStatusEnum.PREPARING: [OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING],
                        OrderStatusEnum.OUT_FOR_DELIVERY: [OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY],
                        OrderStatusEnum.DELIVERED: [OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY, OrderStatusEnum.DELIVERED],
                        OrderStatusEnum.CANCELLED: [OrderStatusEnum.CANCELLED],
                    }[target]
                    for step in path:
                        async with sf() as s:
                            await transition_order_status(s, o.id, step)
                    return o.id

                # Exhaustive 6x6 state transition matrix
                invalid_count = 0
                valid_count = 0
                for from_st in OrderStatusEnum:
                    for to_st in OrderStatusEnum:
                        oid = await _make_in_status(from_st)
                        async with sf() as snap_s:
                            before_ord = (await snap_s.execute(select(Order).where(Order.id == oid))).scalar_one()
                            before_ev_ct = (await snap_s.execute(select(func.count(OrderEvent.id)).where(OrderEvent.order_id == oid))).scalar_one()
                        if to_st in allowed_map[from_st]:
                            async with sf() as s:
                                out = await transition_order_status(s, oid, to_st)
                            self.assertEqual(out.status, to_st)
                            async with sf() as snap_s:
                                after_ord = (await snap_s.execute(select(Order).where(Order.id == oid))).scalar_one()
                                after_ev_ct = (await snap_s.execute(select(func.count(OrderEvent.id)).where(OrderEvent.order_id == oid))).scalar_one()
                            self.assertGreaterEqual(after_ord.updated_at, before_ord.updated_at)
                            self.assertEqual(after_ev_ct, before_ev_ct + 1)
                            valid_count += 1
                        else:
                            async with sf() as s:
                                with self.assertRaises(AppError, msg=f"{from_st}->{to_st}") as ctx:
                                    await transition_order_status(s, oid, to_st)
                            self.assertEqual((ctx.exception.status_code, ctx.exception.code), (409, "INVALID_STATE_TRANSITION"))
                            async with sf() as snap_s:
                                after_ord = (await snap_s.execute(select(Order).where(Order.id == oid))).scalar_one()
                                after_ev_ct = (await snap_s.execute(select(func.count(OrderEvent.id)).where(OrderEvent.order_id == oid))).scalar_one()
                            self.assertEqual(after_ord.status, from_st)
                            self.assertEqual(after_ord.updated_at, before_ord.updated_at)
                            self.assertEqual(after_ev_ct, before_ev_ct)
                            invalid_count += 1
                self.assertEqual((valid_count, invalid_count), (6, 30))
                print(f"M4C state matrix verified: valid={valid_count} invalid={invalid_count}")

                # Unsupported status value -> 409 INVALID_STATE_TRANSITION
                o_bad = await self._place_synthetic_order(sf, u1)
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_unsup:
                        await transition_order_status(s, o_bad.id, "SHIPPED")  # type: ignore[arg-type]
                self.assertEqual((ctx_unsup.exception.status_code, ctx_unsup.exception.code), (409, "INVALID_STATE_TRANSITION"))

                # Cancellation from PLACED and ACCEPTED with 255-char untrusted reason
                r255 = "R" * 255
                o_cp = await self._place_synthetic_order(sf, u1)
                async with sf() as s:
                    res_cp = await cancel_order(s, u1, o_cp.id, OrderCancelRequest(reason=r255))
                self.assertEqual(res_cp.order.status, OrderStatusEnum.CANCELLED)

                o_ca = await self._place_synthetic_order(sf, u1)
                async with sf() as s:
                    await transition_order_status(s, o_ca.id, OrderStatusEnum.ACCEPTED)
                async with sf() as s:
                    res_ca = await cancel_order(s, u1, o_ca.id, None)
                self.assertEqual(res_ca.order.status, OrderStatusEnum.CANCELLED)

                # Confirm cancellation preserved order, items, events, CONSUMED confirmation, and empty ACTIVE cart
                async with sf() as check_s:
                    ord_cp = (await check_s.execute(select(Order).where(Order.id == o_cp.id))).scalar_one()
                    evs_cp = (await check_s.execute(select(OrderEvent).where(OrderEvent.order_id == o_cp.id).order_by(OrderEvent.id.asc()))).scalars().all()
                    items_cp = (await check_s.execute(select(OrderItem).where(OrderItem.order_id == o_cp.id))).scalars().all()
                    conf_cp = (await check_s.execute(select(OrderConfirmation).where(OrderConfirmation.confirmation_id == ord_cp.confirmation_id))).scalar_one()
                    cart_u1 = (await check_s.execute(select(Cart).where(Cart.user_id == u1))).scalar_one()
                    cart_items_u1 = (await check_s.execute(select(CartItem).where(CartItem.cart_id == cart_u1.id))).scalars().all()
                self.assertEqual(len(evs_cp), 2)
                self.assertEqual(evs_cp[-1].note, r255)
                self.assertEqual(len(items_cp), 1)
                self.assertEqual(conf_cp.status, ConfirmationStatusEnum.CONSUMED)
                self.assertEqual(cart_u1.status, "ACTIVE")
                self.assertIsNone(cart_u1.restaurant_id)
                self.assertEqual(cart_items_u1, [])

                # Cancellation rejected from PREPARING, OUT_FOR_DELIVERY, DELIVERED, CANCELLED
                for st in (OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY, OrderStatusEnum.DELIVERED, OrderStatusEnum.CANCELLED):
                    oid_rej = await _make_in_status(st)
                    async with sf() as s:
                        with self.assertRaises(AppError, msg=f"cancel from {st}") as ctx_cr:
                            await cancel_order(s, u1, oid_rej, OrderCancelRequest(reason="Too late"))
                    self.assertEqual((ctx_cr.exception.status_code, ctx_cr.exception.code), (409, "INVALID_STATE_TRANSITION"))

                # Cross-user, unknown order, nonexistent user
                o_u2 = await self._place_synthetic_order(sf, u2)
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_cu:
                        await cancel_order(s, u1, o_u2.id)
                self.assertEqual((ctx_cu.exception.status_code, ctx_cu.exception.code), (404, "ORDER_NOT_FOUND"))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_uk:
                        await cancel_order(s, u1, uuid4())
                self.assertEqual((ctx_uk.exception.status_code, ctx_uk.exception.code), (404, "ORDER_NOT_FOUND"))
                async with sf() as s:
                    with self.assertRaises(AppError) as ctx_nou:
                        await cancel_order(s, uuid4(), o_u2.id)
                self.assertEqual((ctx_nou.exception.status_code, ctx_nou.exception.code), (401, "UNAUTHENTICATED"))
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_03_rollback_injection_and_error_classification(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                u1 = await self._create_user(sf)
                u2 = await self._create_user(sf)
                o1 = await self._place_synthetic_order(sf, u1, qty=2)
                o2 = await self._place_synthetic_order(sf, u2, qty=1)

                async def _snap(oid: UUID):
                    async with sf() as s:
                        ord_r = (await s.execute(select(Order).where(Order.id == oid))).scalar_one()
                        evs_r = (await s.execute(select(OrderEvent).where(OrderEvent.order_id == oid).order_by(OrderEvent.id.asc()))).scalars().all()
                        its_r = (await s.execute(select(OrderItem).where(OrderItem.order_id == oid))).scalars().all()
                        cnf_r = (await s.execute(select(OrderConfirmation).where(OrderConfirmation.confirmation_id == ord_r.confirmation_id))).scalar_one()
                        crt_r = (await s.execute(select(Cart).where(Cart.user_id == ord_r.user_id))).scalar_one()
                        return ord_r, [(e.id, e.from_status, e.to_status, e.note, e.occurred_at) for e in evs_r], [(i.id, i.dish_id, i.quantity, i.unit_price) for i in its_r], cnf_r.status, (crt_r.status, crt_r.version, crt_r.restaurant_id)

                b1 = await _snap(o1.id)
                b2 = await _snap(o2.id)

                injections = [
                    ("order_status_update", lambda sql: _first_sql_keyword(sql) == "UPDATE" and "orders" in sql, lambda s: transition_order_status(s, o1.id, OrderStatusEnum.ACCEPTED)),
                    ("order_event_insert", lambda sql: _first_sql_keyword(sql) == "INSERT" and "INTO order_events" in sql, lambda s: transition_order_status(s, o1.id, OrderStatusEnum.ACCEPTED)),
                    ("cancellation_status_update", lambda sql: _first_sql_keyword(sql) == "UPDATE" and "orders" in sql, lambda s: cancel_order(s, u1, o1.id, OrderCancelRequest(reason="rb"))),
                    ("cancellation_event_insert", lambda sql: _first_sql_keyword(sql) == "INSERT" and "INTO order_events" in sql, lambda s: cancel_order(s, u1, o1.id, OrderCancelRequest(reason="rb"))),
                ]

                for label, pred, coro_fn in injections:
                    fired = False

                    def _on_after(_conn, _cursor, statement, _params, _ctx, _execmany) -> None:
                        nonlocal fired
                        if not fired and pred(statement):
                            fired = True
                            raise _InjectedTransitionError(f"boom after {label}")

                    event.listen(eng.sync_engine, "after_cursor_execute", _on_after)
                    try:
                        async with sf() as s:
                            with self.assertRaises(Exception, msg=label) as ctx:
                                await coro_fn(s)
                        self.assertTrue(fired, label)
                        self.assertIn(f"boom after {label}", str(ctx.exception))
                    finally:
                        event.remove(eng.sync_engine, "after_cursor_execute", _on_after)

                    a1 = await _snap(o1.id)
                    a2 = await _snap(o2.id)
                    self.assertEqual(a1[0].status, b1[0].status, label)
                    self.assertEqual(a1[0].updated_at, b1[0].updated_at, label)
                    self.assertEqual(a1[0].total_amount, b1[0].total_amount, label)
                    self.assertEqual((a1[0].delivery_address, a1[0].delivery_lat, a1[0].delivery_lng), (b1[0].delivery_address, b1[0].delivery_lat, b1[0].delivery_lng), label)
                    self.assertEqual(a1[1], b1[1], label)
                    self.assertEqual(a1[2], b1[2], label)
                    self.assertEqual(a1[3], ConfirmationStatusEnum.CONSUMED, label)
                    self.assertEqual(a1[4], b1[4], label)
                    self.assertEqual(a2[0].status, b2[0].status, label)
                    self.assertEqual(a2[1], b2[1], label)
                    self.assertEqual(a2[4], b2[4], label)
                    print(f"M4C rollback point={label} verified_clean=True cross_user_preserved=True")

                # Error classification: connectivity -> 503 DATABASE_UNAVAILABLE; Programming/Integrity/Runtime/CancelledError propagate
                driver_exc = sa_asyncpg.AsyncAdapt_asyncpg_dbapi.Error("connection closed")
                driver_exc.__cause__ = asyncpg.ConnectionDoesNotExistError("connection closed")
                shared_dbapi = DBAPIError("SELECT 1", {}, driver_exc)
                shared_dbapi.__cause__ = driver_exc
                op_gai = OperationalError("SELECT 1", {}, socket.gaierror(-2, "dns"))

                for fn_label, fn in (
                    ("list_orders", lambda s: list_orders(s, u1)),
                    ("get_order_detail", lambda s: get_order_detail(s, u1, o1.id)),
                    ("cancel_order", lambda s: cancel_order(s, u1, o1.id)),
                    ("transition_order_status", lambda s: transition_order_status(s, o1.id, OrderStatusEnum.ACCEPTED)),
                ):
                    for conn_exc in (socket.gaierror(-2, "dns"), op_gai, shared_dbapi):
                        async with sf() as s:
                            with patch.object(s, "execute", side_effect=conn_exc):
                                with self.assertRaises(AppError, msg=fn_label) as ctx_c:
                                    await fn(s)
                        self.assertEqual((ctx_c.exception.status_code, ctx_c.exception.code), (503, "DATABASE_UNAVAILABLE"))

                    for passthrough in (
                        ProgrammingError("bad", {}, Exception("bad")),
                        IntegrityError("dup", {}, Exception("unique")),
                        RuntimeError("defect"),
                        asyncio.CancelledError(),
                    ):
                        async with sf() as s:
                            with patch.object(s, "execute", side_effect=passthrough):
                                with self.assertRaises(type(passthrough), msg=fn_label):
                                    await fn(s)
                print("M4C error classification verified across all 4 functions")
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_04_concurrency_with_pid_locks_and_consistent_tracking(self) -> None:
        async def _run() -> None:
            observer_eng = create_async_engine(self.test_url, pool_size=2, max_overflow=2)
            setup_eng = create_async_engine(self.test_url, pool_size=4, max_overflow=4)
            holder_eng = create_async_engine(self.test_url, pool_size=1, max_overflow=0)
            waiter_eng = create_async_engine(self.test_url, pool_size=1, max_overflow=0)
            holder_pids: list[int] = []
            waiter_pids: list[int] = []
            _attach_pid_listener(holder_eng, holder_pids)
            _attach_pid_listener(waiter_eng, waiter_pids)
            sf = async_sessionmaker(setup_eng, class_=AsyncSession, expire_on_commit=False)
            holder_sf = async_sessionmaker(holder_eng, class_=AsyncSession, expire_on_commit=False)
            waiter_sf = async_sessionmaker(waiter_eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # A. Concurrent cancel vs cancel (Barrier, independent sessions)
                u_a = await self._create_user(sf)
                o_a = await self._place_synthetic_order(sf, u_a)
                b_a = asyncio.Barrier(2)

                async def _do_cancel(oid: UUID, uid: UUID, reason: str):
                    async with sf() as s:
                        await b_a.wait()
                        try:
                            return await cancel_order(s, uid, oid, OrderCancelRequest(reason=reason))
                        except AppError as exc:
                            return exc

                ra1, ra2 = await asyncio.wait_for(
                    asyncio.gather(_do_cancel(o_a.id, u_a, "c1"), _do_cancel(o_a.id, u_a, "c2")),
                    timeout=10.0,
                )
                self.assertEqual(sum(1 for r in (ra1, ra2) if isinstance(r, OrderCancelResponse)), 1)
                self.assertEqual([r.code for r in (ra1, ra2) if isinstance(r, AppError)], ["INVALID_STATE_TRANSITION"])
                async with sf() as s:
                    det_a = await get_order_detail(s, u_a, o_a.id)
                self.assertEqual(det_a.order.status, OrderStatusEnum.CANCELLED)
                self.assertEqual([(e.from_status, e.to_status) for e in det_a.events], [(None, OrderStatusEnum.PLACED), (OrderStatusEnum.PLACED, OrderStatusEnum.CANCELLED)])
                print("M4C concurrent cancel-vs-cancel: 1 CANCELLED, 1 INVALID_STATE_TRANSITION, 2 events")

                # B. Cancel vs ACCEPTED->PREPARING (held lock + participant PID evidence)
                for cancel_holds_first in (True, False):
                    u_b = await self._create_user(sf)
                    o_b = await self._place_synthetic_order(sf, u_b)
                    async with sf() as s:
                        await transition_order_status(s, o_b.id, OrderStatusEnum.ACCEPTED)

                    holder_pids.clear()
                    waiter_pids.clear()
                    held = asyncio.Event()
                    rel = asyncio.Event()

                    async def _hold_b():
                        async with holder_sf() as raw_s:
                            async with raw_s.begin():
                                await raw_s.execute(text("SELECT id FROM orders WHERE id = :oid FOR UPDATE"), {"oid": o_b.id})
                                held.set()
                                await asyncio.wait_for(rel.wait(), timeout=5.0)
                                target = OrderStatusEnum.CANCELLED if cancel_holds_first else OrderStatusEnum.PREPARING
                                await raw_s.execute(update(Order).where(Order.id == o_b.id).values(status=target))
                                raw_s.add(OrderEvent(order_id=o_b.id, from_status=OrderStatusEnum.ACCEPTED, to_status=target))
                                await raw_s.flush()

                    async def _wait_b():
                        await asyncio.wait_for(held.wait(), timeout=5.0)
                        async with waiter_sf() as s:
                            try:
                                if cancel_holds_first:
                                    return await transition_order_status(s, o_b.id, OrderStatusEnum.PREPARING)
                                return await cancel_order(s, u_b, o_b.id)
                            except AppError as exc:
                                return exc

                    th = asyncio.create_task(_hold_b())
                    tw = asyncio.create_task(_wait_b())
                    try:
                        await asyncio.wait_for(held.wait(), timeout=5.0)
                        lk_b = await _wait_for_specific_blocking_pair(observer_eng, waiter_pids=waiter_pids, holder_pids=holder_pids)
                        print(f"M4C cancel-vs-preparing (cancel_first={cancel_holds_first}) lock: {lk_b}")
                        rel.set()
                        await asyncio.wait_for(th, timeout=5.0)
                        res_w = await asyncio.wait_for(tw, timeout=5.0)
                    finally:
                        await _cleanup_tasks(th, tw, gates=(rel,))
                    self.assertIsInstance(res_w, AppError)
                    self.assertEqual((res_w.status_code, res_w.code), (409, "INVALID_STATE_TRANSITION"))  # type: ignore[union-attr]
                    async with sf() as s:
                        det_b = await get_order_detail(s, u_b, o_b.id)
                    expected_final = OrderStatusEnum.CANCELLED if cancel_holds_first else OrderStatusEnum.PREPARING
                    self.assertEqual(det_b.order.status, expected_final)
                    self.assertEqual(len(det_b.events), 3)

                # C. PLACED->ACCEPTED vs Cancel (real service calls on both schedules via Barrier)
                u_c = await self._create_user(sf)
                o_c = await self._place_synthetic_order(sf, u_c)
                b_c = asyncio.Barrier(2)

                async def _c_accept():
                    async with holder_sf() as s:
                        await b_c.wait()
                        try:
                            return await transition_order_status(s, o_c.id, OrderStatusEnum.ACCEPTED)
                        except AppError as exc:
                            return exc

                async def _c_cancel():
                    async with waiter_sf() as s:
                        await b_c.wait()
                        return await cancel_order(s, u_c, o_c.id)

                rc_acc, rc_can = await asyncio.wait_for(asyncio.gather(_c_accept(), _c_cancel()), timeout=10.0)
                self.assertIsInstance(rc_can, OrderCancelResponse)
                async with sf() as s:
                    det_c = await get_order_detail(s, u_c, o_c.id)
                self.assertEqual(det_c.order.status, OrderStatusEnum.CANCELLED)
                if isinstance(rc_acc, AppError):
                    self.assertEqual(rc_acc.code, "INVALID_STATE_TRANSITION")
                    self.assertEqual([(e.from_status, e.to_status) for e in det_c.events], [(None, OrderStatusEnum.PLACED), (OrderStatusEnum.PLACED, OrderStatusEnum.CANCELLED)])
                else:
                    self.assertEqual([(e.from_status, e.to_status) for e in det_c.events], [(None, OrderStatusEnum.PLACED), (OrderStatusEnum.PLACED, OrderStatusEnum.ACCEPTED), (OrderStatusEnum.ACCEPTED, OrderStatusEnum.CANCELLED)])
                print(f"M4C accept-vs-cancel events={[(e.from_status, e.to_status.value) for e in det_c.events]}")

                # D. Concurrent duplicate status transition -> 1 succeeds, 1 INVALID_STATE_TRANSITION
                u_d = await self._create_user(sf)
                o_d = await self._place_synthetic_order(sf, u_d)
                b_d = asyncio.Barrier(2)

                async def _dup_acc():
                    async with sf() as s:
                        await b_d.wait()
                        try:
                            return await transition_order_status(s, o_d.id, OrderStatusEnum.ACCEPTED)
                        except AppError as exc:
                            return exc

                rd1, rd2 = await asyncio.wait_for(asyncio.gather(_dup_acc(), _dup_acc()), timeout=10.0)
                self.assertEqual(sum(1 for r in (rd1, rd2) if isinstance(r, OrderOut)), 1)
                self.assertEqual([r.code for r in (rd1, rd2) if isinstance(r, AppError)], ["INVALID_STATE_TRANSITION"])

                # E. Concurrent tracking vs status advancement: status always matches last event
                u_e = await self._create_user(sf)
                o_e = await self._place_synthetic_order(sf, u_e)

                async def _advance_all():
                    for st in (OrderStatusEnum.ACCEPTED, OrderStatusEnum.PREPARING, OrderStatusEnum.OUT_FOR_DELIVERY, OrderStatusEnum.DELIVERED):
                        async with holder_sf() as s:
                            await transition_order_status(s, o_e.id, st)
                        await asyncio.sleep(0.01)

                async def _poll_detail():
                    for _ in range(15):
                        async with waiter_sf() as s:
                            det = await get_order_detail(s, u_e, o_e.id)
                        self.assertEqual(det.order.status, det.events[-1].to_status)
                        for idx in range(1, len(det.events)):
                            self.assertEqual(det.events[idx].from_status, det.events[idx - 1].to_status)
                        await asyncio.sleep(0.005)

                await asyncio.wait_for(asyncio.gather(_advance_all(), _poll_detail()), timeout=10.0)
                print("M4C concurrent tracking snapshot consistency verified")
            finally:
                await asyncio.gather(
                    waiter_eng.dispose(),
                    holder_eng.dispose(),
                    setup_eng.dispose(),
                    observer_eng.dispose(),
                    return_exceptions=True,
                )

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
