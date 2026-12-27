"""Context-bound natural-language confirmation and replay protection for Genie chat.

Only genuine, standalone affirmative raw user messages received on the
authenticated ``POST /api/chat`` request can record ``chat_consent`` — and ONLY
when the user's current chat thread holds an active, server-issued, single-use
``__approval_challenge`` for that exact ``confirmation_id`` and approval step,
with zero intervening user/assistant turns.

Security invariants:
- Never selects an order merely because it is the user's latest ``PENDING``
  ``OrderConfirmation``.
- Never consults assistant prose, LLM outputs, tool payloads, or injected
  restaurant descriptions to decide whether consent was granted or which order
  is awaiting approval.
- Server-issued ``__approval_challenge`` rows (stored in ``chat_messages`` with
  ``role='tool'``, excluded from LLM history replay) bind ``challenge_id``,
  ``confirmation_id``, ``order_fingerprint``, ``total_amount``, ``step``, and
  hashed ``X-Genie-Thread-Id``.
- ``Idempotency-Key`` headers are stored exclusively as SHA-256 hashes in
  ``__approval_idempotency`` records so sequential or concurrent retries of a
  Step-1 request replay the original Step-1 result without granting Step 2 or
  placing an order.
- Atomic challenge consumption serializes on ``user_profiles FOR UPDATE``
  (matching the canonical lock order in ``cart_service`` and ``order_service``).
- Runs zero outbound LLM calls.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.logging import redact_sensitive_text
from app.db.session import get_session_factory
from app.models.chat import ChatMessage as ChatMessageRow
from app.models.enums import ConfirmationStatusEnum
from app.models.order import OrderConfirmation
from app.models.user import UserProfile
from app.schemas.order import OrderConsentRequest, OrderPlaceRequest
from app.services import cart_service, order_service

if TYPE_CHECKING:
    from app.agent.orchestrator import AgentEvent, ToolAuditRecord

logger = logging.getLogger("twiggy_genie.chat_consent")

CHAT_CONSENT_CHANNEL = "chat_consent"
STEP1_PROMPT_MARKER = "Step 1 of 2 approval recorded"
APPROVAL_CHALLENGE_TOOL = "__approval_challenge"
APPROVAL_IDEMPOTENCY_TOOL = "__approval_idempotency"

_MAX_AFFIRMATIVE_CHARS = 120
_INTERNAL_SPACES_RE = re.compile(r"[ \t]+")
_OPAQUE_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

# Closed allowlist of unambiguous standalone affirmative phrases (lowercased,
# internal whitespace normalized, optional single trailing '.' or '!').
_EXPLICIT_AFFIRMATIVE_PHRASES: frozenset[str] = frozenset(
    {
        "yes",
        "yes please",
        "yes, please",
        "yes place order",
        "yes, place order",
        "yes place the order",
        "yes, place the order",
        "yes place it",
        "yes, place it",
        "yes go ahead",
        "yes, go ahead",
        "yes confirm",
        "yes, confirm",
        "yes confirm order",
        "yes, confirm order",
        "yes confirm the order",
        "yes, confirm the order",
        "yes go ahead and place the order",
        "yes, go ahead and place the order",
        "yes go ahead and place it",
        "yes, go ahead and place it",
        "confirm",
        "confirm order",
        "confirm the order",
        "place order",
        "place the order",
        "place it",
        "go ahead and place the order",
        "go ahead and place it",
    }
)


def hash_opaque_identifier(raw: str | None) -> str | None:
    """Return a deterministic lowercase SHA-256 hex digest, never storing raw keys."""
    if raw is None:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_opaque_header(raw: str | None, *, header_name: str) -> str | None:
    """Validate an optional opaque correlation/idempotency header."""
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    if not _OPAQUE_KEY_RE.fullmatch(value):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message=f"Invalid {header_name} header.",
            details={"header": header_name},
        )
    return value


def parse_challenge_header(raw: str | None) -> UUID | None:
    """Validate an optional canonical hyphenated UUID challenge header."""
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Invalid X-Approval-Challenge header.",
            details={"header": "X-Approval-Challenge"},
        ) from exc
    if str(parsed) != value.lower():
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Invalid X-Approval-Challenge header.",
            details={"header": "X-Approval-Challenge"},
        )
    return parsed


def build_approval_challenge_payload(
    *,
    confirmation_id: UUID,
    order_fingerprint: str,
    total_amount: int,
    step: Literal[1, 2],
    requires_second_confirmation: bool,
    thread_key: str | None,
    prior_request_key: str | None = None,
) -> dict[str, object]:
    """Construct a server-issued, single-use approval challenge payload."""
    challenge_id = str(uuid4())
    return {
        "kind": "approval_challenge",
        "challenge_id": challenge_id,
        "confirmation_id": str(confirmation_id),
        "order_fingerprint": order_fingerprint,
        "total_amount": int(total_amount),
        "step": int(step),
        "requires_second_confirmation": bool(requires_second_confirmation),
        "status": "open",
        "thread_key": thread_key,
        "prior_request_key": prior_request_key,
    }


def is_explicit_affirmative(message: str) -> bool:
    """Return True iff raw user text is a standalone, unambiguous confirmation."""
    if not isinstance(message, str) or len(message) > _MAX_AFFIRMATIVE_CHARS:
        return False
    # Reject control characters, newlines, quotes, backticks, and questions.
    if any(ch in message for ch in ("\x00", "\n", "\r", "?", '"', "'", "`")):
        return False
    trimmed = message.strip(" \t")
    if not trimmed:
        return False
    if trimmed[-1] in (".", "!"):
        trimmed = trimmed[:-1].rstrip(" \t")
    if not trimmed or trimmed[-1] in (".", "!"):
        return False
    normalized = _INTERNAL_SPACES_RE.sub(" ", trimmed).lower()
    return normalized in _EXPLICIT_AFFIRMATIVE_PHRASES


@dataclass(frozen=True)
class ChatConfirmationPlan:
    """Validated context-bound approval plan tied to an exact server challenge."""

    kind: Literal[
        "idempotent_replay",
        "stale_challenge",
        "expired",
        "step1_only",
        "step1_and_place",
        "step2_and_place",
    ]
    confirmation_id: UUID
    order_fingerprint: str
    total_amount: int
    requires_second_confirmation: bool
    challenge_row_id: int | None = None
    challenge_id: str | None = None
    step: Literal[1, 2] = 1
    request_key: str | None = None
    thread_key: str | None = None
    replay_text: str | None = None
    replay_response_mode: Literal["verified_mutation", "rejected_mutation"] = "verified_mutation"
    replay_challenge_id: str | None = None


@dataclass(frozen=True)
class ChatConfirmationResult:
    """Completed deterministic chat-confirmation turn summary."""

    outcome: Literal["final_answer", "uncertain_mutation"]
    response_mode: Literal["verified_mutation", "rejected_mutation", "unknown_mutation"]
    final_text: str
    tool_records: list[ToolAuditRecord]
    tool_call_count: int
    persist_transcript: bool = True
    approval_idempotency: dict[str, object] | None = None
    approval_challenge_template: dict[str, object] | None = None
    next_challenge_id: str | None = None
    supersede_open_challenges: bool = False


def _to_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


async def _find_idempotency_record(
    session: AsyncSession,
    *,
    user_id: UUID,
    request_key: str,
) -> dict[str, object] | None:
    row = (
        await session.execute(
            select(ChatMessageRow.tool_payload)
            .where(
                ChatMessageRow.user_id == user_id,
                ChatMessageRow.role == "tool",
                ChatMessageRow.tool_name == APPROVAL_IDEMPOTENCY_TOOL,
                ChatMessageRow.tool_payload["request_key"].astext == request_key,
            )
            .order_by(ChatMessageRow.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return dict(row) if isinstance(row, dict) else None


async def _find_latest_challenge_row(
    session: AsyncSession,
    *,
    user_id: UUID,
) -> tuple[int, dict[str, object]] | None:
    row = (
        await session.execute(
            select(ChatMessageRow.id, ChatMessageRow.tool_payload)
            .where(
                ChatMessageRow.user_id == user_id,
                ChatMessageRow.role == "tool",
                ChatMessageRow.tool_name == APPROVAL_CHALLENGE_TOOL,
            )
            .order_by(ChatMessageRow.id.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).first()
    if row is None or not isinstance(row[1], dict):
        return None
    return int(row[0]), dict(row[1])


async def _has_intervening_messages(
    session: AsyncSession,
    *,
    user_id: UUID,
    after_row_id: int,
) -> bool:
    intervening = (
        await session.execute(
            select(ChatMessageRow.id)
            .where(
                ChatMessageRow.user_id == user_id,
                ChatMessageRow.role.in_(("user", "assistant")),
                ChatMessageRow.id > after_row_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return intervening is not None


async def _active_step2_challenge_id(
    session: AsyncSession,
    *,
    user_id: UUID,
    confirmation_id: UUID,
    thread_key: str | None,
) -> str | None:
    latest = await _find_latest_challenge_row(session, user_id=user_id)
    if latest is None:
        return None
    row_id, payload = latest
    if (
        payload.get("status") != "open"
        or payload.get("confirmation_id") != str(confirmation_id)
        or payload.get("step") != 2
        or payload.get("thread_key") != thread_key
    ):
        return None
    if await _has_intervening_messages(session, user_id=user_id, after_row_id=row_id):
        return None
    raw_cid = payload.get("challenge_id")
    return raw_cid if isinstance(raw_cid, str) else None


async def inspect_chat_confirmation(
    session: AsyncSession,
    user_id: UUID,
    raw_user_message: str,
    *,
    idempotency_key: str | None = None,
    thread_id: str | None = None,
    challenge_id: UUID | None = None,
) -> ChatConfirmationPlan | None:
    """Resolve whether raw_user_message answers the active context-bound challenge.

    Returns ``None`` when the message is not a standalone affirmative, when no
    open server-issued challenge exists, when later conversation turns occurred,
    or when the ``X-Genie-Thread-Id`` binding does not match (allowing normal
    orchestration so unrelated replies like "Yes" to desserts still work).
    """
    request_key = hash_opaque_identifier(idempotency_key)
    thread_key = hash_opaque_identifier(thread_id)
    is_affirmative = is_explicit_affirmative(raw_user_message)

    # Check request-idempotency FIRST so retrying an earlier Step-1 or placement
    # request replays the cached outcome even after state advanced or expired.
    if request_key is not None:
        idem = await _find_idempotency_record(
            session, user_id=user_id, request_key=request_key
        )
        if idem is not None:
            if not is_affirmative:
                raise AppError(
                    status_code=409,
                    code="CONFLICT",
                    message="Idempotency-Key was already used for an approval request.",
                    details={},
                )
            cid_raw = idem.get("confirmation_id")
            parsed_cid = UUID(str(cid_raw)) if cid_raw else UUID(int=0)
            replay_mode: Literal["verified_mutation", "rejected_mutation"] = (
                "rejected_mutation"
                if idem.get("response_mode") == "rejected_mutation"
                else "verified_mutation"
            )
            replay_next_challenge: str | None = None
            if idem.get("outcome") == "step1_recorded" and cid_raw:
                replay_next_challenge = await _active_step2_challenge_id(
                    session,
                    user_id=user_id,
                    confirmation_id=parsed_cid,
                    thread_key=thread_key,
                )
            return ChatConfirmationPlan(
                kind="idempotent_replay",
                confirmation_id=parsed_cid,
                order_fingerprint="",
                total_amount=0,
                requires_second_confirmation=idem.get("outcome") == "step1_recorded",
                step=int(idem.get("step", 1)),  # type: ignore[arg-type]
                request_key=request_key,
                thread_key=thread_key,
                replay_text=str(
                    idem.get("final_text")
                    or "This approval request was already processed; no duplicate action was taken."
                ),
                replay_response_mode=replay_mode,
                replay_challenge_id=replay_next_challenge,
            )

    if not is_affirmative:
        return None

    latest = await _find_latest_challenge_row(session, user_id=user_id)
    if latest is None:
        # No chat-issued preview prompt exists (e.g. external MCP/REST preview).
        if challenge_id is not None:
            return ChatConfirmationPlan(
                kind="stale_challenge",
                confirmation_id=UUID(int=0),
                order_fingerprint="",
                total_amount=0,
                requires_second_confirmation=False,
                request_key=request_key,
                thread_key=thread_key,
            )
        return None

    row_id, payload = latest
    raw_cid = payload.get("confirmation_id")
    raw_fp = payload.get("order_fingerprint")
    raw_total = payload.get("total_amount")
    raw_step = payload.get("step")
    raw_ch_id = payload.get("challenge_id")
    raw_req2 = payload.get("requires_second_confirmation")
    raw_thread = payload.get("thread_key")

    if (
        payload.get("status") != "open"
        or not isinstance(raw_cid, str)
        or not isinstance(raw_fp, str)
        or not isinstance(raw_total, int)
        or raw_step not in (1, 2)
        or not isinstance(raw_ch_id, str)
        or not isinstance(raw_req2, bool)
    ):
        if challenge_id is not None:
            return ChatConfirmationPlan(
                kind="stale_challenge",
                confirmation_id=UUID(int=0),
                order_fingerprint="",
                total_amount=0,
                requires_second_confirmation=False,
                request_key=request_key,
                thread_key=thread_key,
            )
        return None

    if await _has_intervening_messages(session, user_id=user_id, after_row_id=row_id):
        # Conversation moved on (e.g. desserts topic or prior "No"); do NOT bind.
        if challenge_id is not None:
            return ChatConfirmationPlan(
                kind="stale_challenge",
                confirmation_id=UUID(raw_cid),
                order_fingerprint=raw_fp,
                total_amount=raw_total,
                requires_second_confirmation=raw_req2,
                request_key=request_key,
                thread_key=thread_key,
            )
        return None

    # Thread binding protects against cleared chats, reloads, and other browser tabs.
    if raw_thread != thread_key:
        if challenge_id is not None:
            return ChatConfirmationPlan(
                kind="stale_challenge",
                confirmation_id=UUID(raw_cid),
                order_fingerprint=raw_fp,
                total_amount=raw_total,
                requires_second_confirmation=raw_req2,
                request_key=request_key,
                thread_key=thread_key,
            )
        return None

    # Challenge ID mismatch (when client supplies X-Approval-Challenge) fails closed.
    if challenge_id is not None and str(challenge_id) != raw_ch_id:
        return ChatConfirmationPlan(
            kind="stale_challenge",
            confirmation_id=UUID(raw_cid),
            order_fingerprint=raw_fp,
            total_amount=raw_total,
            requires_second_confirmation=raw_req2,
            request_key=request_key,
            thread_key=thread_key,
        )

    # Belt-and-suspenders: the exact Step-1 request key can never satisfy Step 2.
    if (
        raw_step == 2
        and request_key is not None
        and request_key == payload.get("prior_request_key")
    ):
        return ChatConfirmationPlan(
            kind="idempotent_replay",
            confirmation_id=UUID(raw_cid),
            order_fingerprint=raw_fp,
            total_amount=raw_total,
            requires_second_confirmation=True,
            step=1,
            request_key=request_key,
            thread_key=thread_key,
            replay_text=_format_step1_text(UUID(raw_cid), raw_total),
            replay_response_mode="verified_mutation",
            replay_challenge_id=raw_ch_id,
        )

    conf_id = UUID(raw_cid)
    confirmation = (
        await session.execute(
            select(OrderConfirmation)
            .where(
                OrderConfirmation.confirmation_id == conf_id,
                OrderConfirmation.user_id == user_id,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if confirmation is None or confirmation.status != ConfirmationStatusEnum.PENDING:
        return ChatConfirmationPlan(
            kind="stale_challenge",
            confirmation_id=conf_id,
            order_fingerprint=raw_fp,
            total_amount=raw_total,
            requires_second_confirmation=raw_req2,
            challenge_row_id=row_id,
            challenge_id=raw_ch_id,
            step=raw_step,
            request_key=request_key,
            thread_key=thread_key,
        )

    raw_now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    db_now = _to_utc(raw_now)
    if _to_utc(confirmation.expires_at) <= db_now:
        return ChatConfirmationPlan(
            kind="expired",
            confirmation_id=conf_id,
            order_fingerprint=raw_fp,
            total_amount=raw_total,
            requires_second_confirmation=raw_req2,
            challenge_row_id=row_id,
            challenge_id=raw_ch_id,
            step=raw_step,
            request_key=request_key,
            thread_key=thread_key,
        )

    if (
        confirmation.order_fingerprint != raw_fp
        or int(confirmation.total_amount) != raw_total
        or bool(confirmation.requires_second_confirmation) != raw_req2
    ):
        return ChatConfirmationPlan(
            kind="stale_challenge",
            confirmation_id=conf_id,
            order_fingerprint=raw_fp,
            total_amount=raw_total,
            requires_second_confirmation=raw_req2,
            challenge_row_id=row_id,
            challenge_id=raw_ch_id,
            step=raw_step,
            request_key=request_key,
            thread_key=thread_key,
        )

    if raw_step == 1 and confirmation.first_consented_at is None:
        return ChatConfirmationPlan(
            kind="step1_only" if raw_req2 else "step1_and_place",
            confirmation_id=conf_id,
            order_fingerprint=raw_fp,
            total_amount=raw_total,
            requires_second_confirmation=raw_req2,
            challenge_row_id=row_id,
            challenge_id=raw_ch_id,
            step=1,
            request_key=request_key,
            thread_key=thread_key,
        )

    if (
        raw_step == 2
        and raw_req2
        and confirmation.first_consented_at is not None
        and confirmation.second_consented_at is None
        and confirmation.consent_channel == CHAT_CONSENT_CHANNEL
    ):
        return ChatConfirmationPlan(
            kind="step2_and_place",
            confirmation_id=conf_id,
            order_fingerprint=raw_fp,
            total_amount=raw_total,
            requires_second_confirmation=True,
            challenge_row_id=row_id,
            challenge_id=raw_ch_id,
            step=2,
            request_key=request_key,
            thread_key=thread_key,
        )

    # State drifted externally (e.g. REST already recorded Step 1/2): do not guess.
    return ChatConfirmationPlan(
        kind="stale_challenge",
        confirmation_id=conf_id,
        order_fingerprint=raw_fp,
        total_amount=raw_total,
        requires_second_confirmation=raw_req2,
        challenge_row_id=row_id,
        challenge_id=raw_ch_id,
        step=raw_step,
        request_key=request_key,
        thread_key=thread_key,
    )


async def _atomic_claim_challenge(
    session: AsyncSession,
    *,
    user_id: UUID,
    plan: ChatConfirmationPlan,
) -> tuple[Literal["claimed", "replayed", "stale"], dict[str, object] | None]:
    """Serialize on user_profiles FOR UPDATE, check idempotency, and claim single-use challenge."""
    assert plan.challenge_row_id is not None
    async with session.begin():
        await session.execute(
            select(UserProfile.user_id)
            .where(UserProfile.user_id == user_id)
            .with_for_update()
        )
        if plan.request_key is not None:
            idem = await _find_idempotency_record(
                session, user_id=user_id, request_key=plan.request_key
            )
            if idem is not None:
                return "replayed", idem

        if await _has_intervening_messages(
            session, user_id=user_id, after_row_id=plan.challenge_row_id
        ):
            await session.execute(
                text(
                    """
                    UPDATE chat_messages
                    SET tool_payload = jsonb_set(
                        tool_payload,
                        '{status}',
                        to_jsonb(CAST('superseded' AS text)),
                        false
                    )
                    WHERE id = :row_id
                      AND user_id = :uid
                      AND role = 'tool'
                      AND tool_name = :tool_name
                      AND tool_payload->>'status' = 'open'
                    """
                ),
                {
                    "row_id": plan.challenge_row_id,
                    "uid": user_id,
                    "tool_name": APPROVAL_CHALLENGE_TOOL,
                },
            )
            return "stale", None

        updated = (
            await session.execute(
                text(
                    """
                    UPDATE chat_messages
                    SET tool_payload = jsonb_set(
                        tool_payload,
                        '{status}',
                        to_jsonb(CAST('consumed' AS text)),
                        false
                    )
                    WHERE id = :row_id
                      AND user_id = :uid
                      AND role = 'tool'
                      AND tool_name = :tool_name
                      AND tool_payload->>'status' = 'open'
                      AND tool_payload->>'challenge_id' = :challenge_id
                      AND tool_payload->>'confirmation_id' = :confirmation_id
                    RETURNING id
                    """
                ),
                {
                    "row_id": plan.challenge_row_id,
                    "uid": user_id,
                    "tool_name": APPROVAL_CHALLENGE_TOOL,
                    "challenge_id": plan.challenge_id,
                    "confirmation_id": str(plan.confirmation_id),
                },
            )
        ).first()
        if updated is None:
            return "stale", None
        return "claimed", None


def _build_idempotency_payload(
    *,
    request_key: str | None,
    confirmation_id: UUID,
    step: int,
    outcome: str,
    response_mode: str,
    final_text: str,
    order_id: str | None = None,
) -> dict[str, object] | None:
    if request_key is None:
        return None
    return {
        "kind": "approval_idempotency",
        "request_key": request_key,
        "confirmation_id": str(confirmation_id),
        "step": int(step),
        "outcome": outcome,
        "response_mode": response_mode,
        "final_text": final_text,
        "order_id": order_id,
    }


def _format_placed_text(order_dict: dict[str, object]) -> str:
    order_id = order_dict.get("id")
    status = order_dict.get("status")
    restaurant_id = order_dict.get("restaurant_id")
    total_amount = order_dict.get("total_amount")
    eta_minutes = order_dict.get("eta_minutes")
    eta_note = " (estimated)" if order_dict.get("eta_is_estimated") else ""
    total_str = f"{total_amount:,}" if isinstance(total_amount, int) else str(total_amount)
    return (
        f"Order {order_id} is {status} at restaurant {restaurant_id} for "
        f"₹{total_str} (ETA: {eta_minutes} min{eta_note}). "
        f"View and track it at /orders/{order_id}."
    )


def _format_step1_text(confirmation_id: UUID, total_amount: int) -> str:
    return (
        f"{STEP1_PROMPT_MARKER} for confirmation {confirmation_id} "
        f"(₹{total_amount:,}). Because this total exceeds ₹2,000, no order has "
        "been placed yet. Reply \"Yes\" in a new message to confirm Step 2 and "
        f"place the order, or complete Step 2 at /orders/confirm/{confirmation_id}."
    )


async def execute_chat_confirmation(
    user_id: UUID,
    plan: ChatConfirmationPlan,
    *,
    on_event: Callable[[AgentEvent], Awaitable[None]],
    availability_now: datetime | None = None,
) -> ChatConfirmationResult:
    """Execute a context-bound approval plan and emit SSE-compatible events."""
    from app.agent.orchestrator import (
        CartUpdatedEvent,
        MessageDeltaEvent,
        OrderUpdatedEvent,
        ToolAuditRecord,
        ToolCallEvent,
        ToolResultEvent,
        TurnCompletedEvent,
        TurnErrorEvent,
    )

    cid = plan.confirmation_id
    tool_records: list[ToolAuditRecord] = []

    if plan.kind == "idempotent_replay":
        final_text = (
            plan.replay_text
            or "This approval request was already processed; no duplicate action was taken."
        )
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="final_answer",
                response_mode=plan.replay_response_mode,
                tool_calls=0,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="final_answer",
            response_mode=plan.replay_response_mode,
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=0,
            persist_transcript=False,
            next_challenge_id=plan.replay_challenge_id,
        )

    if plan.kind == "stale_challenge":
        final_text = (
            "That order approval prompt is no longer active or does not match "
            "this conversation. No order was placed. Please ask me for a fresh "
            "order preview or review your basket in checkout."
        )
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="final_answer",
                response_mode="rejected_mutation",
                tool_calls=0,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="final_answer",
            response_mode="rejected_mutation",
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=0,
            supersede_open_challenges=True,
        )

    if plan.kind == "expired":
        final_text = (
            f"Your order preview has expired (confirmation_id: {cid}). "
            "No order was placed. Please ask me to preview your order again "
            "or review your basket in checkout."
        )
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="final_answer",
                response_mode="rejected_mutation",
                tool_calls=0,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="final_answer",
            response_mode="rejected_mutation",
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=0,
            supersede_open_challenges=True,
        )

    session_factory = get_session_factory()

    # Atomically claim the single-use challenge under user_profiles FOR UPDATE.
    async with session_factory() as session:
        claim_state, replay_row = await _atomic_claim_challenge(
            session, user_id=user_id, plan=plan
        )

    if claim_state == "replayed" and replay_row is not None:
        replay_mode: Literal["verified_mutation", "rejected_mutation"] = (
            "rejected_mutation"
            if replay_row.get("response_mode") == "rejected_mutation"
            else "verified_mutation"
        )
        final_text = str(
            replay_row.get("final_text")
            or "This approval request was already processed; no duplicate action was taken."
        )
        replay_next_challenge: str | None = None
        if replay_row.get("outcome") == "step1_recorded":
            async with session_factory() as session:
                replay_next_challenge = await _active_step2_challenge_id(
                    session,
                    user_id=user_id,
                    confirmation_id=cid,
                    thread_key=plan.thread_key,
                )
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="final_answer",
                response_mode=replay_mode,
                tool_calls=0,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="final_answer",
            response_mode=replay_mode,
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=0,
            persist_transcript=False,
            next_challenge_id=replay_next_challenge,
        )

    if claim_state != "claimed":
        final_text = (
            "That order approval prompt is no longer active or was already used. "
            "No order was placed."
        )
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="final_answer",
                response_mode="rejected_mutation",
                tool_calls=0,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="final_answer",
            response_mode="rejected_mutation",
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=0,
            persist_transcript=False,
        )

    # Step 1 for high-value orders (> INR 2,000): record Step 1 ONLY, do NOT place.
    if plan.kind == "step1_only":
        try:
            async with session_factory() as session:
                await order_service.record_consent(
                    session,
                    user_id,
                    cid,
                    OrderConsentRequest(
                        step=1,
                        order_fingerprint=plan.order_fingerprint,
                        total_amount=plan.total_amount,
                    ),
                    consent_channel=CHAT_CONSENT_CHANNEL,
                    now=availability_now,
                )
        except AppError as exc:
            final_text = f"No order was placed. {redact_sensitive_text(exc.message)}"
            await on_event(MessageDeltaEvent(text=final_text))
            await on_event(
                TurnCompletedEvent(
                    outcome="final_answer",
                    response_mode="rejected_mutation",
                    tool_calls=0,
                    final_text=final_text,
                )
            )
            return ChatConfirmationResult(
                outcome="final_answer",
                response_mode="rejected_mutation",
                final_text=final_text,
                tool_records=tool_records,
                tool_call_count=0,
                approval_idempotency=_build_idempotency_payload(
                    request_key=plan.request_key,
                    confirmation_id=cid,
                    step=1,
                    outcome="rejected",
                    response_mode="rejected_mutation",
                    final_text=final_text,
                ),
            )

        final_text = _format_step1_text(cid, plan.total_amount)
        step2_challenge = build_approval_challenge_payload(
            confirmation_id=cid,
            order_fingerprint=plan.order_fingerprint,
            total_amount=plan.total_amount,
            step=2,
            requires_second_confirmation=True,
            thread_key=plan.thread_key,
            prior_request_key=plan.request_key,
        )
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="final_answer",
                response_mode="verified_mutation",
                tool_calls=0,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="final_answer",
            response_mode="verified_mutation",
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=0,
            approval_idempotency=_build_idempotency_payload(
                request_key=plan.request_key,
                confirmation_id=cid,
                step=1,
                outcome="step1_recorded",
                response_mode="verified_mutation",
                final_text=final_text,
            ),
            approval_challenge_template=step2_challenge,
            next_challenge_id=str(step2_challenge["challenge_id"]),
        )

    # Record the exact required consent step (1 for <= INR 2,000; 2 for > INR 2,000).
    consent_step = 2 if plan.kind == "step2_and_place" else 1
    try:
        async with session_factory() as session:
            await order_service.record_consent(
                session,
                user_id,
                cid,
                OrderConsentRequest(
                    step=consent_step,
                    order_fingerprint=plan.order_fingerprint,
                    total_amount=plan.total_amount,
                ),
                consent_channel=CHAT_CONSENT_CHANNEL,
                now=availability_now,
            )
    except AppError as exc:
        final_text = f"No order was placed. {redact_sensitive_text(exc.message)}"
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="final_answer",
                response_mode="rejected_mutation",
                tool_calls=0,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="final_answer",
            response_mode="rejected_mutation",
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=0,
            approval_idempotency=_build_idempotency_payload(
                request_key=plan.request_key,
                confirmation_id=cid,
                step=consent_step,
                outcome="rejected",
                response_mode="rejected_mutation",
                final_text=final_text,
            ),
        )

    # Atomic order placement through authoritative order_service.place_order().
    safe_args = {"confirmation_id": str(cid)}
    await on_event(ToolCallEvent(tool="place_order", args=safe_args))
    try:
        async with session_factory() as session:
            placed = await order_service.place_order(
                session,
                user_id,
                OrderPlaceRequest(confirmation_id=cid),
                now=availability_now,
            )
    except AppError as exc:
        record = ToolAuditRecord(
            tool="place_order",
            arguments=safe_args,
            status="rejected",
            error_code=exc.code,
            summary={"error_code": exc.code},
        )
        tool_records.append(record)
        await on_event(
            ToolResultEvent(
                tool="place_order",
                ok=False,
                status="rejected",
                summary={"error_code": exc.code},
                error_code=exc.code,
            )
        )
        final_text = f"No order was placed. {redact_sensitive_text(exc.message)}"
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="final_answer",
                response_mode="rejected_mutation",
                tool_calls=1,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="final_answer",
            response_mode="rejected_mutation",
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=1,
            approval_idempotency=_build_idempotency_payload(
                request_key=plan.request_key,
                confirmation_id=cid,
                step=consent_step,
                outcome="rejected",
                response_mode="rejected_mutation",
                final_text=final_text,
            ),
        )
    except Exception:
        logger.error("Unexpected error during chat order placement for confirmation_id=%s", cid)
        record = ToolAuditRecord(
            tool="place_order",
            arguments=safe_args,
            status="unknown",
            error_code="MUTATION_OUTCOME_UNKNOWN",
            summary={"error_code": "MUTATION_OUTCOME_UNKNOWN"},
        )
        tool_records.append(record)
        await on_event(
            ToolResultEvent(
                tool="place_order",
                ok=False,
                status="unknown",
                summary={"error_code": "MUTATION_OUTCOME_UNKNOWN"},
                error_code="MUTATION_OUTCOME_UNKNOWN",
            )
        )
        await on_event(
            TurnErrorEvent(
                code="MUTATION_OUTCOME_UNKNOWN",
                message=(
                    "The outcome of place_order could not be confirmed. "
                    "Please check your current cart or order history before retrying."
                ),
            )
        )
        final_text = (
            "The outcome of place_order could not be confirmed. Please check "
            "your current cart or order history before attempting another action."
        )
        await on_event(MessageDeltaEvent(text=final_text))
        await on_event(
            TurnCompletedEvent(
                outcome="uncertain_mutation",
                response_mode="unknown_mutation",
                tool_calls=1,
                final_text=final_text,
            )
        )
        return ChatConfirmationResult(
            outcome="uncertain_mutation",
            response_mode="unknown_mutation",
            final_text=final_text,
            tool_records=tool_records,
            tool_call_count=1,
        )

    order_dict = placed.order.model_dump(mode="json")
    summary = {
        "order_id": str(placed.order.id),
        "status": placed.order.status.value,
        "total_amount": int(placed.order.total_amount),
    }
    record = ToolAuditRecord(
        tool="place_order",
        arguments=safe_args,
        status="ok",
        error_code=None,
        summary=summary,
    )
    tool_records.append(record)
    await on_event(
        ToolResultEvent(
            tool="place_order",
            ok=True,
            status="ok",
            summary=summary,
            error_code=None,
        )
    )

    try:
        async with session_factory() as session:
            fresh_cart = await cart_service.get_cart(
                session, user_id, now=availability_now
            )
        await on_event(CartUpdatedEvent(cart=fresh_cart.model_dump(mode="json")))
    except Exception:
        logger.warning("Failed to fetch post-placement cart snapshot for user_id=%s", user_id)

    await on_event(OrderUpdatedEvent(order=order_dict))
    final_text = _format_placed_text(order_dict)
    await on_event(MessageDeltaEvent(text=final_text))
    await on_event(
        TurnCompletedEvent(
            outcome="final_answer",
            response_mode="verified_mutation",
            tool_calls=1,
            final_text=final_text,
        )
    )
    return ChatConfirmationResult(
        outcome="final_answer",
        response_mode="verified_mutation",
        final_text=final_text,
        tool_records=tool_records,
        tool_call_count=1,
        approval_idempotency=_build_idempotency_payload(
            request_key=plan.request_key,
            confirmation_id=cid,
            step=consent_step,
            outcome="order_placed",
            response_mode="verified_mutation",
            final_text=final_text,
            order_id=str(placed.order.id),
        ),
    )


__all__ = [
    "APPROVAL_CHALLENGE_TOOL",
    "APPROVAL_IDEMPOTENCY_TOOL",
    "CHAT_CONSENT_CHANNEL",
    "STEP1_PROMPT_MARKER",
    "ChatConfirmationPlan",
    "ChatConfirmationResult",
    "build_approval_challenge_payload",
    "execute_chat_confirmation",
    "hash_opaque_identifier",
    "inspect_chat_confirmation",
    "is_explicit_affirmative",
    "parse_challenge_header",
    "parse_opaque_header",
]
