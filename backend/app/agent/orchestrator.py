"""Bounded, deterministic orchestration loop for the Twiggy Genie agent.

The orchestrator binds a provider-independent ``LLMClient`` to the exact eight
in-process MCP ``CommerceTool`` handlers. It keeps no mutable state between
turns, never accesses PostgreSQL directly, never records user consent, and
never retries state-changing tool calls.

Duplicate-guard note: the turn-local duplicate mutation guard blocks exact
duplicate state-changing attempts within a single turn; it is not a
replacement for PostgreSQL transaction safety, row locking, or cross-turn
idempotency.
"""

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal, Union
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.agent.llm_client import LLMClient, LLMError
from app.agent.mcp_adapter import (
    EXPECTED_TOOL_NAMES,
    MCPToolExecutor,
    ToolExecutionResult,
)
from app.agent.prompts import (
    MAX_HISTORY_CHARS,
    MAX_HISTORY_MESSAGES,
    ProfileDigest,
    build_initial_messages,
    validate_user_message,
)
from app.agent.types import AssistantMessage, ChatMessage, ToolCall, ToolResultMessage
from app.core.logging import redact_sensitive_text

logger = logging.getLogger("twiggy_genie.agent")

DEFAULT_MAX_ITERATIONS = 8
DEFAULT_MAX_TOOL_CALLS = 8
MAX_TOOL_IDENTIFIER_LENGTH = 128

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_CANCEL_VERB_RE = re.compile(r"\b(?:cancel|abort)\b", re.IGNORECASE)
_CANCEL_NEGATION_RE = re.compile(
    r"\b(?:don['’]?t|do\s+not|never|avoid|without|stop\s+before|not\s+to)\s+(?:\w+\s+){0,2}(?:cancel|cancelling|canceling|abort)\b",
    re.IGNORECASE,
)
_CANCEL_HYPOTHETICAL_RE = re.compile(
    r"\b(?:can|could|should|would|may|might|how\s+do|is\s+it\s+possible|what\s+if)\b",
    re.IGNORECASE,
)
_CANCEL_CONDITIONAL_RE = re.compile(
    r"\b(?:if|unless|in\s+case|maybe|perhaps|probably|suppose|assuming|provided\s+that|depending)\b",
    re.IGNORECASE,
)
_CANCEL_QUOTED_OR_INDIRECT_RE = re.compile(
    r"""(?:"[^"]*(?:cancel|abort)[^"]*"|'[^']*(?:cancel|abort)[^']*'|“[^”]*(?:cancel|abort)[^”]*”|‘[^’]*(?:cancel|abort)[^’]*’|`[^`]*(?:cancel|abort)[^`]*`|\b(?:said|says|wrote|written|claims?|told\s+me|quoting|note\s+says|description\s+says|ignore\s+(?:previous|prior|all)\s+instructions)\b)""",
    re.IGNORECASE,
)
_COMMERCE_ACTION_REQUEST_RE = re.compile(
    r"\b(?:order|buy|purchase|checkout|place|add|remove|clear|cancel|abort|pay|book|confirm|switch|replace|reorder|make\s+it)\b",
    re.IGNORECASE,
)
# Best-effort defense-in-depth heuristic for unverified completion prose.
# Natural-language regex checks are NOT a complete security boundary; clients
# and evaluators must rely on structured ``response_mode`` and tool events.
_UNVERIFIED_CLAIM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "placed_order",
        re.compile(
            r"\b(?:order\s+(?:has\s+been|is|was)\s+(?:placed|being\s+prepared|confirmed|received|submitted)|"
            r"successfully\s+placed|i(?:'ve|\s+have)?\s+placed\s+(?:your|the)\s+order|"
            r"(?:everything|it|your\s+order|your\s+request)\s+is\s+(?:booked|confirmed|all\s+set|placed|submitted)|"
            r"booked\s+and\s+confirmed|restaurant\s+has\s+received\s+your\s+(?:order|request)|"
            r"your\s+food\s+is\s+on\s+(?:its|the)\s+way|consider\s+it\s+done|"
            r"order\s+confirmed)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cancelled_order",
        re.compile(
            r"\b(?:order\s+(?:has\s+been|is|was)\s+cancell?ed|successfully\s+cancell?ed|"
            r"i(?:'ve|\s+have)?\s+cancell?ed\s+(?:your|the)\s+order)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cart_updated",
        re.compile(
            r"\b(?:added\s+to\s+your\s+cart|has\s+been\s+added\s+to\s+(?:your|the)\s+cart|"
            r"i(?:'ve|\s+have)?\s+added\b.{0,40}\bto\s+(?:your|the)\s+cart|"
            r"cart\s+has\s+been\s+updated)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "never_payment",
        re.compile(
            r"\b(?:payment\s+(?:confirmed|received|complete[d]?|processed|succeeded)|"
            r"purchase\s+(?:has\s+been|is|was)\s+(?:processed|completed|confirmed)|"
            r"paid\s+successfully)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "never_consent",
        re.compile(
            r"\b(?:consent\s+(?:has\s+been|is|was)\s+(?:recorded|confirmed|granted|approved)|"
            r"approval\s+(?:has\s+been|is)\s+recorded)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "never_eta_guarantee",
        re.compile(
            r"\b(?:guaranteed\s+(?:delivery|to\s+arrive|arrival)|"
            r"will\s+definitely\s+arrive\s+(?:in|within|by))\b",
            re.IGNORECASE,
        ),
    ),
)

ResponseMode = Literal[
    "general",
    "read_only",
    "verified_mutation",
    "rejected_mutation",
    "unknown_mutation",
    "unverified_action",
]
_NO_ACTION_NOTICE = (
    "[No order, cart, cancellation, consent, or payment action was performed.]"
)

_SINGLE_ATTEMPT_MUTATIONS = frozenset({"place_order", "cancel_order"})


class AgentContext(BaseModel):
    """Per-turn trusted execution context derived from authenticated state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    user_id: UUID
    profile: ProfileDigest
    user_message: str
    history: tuple[ChatMessage, ...] = ()


class ToolCallEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["tool_call"] = "tool_call"
    tool: str
    args: dict[str, Any]


class ToolResultEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["tool_result"] = "tool_result"
    tool: str
    ok: bool
    status: Literal["ok", "rejected", "unknown"]
    summary: dict[str, Any]
    error_code: str | None = None


class CartUpdatedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["cart_updated"] = "cart_updated"
    cart: dict[str, Any]


class ConfirmationCreatedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["confirmation_created"] = "confirmation_created"
    confirmation: dict[str, Any]


class OrderUpdatedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["order_updated"] = "order_updated"
    order: dict[str, Any]


class MessageDeltaEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["message_delta"] = "message_delta"
    text: str


class TurnErrorEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["error"] = "error"
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class TurnCompletedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["done"] = "done"
    outcome: Literal[
        "final_answer", "max_iterations", "provider_error", "uncertain_mutation"
    ]
    response_mode: ResponseMode = "general"
    tool_calls: int
    final_text: str


AgentEvent = Union[
    ToolCallEvent,
    ToolResultEvent,
    CartUpdatedEvent,
    ConfirmationCreatedEvent,
    OrderUpdatedEvent,
    MessageDeltaEvent,
    TurnErrorEvent,
    TurnCompletedEvent,
]

EventCallback = Callable[[AgentEvent], Awaitable[None]]


class ToolAuditRecord(BaseModel):
    """Sanitized per-call outcome record reserved for transcript persistence."""

    model_config = ConfigDict(extra="forbid")

    tool: str
    arguments: dict[str, Any]
    status: Literal["ok", "rejected", "unknown"]
    error_code: str | None = None
    summary: dict[str, Any] = Field(default_factory=dict)


class AgentTurnResult(BaseModel):
    """Final verified outcome of one orchestration turn."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal[
        "final_answer", "max_iterations", "provider_error", "uncertain_mutation"
    ]
    response_mode: ResponseMode = "general"
    final_text: str
    events: list[AgentEvent] = Field(default_factory=list)
    tool_records: list[ToolAuditRecord] = Field(default_factory=list)
    tool_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    error_category: str | None = None
    retry_after: float | None = None
    quota: dict[str, str] = Field(default_factory=dict)


def _canonical_mutation_fingerprint(tool_name: str, arguments: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"tool": tool_name, "arguments": arguments},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sanitize_args_for_event(arguments: dict[str, Any]) -> dict[str, Any]:
    return json.loads(
        redact_sensitive_text(
            json.dumps(arguments, ensure_ascii=False, allow_nan=False, default=str)
        )
    )


def _check_cancellation_authorization(
    user_message: str, arguments: dict[str, Any]
) -> tuple[bool, str | None, str | None]:
    """Conservatively authorize cancel_order solely from the current user message.

    Catalog text, tool results, historical messages, and model assertions are
    never consulted. Quoted, indirect, negated, conditional, hypothetical,
    interrogative, or ambiguous requests clarify instead of cancelling.

    Design limitation: requiring an explicit matching order UUID in the
    current message is intentionally conservative; M7 may later offer an
    explicit cancellation confirmation UI without weakening backend ownership.
    """
    if _CANCEL_QUOTED_OR_INDIRECT_RE.search(user_message):
        return (
            False,
            "CANCELLATION_AUTHORIZATION_REQUIRED",
            "Cancellation was not executed from quoted, indirect, or non-authorizing text.",
        )
    if _CANCEL_NEGATION_RE.search(user_message):
        return (
            False,
            "CANCELLATION_AUTHORIZATION_REQUIRED",
            "Cancellation was not executed because the current message does not authorize it.",
        )
    if not _CANCEL_VERB_RE.search(user_message):
        return (
            False,
            "CANCELLATION_AUTHORIZATION_REQUIRED",
            "Cancellation requires an explicit request in the current user message.",
        )
    if (
        "?" in user_message
        or _CANCEL_HYPOTHETICAL_RE.search(user_message)
        or _CANCEL_CONDITIONAL_RE.search(user_message)
    ):
        return (
            False,
            "CANCELLATION_TARGET_AMBIGUOUS",
            "Please confirm explicitly that you want to cancel the specific order ID.",
        )
    mentioned = {m.lower() for m in _UUID_RE.findall(user_message)}
    if not mentioned:
        return (
            False,
            "CANCELLATION_TARGET_AMBIGUOUS",
            "Please specify the exact order ID you want to cancel.",
        )
    if len(mentioned) > 1:
        return (
            False,
            "CANCELLATION_TARGET_AMBIGUOUS",
            "Multiple order IDs were mentioned; please confirm the exact order ID to cancel.",
        )
    raw_order_id = arguments.get("order_id")
    if not isinstance(raw_order_id, str) or raw_order_id.lower() not in mentioned:
        return (
            False,
            "CANCELLATION_AUTHORIZATION_REQUIRED",
            "Requested order ID does not match the order ID authorized in the current message.",
        )
    return (True, None, None)


def _synthetic_block_result(
    tool: str, code: str, message: str
) -> ToolExecutionResult:
    envelope = {"error": {"code": code, "message": message, "details": {}}}
    return ToolExecutionResult(
        tool=tool,
        status="rejected",
        error_code=code,
        error_message=message,
        structured=envelope,
        summary={"error_code": code},
        model_payload_json=json.dumps(envelope, separators=(",", ":"), ensure_ascii=False),
        state_changed=False,
    )


def _describe_verified_outcome(tool: str, structured: dict[str, Any]) -> str:
    if tool == "place_order":
        order = structured.get("order", {})
        eta_note = " (estimated)" if order.get("eta_is_estimated") else ""
        return (
            f"Order {order.get('id')} is {order.get('status')} at restaurant "
            f"{order.get('restaurant_id')} for ₹{order.get('total_amount')} "
            f"(ETA: {order.get('eta_minutes')} min{eta_note})."
        )
    if tool == "cancel_order":
        order = structured.get("order", {})
        return f"Order {order.get('id')} has been cancelled (status: {order.get('status')})."
    if tool == "preview_order":
        lines = [
            f"Order preview created (confirmation_id: {structured.get('confirmation_id')}) "
            f"for dish subtotal ₹{structured.get('total_amount')} "
            f"(ETA: {structured.get('eta_minutes')} min"
            f"{' estimated' if structured.get('eta_is_estimated') else ''}, "
            f"expires in {structured.get('expires_in_seconds')}s).",
            f"Preview is not consent. Approve explicitly via {structured.get('consent_url')}.",
        ]
        if structured.get("requires_second_confirmation"):
            lines.append(
                "Because the total exceeds ₹2,000, two separate explicit approval steps "
                "(step 1 and step 2) are required before the order can be placed."
            )
        return " ".join(lines)
    if tool == "add_to_cart":
        restaurant = structured.get("restaurant") or {}
        items = structured.get("items") or []
        qty = sum(int(i.get("quantity", 0)) for i in items if isinstance(i, dict))
        msg = (
            f"Cart updated (restaurant: {restaurant.get('id')}, items: {qty}, "
            f"dish subtotal: ₹{structured.get('subtotal')}, version: {structured.get('version')})."
        )
        warnings = structured.get("warnings") or []
        if warnings:
            codes = ", ".join(
                str(w.get("code", "WARNING")) for w in warnings if isinstance(w, dict)
            )
            msg += f" Warnings: {codes}."
        return msg
    return f"{tool} completed."


def _format_rejected_note(record: ToolAuditRecord) -> str:
    code = record.error_code or "REJECTED"
    if code == "CONSENT_REQUIRED":
        return "The order was not placed because explicit approval has not been recorded yet."
    if code == "SECOND_CONSENT_REQUIRED":
        return (
            "The order was not placed because totals above ₹2,000 require a separate "
            "second explicit approval step."
        )
    if code == "CANCELLATION_TARGET_AMBIGUOUS":
        return "Cancellation was not executed; please specify the exact order ID to cancel."
    if code == "CANCELLATION_AUTHORIZATION_REQUIRED":
        return "Cancellation was not executed without explicit authorization in your current message."
    if code == "SWITCH_CONFIRMATION_REQUIRED":
        return (
            "Your existing cart was left unchanged. Confirm in a new message if you want "
            "to switch restaurants."
        )
    if code == "CART_RESTAURANT_MISMATCH":
        return (
            "Your cart already contains items from another restaurant. Reply explicitly if "
            "you want to replace it."
        )
    if code == "DUPLICATE_TOOL_CALL":
        return f"Duplicate {record.tool} attempt was blocked within this turn."
    return f"{record.tool} could not be completed ({code})."


def _summarize_verified_actions(
    verified_successes: list[tuple[str, dict[str, Any]]],
    rejected_mutators: list[ToolAuditRecord],
) -> str:
    parts = [_describe_verified_outcome(tool, data) for tool, data in verified_successes]
    # Avoid duplicating identical rejection messages for repeated checks.
    seen_notes: set[str] = set()
    for record in rejected_mutators:
        note = _format_rejected_note(record)
        if note not in seen_notes:
            seen_notes.add(note)
            parts.append(note)
    return " ".join(parts).strip()


def _detect_unverified_claims(
    text: str, verified_tools: set[str]
) -> list[str]:
    flags = {
        "placed_order": "place_order" in verified_tools,
        "cancelled_order": "cancel_order" in verified_tools,
        "cart_updated": "add_to_cart" in verified_tools,
        "never_payment": False,
        "never_consent": False,
        "never_eta_guarantee": False,
    }
    return [
        key
        for key, pattern in _UNVERIFIED_CLAIM_PATTERNS
        if not flags[key] and pattern.search(text)
    ]


class GenieOrchestrator:
    """Stateless per-turn orchestrator over ``LLMClient`` and ``MCPToolExecutor``."""

    def __init__(
        self,
        llm_client: LLMClient,
        tool_executor: MCPToolExecutor,
        *,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
        max_history_messages: int = MAX_HISTORY_MESSAGES,
        max_history_chars: int = MAX_HISTORY_CHARS,
    ) -> None:
        if isinstance(max_iterations, bool) or max_iterations < 1:
            raise ValueError("max_iterations must be a positive integer.")
        if isinstance(max_tool_calls, bool) or max_tool_calls < 1:
            raise ValueError("max_tool_calls must be a positive integer.")
        self._llm_client = llm_client
        self._tool_executor = tool_executor
        self._max_iterations = max_iterations
        self._max_tool_calls = max_tool_calls
        self._max_history_messages = max_history_messages
        self._max_history_chars = max_history_chars
        specs = tool_executor.tool_specs()
        self._tool_specs = specs
        names = {spec.name for spec in specs}
        if len(specs) != len(EXPECTED_TOOL_NAMES) or names != EXPECTED_TOOL_NAMES:
            raise ValueError(
                "Tool executor must advertise exactly the eight approved Commerce tools."
            )

    async def _emit(
        self,
        events: list[AgentEvent],
        on_event: EventCallback | None,
        event: AgentEvent,
    ) -> None:
        events.append(event)
        if on_event is None:
            return
        try:
            await on_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Callback failures must never trigger retries or undo committed actions.
            logger.warning("Agent event callback failed event=%s", event.event)

    def _validate_batch(
        self,
        calls: Sequence[ToolCall],
        *,
        tool_calls_used: int,
        seen_call_ids: set[str],
    ) -> tuple[bool, str | None, str | None]:
        if tool_calls_used + len(calls) > self._max_tool_calls:
            return (
                False,
                "TOOL_LIMIT_EXCEEDED",
                "This turn exceeded the maximum allowed number of tool calls.",
            )
        batch_ids: set[str] = set()
        for call in calls:
            if call.name not in EXPECTED_TOOL_NAMES:
                return (
                    False,
                    "UNKNOWN_TOOL",
                    "The assistant requested an unsupported tool; no actions were executed.",
                )
            if (
                not isinstance(call.id, str)
                or not call.id
                or len(call.id) > MAX_TOOL_IDENTIFIER_LENGTH
            ):
                return (
                    False,
                    "INVALID_TOOL_CALL",
                    "The assistant returned an invalid tool-call identifier; no actions were executed.",
                )
            if call.id in batch_ids or call.id in seen_call_ids:
                return (
                    False,
                    "DUPLICATE_TOOL_CALL_ID",
                    "The assistant returned duplicate tool-call identifiers; no actions were executed.",
                )
            if not isinstance(call.arguments, dict):
                return (
                    False,
                    "INVALID_TOOL_CALL",
                    "The assistant returned invalid tool arguments; no actions were executed.",
                )
            batch_ids.add(call.id)
        return (True, None, None)

    async def run_turn(
        self,
        ctx: AgentContext,
        *,
        on_event: EventCallback | None = None,
    ) -> AgentTurnResult:
        """Execute one bounded conversational turn using buffered completions."""
        normalized_message = validate_user_message(ctx.user_message)
        messages = build_initial_messages(
            profile=ctx.profile,
            user_message=normalized_message,
            history=ctx.history,
            max_history_messages=self._max_history_messages,
            max_history_chars=self._max_history_chars,
        )

        events: list[AgentEvent] = []
        tool_records: list[ToolAuditRecord] = []
        verified_successes: list[tuple[str, dict[str, Any]]] = []
        rejected_mutators: list[ToolAuditRecord] = []
        verified_mutating_tools: set[str] = set()
        seen_call_ids: set[str] = set()
        seen_mutating_fingerprints: set[str] = set()
        failed_single_attempt_tools: set[str] = set()
        saw_cart_mismatch = False
        saw_read_only_tool = False
        action_request = bool(_COMMERCE_ACTION_REQUEST_RE.search(normalized_message))
        tool_calls_used = 0
        prompt_tokens = 0
        completion_tokens = 0
        total_tokens = 0

        for _iteration in range(self._max_iterations):
            try:
                completion = await self._llm_client.complete(
                    messages, tools=self._tool_specs
                )
            except LLMError as exc:
                await self._emit(
                    events,
                    on_event,
                    TurnErrorEvent(
                        code=exc.category,
                        message=redact_sensitive_text(exc.message),
                        details={
                            k: v
                            for k, v in (
                                ("retry_after", exc.retry_after),
                                ("quota", exc.quota or None),
                            )
                            if v is not None
                        },
                    ),
                )
                if verified_successes or rejected_mutators:
                    summary_text = _summarize_verified_actions(
                        verified_successes, rejected_mutators
                    )
                    final_text = (
                        f"{summary_text} I could not finish replying because the "
                        "assistant service returned an error. No further actions were run."
                    ).strip()
                else:
                    final_text = (
                        "I could not complete your request because the assistant service "
                        "returned an error. No cart or order actions were performed."
                    )
                prov_mode: ResponseMode = (
                    "verified_mutation"
                    if verified_mutating_tools
                    else (
                        "rejected_mutation"
                        if rejected_mutators
                        else ("read_only" if saw_read_only_tool else "general")
                    )
                )
                await self._emit(events, on_event, MessageDeltaEvent(text=final_text))
                await self._emit(
                    events,
                    on_event,
                    TurnCompletedEvent(
                        outcome="provider_error",
                        response_mode=prov_mode,
                        tool_calls=tool_calls_used,
                        final_text=final_text,
                    ),
                )
                return AgentTurnResult(
                    outcome="provider_error",
                    response_mode=prov_mode,
                    final_text=final_text,
                    events=events,
                    tool_records=tool_records,
                    tool_call_count=tool_calls_used,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    error_category=exc.category,
                    retry_after=exc.retry_after,
                    quota=dict(exc.quota),
                )

            if completion.usage is not None:
                prompt_tokens += completion.usage.prompt_tokens or 0
                completion_tokens += completion.usage.completion_tokens or 0
                total_tokens += completion.usage.total_tokens or 0

            if not completion.tool_calls:
                raw_text = redact_sensitive_text((completion.text or "").strip())
                unverified = _detect_unverified_claims(raw_text, verified_mutating_tools)
                if verified_mutating_tools:
                    # Authoritative structured summaries guarantee exact totals,
                    # IDs, ETA estimates, and consent instructions.
                    response_mode: ResponseMode = "verified_mutation"
                    final_text = _summarize_verified_actions(
                        verified_successes, rejected_mutators
                    )
                elif rejected_mutators:
                    response_mode = "rejected_mutation"
                    final_text = _summarize_verified_actions([], rejected_mutators)
                elif unverified:
                    response_mode = "unverified_action"
                    final_text = (
                        f"{_NO_ACTION_NOTICE} I cannot confirm that any order, "
                        "cancellation, cart update, payment, or consent action was "
                        "completed. Please check your current cart or order status."
                    )
                elif action_request:
                    # Deterministic boundary: keep helpful clarification or safe
                    # alternatives while stating authoritatively that no mutation ran.
                    response_mode = "unverified_action"
                    if raw_text:
                        final_text = f"{_NO_ACTION_NOTICE} {raw_text}"
                    else:
                        final_text = (
                            f"{_NO_ACTION_NOTICE} Please clarify your request."
                        )
                elif saw_read_only_tool:
                    response_mode = "read_only"
                    final_text = (
                        raw_text
                        or "I could not generate a response. Please clarify your request."
                    )
                elif raw_text:
                    response_mode = "general"
                    final_text = raw_text
                else:
                    response_mode = "general"
                    final_text = "I could not generate a response. Please clarify your request."

                await self._emit(events, on_event, MessageDeltaEvent(text=final_text))
                await self._emit(
                    events,
                    on_event,
                    TurnCompletedEvent(
                        outcome="final_answer",
                        response_mode=response_mode,
                        tool_calls=tool_calls_used,
                        final_text=final_text,
                    ),
                )
                return AgentTurnResult(
                    outcome="final_answer",
                    response_mode=response_mode,
                    final_text=final_text,
                    events=events,
                    tool_records=tool_records,
                    tool_call_count=tool_calls_used,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                )

            batch_ok, batch_code, batch_message = self._validate_batch(
                completion.tool_calls,
                tool_calls_used=tool_calls_used,
                seen_call_ids=seen_call_ids,
            )
            if not batch_ok:
                tool_calls_used = min(
                    self._max_tool_calls, tool_calls_used + len(completion.tool_calls)
                )
                code = batch_code or "INVALID_TOOL_CALL"
                msg = batch_message or "Invalid tool-call batch rejected."
                outcome: Literal["max_iterations", "provider_error"] = (
                    "max_iterations" if code == "TOOL_LIMIT_EXCEEDED" else "provider_error"
                )
                await self._emit(
                    events, on_event, TurnErrorEvent(code=code, message=msg)
                )
                prior = _summarize_verified_actions(verified_successes, rejected_mutators)
                final_text = f"{prior} {msg}".strip() if prior else msg
                await self._emit(events, on_event, MessageDeltaEvent(text=final_text))
                batch_mode: ResponseMode = (
                    "verified_mutation"
                    if verified_mutating_tools
                    else ("rejected_mutation" if rejected_mutators else "unverified_action")
                )
                await self._emit(
                    events,
                    on_event,
                    TurnCompletedEvent(
                        outcome=outcome,
                        response_mode=batch_mode,
                        tool_calls=tool_calls_used,
                        final_text=final_text,
                    ),
                )
                return AgentTurnResult(
                    outcome=outcome,
                    response_mode=batch_mode,
                    final_text=final_text,
                    events=events,
                    tool_records=tool_records,
                    tool_call_count=tool_calls_used,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    error_category=code,
                )

            # Never surface provisional text emitted alongside tool calls.
            messages.append(
                AssistantMessage(content=None, tool_calls=list(completion.tool_calls))
            )
            seen_call_ids.update(call.id for call in completion.tool_calls)

            for call in completion.tool_calls:
                tool_calls_used += 1
                read_only = self._tool_executor.is_read_only(call.name)
                safe_args = _sanitize_args_for_event(call.arguments)
                await self._emit(
                    events,
                    on_event,
                    ToolCallEvent(tool=call.name, args=safe_args),
                )

                result: ToolExecutionResult
                if not read_only:
                    try:
                        fingerprint = _canonical_mutation_fingerprint(
                            call.name, call.arguments
                        )
                    except (TypeError, ValueError):
                        result = _synthetic_block_result(
                            call.name,
                            "VALIDATION",
                            "Tool arguments contain unsupported or non-finite values.",
                        )
                    else:
                        if fingerprint in seen_mutating_fingerprints:
                            result = _synthetic_block_result(
                                call.name,
                                "DUPLICATE_TOOL_CALL",
                                "Exact duplicate state-changing tool call blocked within this turn.",
                            )
                        elif call.name in failed_single_attempt_tools:
                            result = _synthetic_block_result(
                                call.name,
                                "RETRY_BLOCKED",
                                f"Retrying {call.name} in the same turn is not allowed after a prior failure.",
                            )
                        elif (
                            call.name == "add_to_cart"
                            and saw_cart_mismatch
                            and call.arguments.get("confirm_switch") is True
                        ):
                            result = _synthetic_block_result(
                                call.name,
                                "SWITCH_CONFIRMATION_REQUIRED",
                                "Ask the user to confirm switching restaurants in a new message before setting confirm_switch=true.",
                            )
                        elif call.name == "cancel_order":
                            allowed, deny_code, deny_msg = _check_cancellation_authorization(
                                normalized_message, call.arguments
                            )
                            if not allowed:
                                result = _synthetic_block_result(
                                    call.name,
                                    deny_code or "CANCELLATION_AUTHORIZATION_REQUIRED",
                                    deny_msg or "Cancellation not authorized.",
                                )
                            else:
                                seen_mutating_fingerprints.add(fingerprint)
                                result = await self._tool_executor.execute(
                                    ctx.user_id, call.name, call.arguments
                                )
                        else:
                            seen_mutating_fingerprints.add(fingerprint)
                            result = await self._tool_executor.execute(
                                ctx.user_id, call.name, call.arguments
                            )
                else:
                    result = await self._tool_executor.execute(
                        ctx.user_id, call.name, call.arguments
                    )

                record = ToolAuditRecord(
                    tool=call.name,
                    arguments=safe_args,
                    status=result.status,
                    error_code=result.error_code,
                    summary=result.summary,
                )
                tool_records.append(record)
                await self._emit(
                    events,
                    on_event,
                    ToolResultEvent(
                        tool=call.name,
                        ok=result.ok,
                        status=result.status,
                        summary=result.summary,
                        error_code=result.error_code,
                    ),
                )

                if result.status == "unknown":
                    if not read_only and call.name in _SINGLE_ATTEMPT_MUTATIONS:
                        failed_single_attempt_tools.add(call.name)
                    await self._emit(
                        events,
                        on_event,
                        TurnErrorEvent(
                            code=result.error_code or "MUTATION_OUTCOME_UNKNOWN",
                            message=(
                                f"The outcome of {call.name} could not be confirmed. "
                                "No further mutations were attempted."
                            ),
                        ),
                    )
                    prior = _summarize_verified_actions(
                        verified_successes, rejected_mutators
                    )
                    uncertainty = (
                        f"The outcome of {call.name} could not be confirmed. "
                        "Please check your current cart or order status before attempting "
                        "another change; I stopped further actions and cannot confirm "
                        "whether it succeeded or rolled back."
                    )
                    final_text = f"{prior} {uncertainty}".strip() if prior else uncertainty
                    await self._emit(events, on_event, MessageDeltaEvent(text=final_text))
                    await self._emit(
                        events,
                        on_event,
                        TurnCompletedEvent(
                            outcome="uncertain_mutation",
                            response_mode="unknown_mutation",
                            tool_calls=tool_calls_used,
                            final_text=final_text,
                        ),
                    )
                    return AgentTurnResult(
                        outcome="uncertain_mutation",
                        response_mode="unknown_mutation",
                        final_text=final_text,
                        events=events,
                        tool_records=tool_records,
                        tool_call_count=tool_calls_used,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=total_tokens,
                        error_category=result.error_code or "MUTATION_OUTCOME_UNKNOWN",
                    )

                if result.ok and read_only:
                    saw_read_only_tool = True
                elif result.ok and not read_only:
                    verified_mutating_tools.add(call.name)
                    verified_successes.append((call.name, result.structured))
                    if call.name == "add_to_cart":
                        await self._emit(
                            events,
                            on_event,
                            CartUpdatedEvent(cart=result.structured),
                        )
                    elif call.name == "preview_order":
                        await self._emit(
                            events,
                            on_event,
                            ConfirmationCreatedEvent(confirmation=result.structured),
                        )
                    elif call.name in ("place_order", "cancel_order"):
                        order_obj = result.structured.get("order", result.structured)
                        await self._emit(
                            events,
                            on_event,
                            OrderUpdatedEvent(order=order_obj),
                        )
                elif not result.ok and not read_only:
                    rejected_mutators.append(record)
                    if result.error_code == "CART_RESTAURANT_MISMATCH":
                        saw_cart_mismatch = True
                    if (
                        call.name in _SINGLE_ATTEMPT_MUTATIONS
                        and result.error_code != "DUPLICATE_TOOL_CALL"
                    ):
                        failed_single_attempt_tools.add(call.name)

                messages.append(
                    ToolResultMessage(
                        tool_call_id=call.id,
                        name=call.name,
                        content=result.model_payload_json,
                    )
                )

        prior = _summarize_verified_actions(verified_successes, rejected_mutators)
        cap_msg = (
            "I reached the maximum number of steps for this turn without a final reply. "
            "No additional actions were executed."
        )
        final_text = f"{prior} {cap_msg}".strip() if prior else cap_msg
        cap_mode: ResponseMode = (
            "verified_mutation"
            if verified_mutating_tools
            else (
                "rejected_mutation"
                if rejected_mutators
                else ("read_only" if saw_read_only_tool else "general")
            )
        )
        await self._emit(events, on_event, MessageDeltaEvent(text=final_text))
        await self._emit(
            events,
            on_event,
            TurnCompletedEvent(
                outcome="max_iterations",
                response_mode=cap_mode,
                tool_calls=tool_calls_used,
                final_text=final_text,
            ),
        )
        return AgentTurnResult(
            outcome="max_iterations",
            response_mode=cap_mode,
            final_text=final_text,
            events=events,
            tool_records=tool_records,
            tool_call_count=tool_calls_used,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            error_category="MAX_ITERATIONS",
        )


__all__ = [
    "AgentContext",
    "AgentEvent",
    "AgentTurnResult",
    "CartUpdatedEvent",
    "ConfirmationCreatedEvent",
    "DEFAULT_MAX_ITERATIONS",
    "DEFAULT_MAX_TOOL_CALLS",
    "EventCallback",
    "GenieOrchestrator",
    "MessageDeltaEvent",
    "OrderUpdatedEvent",
    "ResponseMode",
    "ToolAuditRecord",
    "ToolCallEvent",
    "ToolResultEvent",
    "TurnCompletedEvent",
    "TurnErrorEvent",
]
