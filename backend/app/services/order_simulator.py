"""Database-backed automatic order lifecycle simulator.

Advances non-terminal orders sequentially through:
    PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED

Design guarantees:
- Persistent PostgreSQL state (no per-order in-memory timers; restart-safe).
- Reuses ``transition_order_status()`` with ``FOR UPDATE SKIP LOCKED`` so
  concurrent workers and user cancellations remain atomic and duplicate-free.
- Preserves every intermediate status and chronological ``OrderEvent`` when
  catching up overdue orders after downtime.
- Never fabricates past or future timestamps for unreached stages; each
  transition records the actual execution timestamp (monotonically >= prior).
- Simulated timing offsets are independent of the calculated delivery ETA.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import time
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.db.session import get_session_factory
from app.models.enums import OrderStatusEnum
from app.models.order import Order
from app.services.order_service import transition_order_status

logger = logging.getLogger("twiggy_genie.order_simulator")

_TERMINAL_STATUSES = (OrderStatusEnum.DELIVERED, OrderStatusEnum.CANCELLED)
_SIMULATED_NOTE = "Simulated order status progression"
_MAX_STEPS_PER_ORDER = 4


@dataclass(frozen=True)
class SimulatorSchedule:
    """Cumulative elapsed seconds from ``placed_at`` for each forward stage."""

    accepted_seconds: int = 10
    preparing_seconds: int = 25
    out_for_delivery_seconds: int = 50
    delivered_seconds: int = 90

    def __post_init__(self) -> None:
        offsets = (
            self.accepted_seconds,
            self.preparing_seconds,
            self.out_for_delivery_seconds,
            self.delivered_seconds,
        )
        if any(v < 0 for v in offsets) or any(
            offsets[i] > offsets[i + 1] for i in range(len(offsets) - 1)
        ):
            raise ValueError(
                "Simulator offsets must be non-negative and monotonically non-decreasing."
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> SimulatorSchedule:
        return cls(
            accepted_seconds=settings.order_simulator_accepted_seconds,
            preparing_seconds=settings.order_simulator_preparing_seconds,
            out_for_delivery_seconds=settings.order_simulator_out_for_delivery_seconds,
            delivered_seconds=settings.order_simulator_delivered_seconds,
        )

    def next_stage(
        self, status: OrderStatusEnum
    ) -> tuple[OrderStatusEnum, int] | None:
        if status == OrderStatusEnum.PLACED:
            return OrderStatusEnum.ACCEPTED, self.accepted_seconds
        if status == OrderStatusEnum.ACCEPTED:
            return OrderStatusEnum.PREPARING, self.preparing_seconds
        if status == OrderStatusEnum.PREPARING:
            return OrderStatusEnum.OUT_FOR_DELIVERY, self.out_for_delivery_seconds
        if status == OrderStatusEnum.OUT_FOR_DELIVERY:
            return OrderStatusEnum.DELIVERED, self.delivered_seconds
        return None


@dataclass(frozen=True)
class SimulatorTickResult:
    """Structured outcome of a single simulator tick."""

    scanned: int = 0
    transitioned: int = 0
    skipped: int = 0
    errors: int = 0
    failed_ids: tuple[UUID, ...] = ()
    locked_or_skipped_ids: tuple[UUID, ...] = ()


async def _fetch_candidates(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    batch_size: int,
    schedule: SimulatorSchedule,
    now: datetime | None,
    exclude_ids: Collection[UUID] = (),
) -> tuple[list[tuple[UUID, OrderStatusEnum]], datetime]:
    async with session_factory() as session:
        if now is None:
            raw_now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
            effective_now = (
                raw_now.replace(tzinfo=timezone.utc)
                if raw_now.tzinfo is None
                else raw_now.astimezone(timezone.utc)
            )
        else:
            if now.tzinfo is None:
                raise ValueError("now must be timezone-aware.")
            effective_now = now.astimezone(timezone.utc)

        due_filter = or_(
            and_(
                Order.status == OrderStatusEnum.PLACED,
                Order.placed_at <= effective_now - timedelta(seconds=schedule.accepted_seconds),
            ),
            and_(
                Order.status == OrderStatusEnum.ACCEPTED,
                Order.placed_at <= effective_now - timedelta(seconds=schedule.preparing_seconds),
            ),
            and_(
                Order.status == OrderStatusEnum.PREPARING,
                Order.placed_at <= effective_now - timedelta(seconds=schedule.out_for_delivery_seconds),
            ),
            and_(
                Order.status == OrderStatusEnum.OUT_FOR_DELIVERY,
                Order.placed_at <= effective_now - timedelta(seconds=schedule.delivered_seconds),
            ),
        )
        stmt = (
            select(Order.id, Order.status)
            .where(Order.status.not_in(_TERMINAL_STATUSES), due_filter)
            .order_by(Order.placed_at.asc(), Order.id.asc())
            .limit(batch_size)
        )
        if exclude_ids:
            stmt = stmt.where(Order.id.not_in(tuple(exclude_ids)))

        rows = (await session.execute(stmt)).all()
        return [(row.id, row.status) for row in rows], effective_now


async def tick_order_simulator_once(
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    *,
    now: datetime | None = None,
    schedule: SimulatorSchedule | None = None,
    batch_size: int | None = None,
    exclude_ids: Collection[UUID] = (),
) -> SimulatorTickResult:
    """Execute one bounded, fair progression pass over due non-terminal orders."""
    settings = get_settings()
    sf = session_factory if session_factory is not None else get_session_factory()
    active_schedule = (
        schedule if schedule is not None else SimulatorSchedule.from_settings(settings)
    )
    limit = batch_size if batch_size is not None else settings.order_simulator_batch_size
    if limit < 1:
        raise ValueError("batch_size must be a positive integer.")

    candidates, effective_now = await _fetch_candidates(
        sf,
        batch_size=limit,
        schedule=active_schedule,
        now=now,
        exclude_ids=exclude_ids,
    )
    transitioned = 0
    skipped = 0
    errors = 0
    failed_ids: list[UUID] = []
    locked_or_skipped_ids: list[UUID] = []

    for order_id, initial_status in candidates:
        current_status = initial_status
        progressed_this_order = False
        try:
            for _ in range(_MAX_STEPS_PER_ORDER):
                nxt = active_schedule.next_stage(current_status)
                if nxt is None:
                    break
                target_status, threshold_seconds = nxt
                async with sf() as step_session:
                    outcome = await transition_order_status(
                        step_session,
                        order_id,
                        target_status,
                        note=_SIMULATED_NOTE,
                        skip_locked=True,
                        expected_from_status=current_status,
                        min_elapsed_seconds=threshold_seconds,
                        now=effective_now,
                    )
                if outcome is None:
                    break
                transitioned += 1
                progressed_this_order = True
                logger.info(
                    "Simulated order transition order_id=%s from=%s to=%s",
                    order_id,
                    current_status.value,
                    outcome.status.value,
                )
                current_status = outcome.status
            if not progressed_this_order:
                skipped += 1
                locked_or_skipped_ids.append(order_id)
        except Exception:
            errors += 1
            failed_ids.append(order_id)
            logger.exception(
                "Order simulator failed while processing order_id=%s", order_id
            )

    return SimulatorTickResult(
        scanned=len(candidates),
        transitioned=transitioned,
        skipped=skipped,
        errors=errors,
        failed_ids=tuple(failed_ids),
        locked_or_skipped_ids=tuple(locked_or_skipped_ids),
    )


class OrderStatusSimulator:
    """Lifecycle-managed background periodic worker for order progression."""

    def __init__(
        self,
        *,
        poll_seconds: float | None = None,
        batch_size: int | None = None,
        schedule: SimulatorSchedule | None = None,
    ) -> None:
        self._poll_seconds = poll_seconds
        self._batch_size = batch_size
        self._schedule = schedule
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # Bounded temporary backoff so failing or locked oldest rows cannot starve newer due orders.
        self._deferred_until: dict[UUID, float] = {}
        self._max_deferred = 500

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        settings = get_settings()
        if not settings.order_simulator_enabled:
            logger.info("Order status simulator disabled by configuration.")
            return
        if self.running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="order-status-simulator")
        logger.info(
            "Order status simulator started (poll=%ss, batch=%s, offsets=%s/%s/%s/%ss)",
            self._poll_seconds or settings.order_simulator_poll_seconds,
            self._batch_size or settings.order_simulator_batch_size,
            (self._schedule or SimulatorSchedule.from_settings(settings)).accepted_seconds,
            (self._schedule or SimulatorSchedule.from_settings(settings)).preparing_seconds,
            (self._schedule or SimulatorSchedule.from_settings(settings)).out_for_delivery_seconds,
            (self._schedule or SimulatorSchedule.from_settings(settings)).delivered_seconds,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        logger.info("Order status simulator stopped.")

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            settings = get_settings()
            wait_seconds = (
                self._poll_seconds
                if self._poll_seconds is not None
                else settings.order_simulator_poll_seconds
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_seconds)
                break
            except asyncio.TimeoutError:
                pass
            try:
                mono_now = time.monotonic()
                expired = [oid for oid, until in self._deferred_until.items() if until <= mono_now]
                for oid in expired:
                    del self._deferred_until[oid]
                result = await tick_order_simulator_once(
                    schedule=self._schedule,
                    batch_size=self._batch_size,
                    exclude_ids=tuple(self._deferred_until.keys()),
                )
                cooldown = max(wait_seconds * 2.0, 1.0)
                for oid in (*result.failed_ids, *result.locked_or_skipped_ids):
                    if len(self._deferred_until) < self._max_deferred:
                        self._deferred_until[oid] = mono_now + cooldown
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Order simulator tick encountered an unexpected error.")
