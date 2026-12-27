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
from app.schemas.restaurant import SUPPORTED_CITIES, SUPPORTED_CUISINES
from app.services.order_constraints import (
    ActiveOrderConstraints,
    apply_order_constraints_to_tool_args,
)

logger = logging.getLogger("twiggy_genie.agent")

DEFAULT_MAX_ITERATIONS = 8
DEFAULT_MAX_TOOL_CALLS = 8
MAX_TOOL_IDENTIFIER_LENGTH = 128
MIN_DISCOVERY_SYNTHESIS_DISHES = 3

_DISCOVERY_DISQUALIFY_RE = re.compile(
    r"\b(?:"
    r"cart|basket|bag|checkout|preview|consent|approve|status|track|receipt|history|"
    r"compare|comparison|versus|vs|across|multiple|several|both|either|between|"
    r"other\s+(?:kitchens?|restaurants?|places?)|more\s+(?:kitchens?|restaurants?|places?)|"
    r"different\s+(?:kitchens?|restaurants?|places?|cuisines?)|alternatives?|"
    r"all\s+(?:restaurants?|kitchens?|places?)|list\s+(?:all|every)|top\s+\d+|"
    r"cheapest\s+(?:place|restaurant|kitchen)|"
    r"combo|combos|bundle|together|combined|total\s+(?:of|under|below|less|within)|"
    r"for\s+(?:two|three|four|\d+|us|family|group|friends)|meal\s+for\s+\d+|course|"
    r"starter\s+and|main\s+and|drink\s+and|dessert\s+and|plus|"
    r"with\s+(?:a\s+)?(?:drink|dessert|side|bread|naan|rice|roti)|"
    r"do\s+you\s+have|unavailable|specific|exact|hours|opening\s+hours|"
    r"something\s+nice|surprise\s+me|anything\s+good|whatever|same\s+as\s+last"
    r")\b",
    re.IGNORECASE,
)
_UNSUPPORTED_CONSTRAINT_RE = re.compile(
    r"\b(?:"
    r"vegan|halal|kosher|keto|low[\s-]?carb|high[\s-]?protein|low[\s-]?calorie|"
    r"sugar[\s-]?free|diabetic|organic|paleo|whole30|"
    r"no\s+(?:onion|garlic|salt|sugar|oil)|without\s+(?:onion|garlic|salt|sugar|oil)"
    r")\b",
    re.IGNORECASE,
)
_CATALOG_ID_RE = re.compile(r"\b(?:R\d{3}|D\d{4})\b", re.IGNORECASE)
_GET_ME_INFO_RE = re.compile(
    r"\bget\s+me\s+(?:\w+\s+){0,3}"
    r"(?:menu|details|info|information|recommendations?|suggestions?|options?|list|ideas?|status|prices?|hours|rating|eta)\b",
    re.IGNORECASE,
)
_GET_ME_MEAL_RE = re.compile(r"\bget\s+me\s+(?:a|an|some|the|\d+)\b", re.IGNORECASE)
_EXPLICIT_BUDGET_RE = re.compile(
    r"(?:\b(?:under|below|less\s+than|within|max(?:imum)?|at\s+most|up\s+to)\s*"
    r"(?:₹|rs\.?|inr)?\s*(\d{1,6})(?!\s*(?:min(?:ute)?s?|hrs?|hours?|km)\b)\b|"
    r"(?:₹|rs\.?|inr)\s*(\d{1,6})\s+or\s+less\b)",
    re.IGNORECASE,
)
_RUPEE_NUMBER_RE = re.compile(r"(?:₹|rs\.?|inr)\s*(\d{1,6})\b", re.IGNORECASE)
_VEG_TERM_RE = re.compile(r"\b(?:veg|vegetarian|meatless|pure\s+veg)\b", re.IGNORECASE)
_JAIN_TERM_RE = re.compile(r"\bjain\b", re.IGNORECASE)
_SPICY_TERM_RE = re.compile(r"\b(?:spicy|extra\s+spicy|very\s+spicy|hot)\b", re.IGNORECASE)
_MILD_TERM_RE = re.compile(r"\b(?:mild|not\s+spicy|non[\s-]?spicy|less\s+spicy)\b", re.IGNORECASE)
_STRICT_UNDER_BUDGET_RE = re.compile(
    r"\b(?:under|below|less\s+than)\s*(?:₹|rs\.?|inr)?\s*(\d{1,6})(?!\s*(?:min(?:ute)?s?|hrs?|hours?|km)\b)\b",
    re.IGNORECASE,
)
_EXPLICIT_ETA_RE = re.compile(
    r"\b(?:in|within|under|arrives?\s+in|delivered\s+in|at\s+most|up\s+to)\s*(\d{1,3})\s*(?:min(?:ute)?s?)\b",
    re.IGNORECASE,
)
_MIN_RATING_RE = re.compile(
    r"\b(?:rating\s*(?:of\s*|>=?\s*|at\s+least\s*)?|rated\s*(?:at\s+least\s*)?)([0-5](?:\.\d+)?)\b",
    re.IGNORECASE,
)
_ALLERGEN_FREE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dairy", re.compile(r"\b(?:dairy[\s-]?free|no\s+dairy|without\s+dairy|lactose[\s-]?free)\b", re.IGNORECASE)),
    ("egg", re.compile(r"\b(?:egg[\s-]?free|no\s+eggs?|without\s+eggs?|eggless)\b", re.IGNORECASE)),
    ("gluten", re.compile(r"\b(?:gluten[\s-]?free|no\s+gluten|without\s+gluten)\b", re.IGNORECASE)),
    ("peanut", re.compile(r"\b(?:peanut[\s-]?free|no\s+peanuts?|without\s+peanuts?)\b", re.IGNORECASE)),
    ("shellfish", re.compile(r"\b(?:shellfish[\s-]?free|no\s+shellfish|without\s+shellfish)\b", re.IGNORECASE)),
    ("soy", re.compile(r"\b(?:soy[\s-]?free|soya[\s-]?free|no\s+soy[a]?|without\s+soy[a]?)\b", re.IGNORECASE)),
    ("tree_nut", re.compile(r"\b(?:tree[\s-]?nut[\s-]?free|nut[\s-]?free|no\s+tree[\s-]?nuts?|without\s+tree[\s-]?nuts?|no\s+nuts?|without\s+nuts?)\b", re.IGNORECASE)),
)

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
    r"\b(?:order|buy|purchase|checkout|place|add|remove|clear|cancel|abort|pay|book|confirm|switch|replace|swap|reduce|increase|update|set|edit|change|reorder|make\s+it)\b",
    re.IGNORECASE,
)
_PREVIEW_EXTRA_ACTION_RE = re.compile(
    r"\b(?:"
    r"cancel|abort|track|status|receipt|history|refund|"
    r"compare|comparison|versus|vs|also|then|after\s+that|as\s+well|next|plus|"
    r"hours|opening|rating|distance|address|profile|switch|replace|"
    r"remove|delete|clear|empty|dessert|drink|beverage|starter|side|bread|naan|roti|"
    r"explain|why|describe|ingredients?|calories|nutrition|"
    r"more\s+options|other\s+(?:options|dishes|restaurants|places|kitchens)|alternatives?|"
    r"another\s+(?:dish|item|restaurant|order)|second\s+order|two\s+orders|multiple"
    r")\b",
    re.IGNORECASE,
)
_PREVIEW_MULTI_ITEM_RE = re.compile(
    r"\band\s+(?:(?:a|an|one|two|three|four|five|\d+)\s+(?!separate\b|explicit\b|consent\b|approval\b)|add\b|order\b|get\b)",
    re.IGNORECASE,
)
_DISH_ID_TOKEN_RE = re.compile(r"\bD\d{4}\b", re.IGNORECASE)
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
    active_constraints: ActiveOrderConstraints | None = None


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
            f"Order preview ready (confirmation_id: {structured.get('confirmation_id')}) "
            f"for dish subtotal ₹{structured.get('total_amount')} "
            f"(ETA: {structured.get('eta_minutes')} min"
            f"{' estimated' if structured.get('eta_is_estimated') else ''}, "
            f"expires in {structured.get('expires_in_seconds')}s).",
        ]
        items = structured.get("items") or []
        if isinstance(items, list) and items:
            item_parts = [
                f"{item.get('quantity')}x {item.get('dish_id')} (₹{item.get('unit_price')} each)"
                for item in items
                if isinstance(item, dict)
            ]
            if item_parts:
                lines.append(f"Items: {', '.join(item_parts)}.")
        warnings = structured.get("warnings") or []
        if isinstance(warnings, list) and warnings:
            warn_parts = [
                str(w.get("message") or w.get("code") or "WARNING")
                for w in warnings
                if isinstance(w, dict)
            ]
            if warn_parts:
                lines.append(f"Warnings: {'; '.join(warn_parts)}.")
        lines.append("Preview is not consent.")
        if structured.get("requires_second_confirmation"):
            lines.append(
                "Because the total exceeds ₹2,000, two separate explicit approval steps "
                "(step 1 and step 2) are required before the order can be placed. "
                "Reply \"Yes\" here to record Step 1 (then \"Yes\" again in a new message "
                f"for Step 2), or approve explicitly via {structured.get('consent_url')}."
            )
        else:
            lines.append(
                "Would you like me to place this order? Reply \"Yes\" here or approve "
                f"explicitly via {structured.get('consent_url')}."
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
    if code in ("BUDGET_EXCEEDED", "ETA_EXCEEDED", "CONSTRAINT_VIOLATION", "ALLERGEN_VIOLATION", "DIET_VIOLATION"):
        detail = record.summary.get("error_message")
        if isinstance(detail, str) and detail.strip():
            return redact_sensitive_text(detail.strip())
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


def _format_provider_error_text(
    *,
    error_category: str,
    verified_successes: list[tuple[str, dict[str, Any]]],
    rejected_mutators: list[ToolAuditRecord],
) -> str:
    """Return concise consumer-facing text without exposing HTTP/provider internals."""
    is_rate_limited = error_category == "RATE_LIMITED"
    if verified_successes or rejected_mutators:
        summary_text = _summarize_verified_actions(
            verified_successes, rejected_mutators
        )
        lead = (
            "I'm temporarily busy and couldn't finish replying."
            if is_rate_limited
            else "I couldn't finish replying right now."
        )
        status_note = (
            "Your completed changes above remain saved, and no further actions were taken."
            if verified_successes
            else "No cart or order changes were completed, and no further actions were taken."
        )
        retry_note = (
            "Please wait a moment and try again if you need anything else."
            if is_rate_limited
            else "Please try again in a moment if you need anything else."
        )
        return f"{summary_text} {lead} {status_note} {retry_note}".strip()
    if is_rate_limited:
        return (
            "I'm temporarily busy and couldn't complete your request right now. "
            "No cart or order actions were performed. Please wait a moment and try again."
        )
    return (
        "I couldn't complete your request right now. "
        "No cart or order actions were performed. Please try again in a moment."
    )


def _is_valid_preview_payload(structured: dict[str, Any]) -> bool:
    cid = structured.get("confirmation_id")
    consent_url = structured.get("consent_url")
    if not isinstance(cid, str) or not cid.strip():
        return False
    if not isinstance(consent_url, str) or not consent_url.strip():
        return False
    for key in ("total_amount", "eta_minutes", "expires_in_seconds"):
        val = structured.get(key)
        if isinstance(val, bool) or not isinstance(val, int):
            return False
    return True


def _is_terminal_preview_eligible(
    *,
    user_message: str,
    tool_records: list[ToolAuditRecord],
    verified_successes: list[tuple[str, dict[str, Any]]],
    verified_mutating_tools: set[str],
    rejected_mutators: list[ToolAuditRecord],
) -> bool:
    """Return True only when a completed preview_order safely concludes the turn.

    Because verified mutation turns discard model-generated prose in favor of
    authoritative structured summaries, terminating here skips a redundant
    provider request without altering commerce semantics or consent boundaries.
    """
    if "preview_order" not in verified_mutating_tools:
        return False
    if "place_order" in verified_mutating_tools or "cancel_order" in verified_mutating_tools:
        return False
    if rejected_mutators or not tool_records or not verified_successes:
        return False
    if verified_successes[-1][0] != "preview_order":
        return False
    if not _is_valid_preview_payload(verified_successes[-1][1]):
        return False
    if tool_records[-1].tool != "preview_order" or tool_records[-1].status != "ok":
        return False
    if any(r.status != "ok" or r.tool in ("place_order", "cancel_order", "track_order") for r in tool_records):
        return False
    if "?" in user_message or _UUID_RE.search(user_message):
        return False
    if _PREVIEW_EXTRA_ACTION_RE.search(user_message) or _PREVIEW_MULTI_ITEM_RE.search(user_message):
        return False
    if len({m.upper() for m in _DISH_ID_TOKEN_RE.findall(user_message)}) > 1:
        return False
    return True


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


class _DiscoveryConstraints(BaseModel):
    """Conservative structured constraints extracted for bounded discovery only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_city: str
    cuisine: str | None = None
    max_price: int | None = None
    price_below: int | None = None
    max_eta_minutes: int | None = None
    min_rating: float | None = None
    veg_required: bool = False
    jain_required: bool = False
    required_diet: str
    excluded_allergens: frozenset[str] = frozenset()
    spice_min: int | None = None
    spice_max: int | None = None


def _extract_discovery_constraints(
    user_message: str, profile: ProfileDigest, *, action_request: bool
) -> _DiscoveryConstraints | None:
    """Return conservative constraints if the turn is clearly simple read-only discovery."""
    if action_request:
        return None
    if _GET_ME_MEAL_RE.search(user_message) and not _GET_ME_INFO_RE.search(user_message):
        # Ordering-phrased "get me a ..." requests may require cart/preview tools,
        # while informational "get me the menu/details/recommendations/status/price"
        # stay read-only and never trigger unsolicited mutations.
        return None
    if (
        _DISCOVERY_DISQUALIFY_RE.search(user_message)
        or _UNSUPPORTED_CONSTRAINT_RE.search(user_message)
        or _CATALOG_ID_RE.search(user_message)
    ):
        return None
    # Explicit cities (multiple cities imply comparison -> keep full loop).
    matched_cities = [
        city
        for city in SUPPORTED_CITIES
        if re.search(rf"\b{re.escape(city)}\b", user_message, re.IGNORECASE)
    ]
    if len(matched_cities) > 1:
        return None
    target_city = matched_cities[0] if matched_cities else profile.city

    # Explicit cuisines (multiple cuisines imply comparison -> keep full loop).
    matched_cuisines = [
        cuisine
        for cuisine in SUPPORTED_CUISINES
        if re.search(rf"\b{re.escape(cuisine)}\b", user_message, re.IGNORECASE)
    ]
    if len(matched_cuisines) > 1:
        return None
    cuisine = matched_cuisines[0] if matched_cuisines else None

    # Explicit single-item budget (multiple or conflicting numbers -> keep full loop).
    budget_matches = [
        int(m.group(1) or m.group(2)) for m in _EXPLICIT_BUDGET_RE.finditer(user_message)
    ]
    strict_matches = [int(m.group(1)) for m in _STRICT_UNDER_BUDGET_RE.finditer(user_message)]
    rupee_matches = [int(m.group(1)) for m in _RUPEE_NUMBER_RE.finditer(user_message)]
    if len(set(budget_matches)) > 1 or len(set(rupee_matches)) > 1:
        return None
    if rupee_matches and not budget_matches:
        return None
    max_price: int | None = None
    price_below: int | None = None
    if strict_matches:
        price_below = strict_matches[0]
        if price_below <= 0:
            return None
    elif budget_matches:
        max_price = budget_matches[0]
        if max_price <= 0:
            return None

    eta_matches = [int(m.group(1)) for m in _EXPLICIT_ETA_RE.finditer(user_message)]
    if len(set(eta_matches)) > 1:
        return None
    max_eta_minutes: int | None = eta_matches[0] if eta_matches else None
    if max_eta_minutes is not None and max_eta_minutes <= 0:
        return None

    rating_matches = [float(m.group(1)) for m in _MIN_RATING_RE.finditer(user_message)]
    if len(set(rating_matches)) > 1:
        return None
    min_rating: float | None = rating_matches[0] if rating_matches else None

    # Spice preferences (contradictory terms -> keep full loop).
    wants_spicy = bool(_SPICY_TERM_RE.search(user_message))
    wants_mild = bool(_MILD_TERM_RE.search(user_message))
    if wants_spicy and wants_mild:
        return None
    spice_min = 4 if wants_spicy else None
    spice_max = 2 if wants_mild else None

    extra_allergens = {
        code for code, pattern in _ALLERGEN_FREE_PATTERNS if pattern.search(user_message)
    }
    return _DiscoveryConstraints(
        target_city=target_city,
        cuisine=cuisine,
        max_price=max_price,
        price_below=price_below,
        max_eta_minutes=max_eta_minutes,
        min_rating=min_rating,
        veg_required=bool(_VEG_TERM_RE.search(user_message)),
        jain_required=bool(_JAIN_TERM_RE.search(user_message)),
        required_diet=profile.diet,
        excluded_allergens=frozenset(set(profile.allergens) | extra_allergens),
        spice_min=spice_min,
        spice_max=spice_max,
    )


def _menu_satisfies_discovery(
    constraints: _DiscoveryConstraints,
    result: ToolExecutionResult,
    verified_restaurants: dict[str, dict[str, Any]],
    *, minimum: int = MIN_DISCOVERY_SYNTHESIS_DISHES,
) -> bool:
    """Verify from authoritative tool results + visible shortlist that options suffice."""
    if not verified_restaurants or not result.ok or result.tool != "get_menu":
        return False
    restaurant = result.structured.get("restaurant")
    if not isinstance(restaurant, dict):
        return False
    if restaurant.get("is_open") is not True:
        return False
    city = restaurant.get("city")
    if not isinstance(city, str) or city.lower() != constraints.target_city.lower():
        return False
    rid = restaurant.get("id")
    if not isinstance(rid, str):
        return False
    search_row = verified_restaurants.get(rid)
    if constraints.cuisine is not None:
        if not isinstance(search_row, dict):
            return False
        rest_cuisine = search_row.get("cuisine")
        if (
            not isinstance(rest_cuisine, str)
            or rest_cuisine.lower() != constraints.cuisine.lower()
        ):
            return False
    if constraints.min_rating is not None:
        rest_rating = search_row.get("rating") if isinstance(search_row, dict) else None
        if not isinstance(rest_rating, (int, float)) or isinstance(rest_rating, bool) or float(rest_rating) < constraints.min_rating:
            return False
    travel_eta: int | None = None
    if constraints.max_eta_minutes is not None:
        raw_eta = search_row.get("eta_minutes") if isinstance(search_row, dict) else None
        if not isinstance(raw_eta, int) or isinstance(raw_eta, bool) or raw_eta < 0:
            return False
        travel_eta = raw_eta
    # Check ONLY the dishes visible in model_payload_json so the synthesis model
    # cannot be forced to answer when matching dishes were truncated away.
    try:
        model_obj = json.loads(result.model_payload_json)
    except (TypeError, ValueError):
        return False
    visible_dishes = model_obj.get("dishes") if isinstance(model_obj, dict) else None
    if not isinstance(visible_dishes, list) or not visible_dishes:
        return False

    matched = 0
    for dish in visible_dishes:
        if not isinstance(dish, dict):
            continue
        veg_type = dish.get("veg_type")
        jain_friendly = dish.get("jain_friendly")
        allergens_raw = dish.get("allergens")
        price = dish.get("price")
        spice_level = dish.get("spice_level")
        if not isinstance(allergens_raw, list) or not isinstance(price, int) or isinstance(price, bool):
            continue
        dish_allergens = {str(a).lower() for a in allergens_raw}
        if constraints.required_diet == "veg" and veg_type != "veg":
            continue
        if constraints.required_diet == "jain" and (
            veg_type != "veg" or jain_friendly is not True
        ):
            continue
        if constraints.required_diet == "egg" and veg_type not in ("veg", "egg"):
            continue
        if constraints.veg_required and veg_type != "veg":
            continue
        if constraints.jain_required and jain_friendly is not True:
            continue
        if dish_allergens & constraints.excluded_allergens:
            continue
        if "egg" in constraints.excluded_allergens and veg_type == "egg":
            continue
        if constraints.max_price is not None and price > constraints.max_price:
            continue
        if constraints.price_below is not None and price >= constraints.price_below:
            continue
        if constraints.max_eta_minutes is not None:
            prep = dish.get("prep_minutes")
            if (
                travel_eta is None
                or not isinstance(prep, int)
                or isinstance(prep, bool)
                or prep < 0
                or travel_eta + prep > constraints.max_eta_minutes
            ):
                continue
        if constraints.spice_min is not None and (
            not isinstance(spice_level, int) or isinstance(spice_level, bool) or spice_level < constraints.spice_min
        ):
            continue
        if constraints.spice_max is not None and (
            not isinstance(spice_level, int) or isinstance(spice_level, bool) or spice_level > constraints.spice_max
        ):
            continue
        matched += 1
        if matched >= minimum:
            return True
    return False


def _single_menu_answer(
    ctx: AgentContext,
    constraints: _DiscoveryConstraints | None,
    menu: ToolExecutionResult,
    restaurants: dict[str, dict[str, Any]],
) -> str | None:
    """Give one factual menu option for a simple, timed, price-limited search."""
    active = ctx.active_constraints
    if (
        constraints is None or active is None or constraints.max_eta_minutes is None
        or (constraints.price_below is None and constraints.max_price is None)
        or constraints.target_city.casefold() != ctx.profile.city.casefold()
        or active.max_total is not None or active.max_total_below is not None
        or not re.search(r"\b(?:something|one dish|a dish|one option)\b", ctx.user_message, re.I)
        or re.search(r"\b(?:best|fastest|cheapest|cheaper|instead|why|also|list|how many|options|ingredients|calories)\b", ctx.user_message, re.I)
    ):
        return None
    restaurant = menu.structured.get("restaurant")
    dishes = menu.structured.get("dishes")
    if not isinstance(restaurant, dict) or not isinstance(dishes, list) or len(dishes) != 1:
        return None
    rid = restaurant.get("id")
    row = restaurants.get(rid) if isinstance(rid, str) else None
    if not row or row.get("is_open") is not True or row.get("city") != restaurant.get("city"):
        return None
    if not _menu_satisfies_discovery(constraints, menu, restaurants, minimum=1):
        return None
    dish = dishes[0]
    if not isinstance(dish, dict) or json.loads(menu.model_payload_json)["dishes"] != dishes:
        return None
    travel, prep = row["eta_minutes"], dish["prep_minutes"]
    price, spice = dish["price"], dish.get("spice_level")
    if type(spice) is not int or not 0 <= spice <= 5 or prep <= 0 or price <= 0:
        return None
    allergens = set(dish["allergens"])
    if (
        (active.price_below is not None and price >= active.price_below)
        or (active.max_price is not None and price > active.max_price)
        or (active.max_eta_minutes is not None and travel + prep > active.max_eta_minutes)
        or (active.spice_min is not None and spice < active.spice_min)
        or (active.spice_max is not None and spice > active.spice_max)
        or (active.veg_only and dish["veg_type"] != "veg")
        or (active.jain_friendly and not dish.get("jain_friendly"))
        or allergens.intersection(active.exclude_allergens)
        or ("egg" in active.exclude_allergens and dish["veg_type"] == "egg")
    ):
        return None
    names = (dish.get("name"), restaurant.get("name"))
    if any(not isinstance(n, str) or not re.fullmatch(r"[\w &()'.,-]{1,80}", n) for n in names):
        return None
    diet = {"veg": "Vegetarian", "nonveg": "Non-vegetarian", "egg": "Egg"}.get(dish.get("veg_type"))
    if not diet:
        return None
    listed = ", ".join(sorted(allergens)) or "none"
    text = (
        f"One menu option from {names[1]} is {names[0]} (₹{price}). "
        f"{diet}, spice {spice}/5. Estimated delivery in {travel + prep} minutes "
        f"({travel} travel + {prep} preparation). "
        f"Listed allergens: {listed}. The menu cannot rule out cross-contact."
    )
    return None if _detect_unverified_claims(text, set()) else redact_sensitive_text(text)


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
        verified_restaurants_by_id: dict[str, dict[str, Any]] = {}
        action_request = bool(_COMMERCE_ACTION_REQUEST_RE.search(normalized_message))
        discovery_constraints = _extract_discovery_constraints(
            normalized_message, ctx.profile, action_request=action_request
        )
        synthesis_ready = False
        tool_calls_used = 0
        prompt_tokens = 0
        completion_tokens = 0
        total_tokens = 0

        for _iteration in range(self._max_iterations):
            in_final_synthesis = synthesis_ready
            try:
                if in_final_synthesis:
                    completion = await self._llm_client.complete(
                        messages, tools=self._tool_specs, tool_choice="none"
                    )
                else:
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
                final_text = _format_provider_error_text(
                    error_category=exc.category,
                    verified_successes=verified_successes,
                    rejected_mutators=rejected_mutators,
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

            if in_final_synthesis:
                # Defense-in-depth: never execute tool calls emitted during a
                # tool-disabled final synthesis completion.
                msg = (
                    "The assistant returned an unexpected tool request while preparing "
                    "the final recommendation. No additional actions were executed."
                )
                await self._emit(
                    events,
                    on_event,
                    TurnErrorEvent(code="UNEXPECTED_TOOL_CALL", message=msg),
                )
                await self._emit(events, on_event, MessageDeltaEvent(text=msg))
                await self._emit(
                    events,
                    on_event,
                    TurnCompletedEvent(
                        outcome="provider_error",
                        response_mode="read_only",
                        tool_calls=tool_calls_used,
                        final_text=msg,
                    ),
                )
                return AgentTurnResult(
                    outcome="provider_error",
                    response_mode="read_only",
                    final_text=msg,
                    events=events,
                    tool_records=tool_records,
                    tool_call_count=tool_calls_used,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    error_category="UNEXPECTED_TOOL_CALL",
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
                effective_args = apply_order_constraints_to_tool_args(
                    call.name, call.arguments, ctx.active_constraints
                )
                safe_args = _sanitize_args_for_event(effective_args)
                await self._emit(
                    events,
                    on_event,
                    ToolCallEvent(tool=call.name, args=safe_args),
                )

                result: ToolExecutionResult
                if not read_only:
                    try:
                        fingerprint = _canonical_mutation_fingerprint(
                            call.name, effective_args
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
                            and effective_args.get("confirm_switch") is True
                        ):
                            result = _synthetic_block_result(
                                call.name,
                                "SWITCH_CONFIRMATION_REQUIRED",
                                "Ask the user to confirm switching restaurants in a new message before setting confirm_switch=true.",
                            )
                        elif call.name == "cancel_order":
                            allowed, deny_code, deny_msg = _check_cancellation_authorization(
                                normalized_message, effective_args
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
                                    ctx.user_id, call.name, effective_args
                                )
                        else:
                            seen_mutating_fingerprints.add(fingerprint)
                            result = await self._tool_executor.execute(
                                ctx.user_id, call.name, effective_args
                            )
                else:
                    result = await self._tool_executor.execute(
                        ctx.user_id, call.name, effective_args
                    )

                audit_summary = dict(result.summary)
                if (
                    not result.ok
                    and result.error_code
                    in (
                        "BUDGET_EXCEEDED",
                        "ETA_EXCEEDED",
                        "CONSTRAINT_VIOLATION",
                        "ALLERGEN_VIOLATION",
                        "DIET_VIOLATION",
                    )
                    and result.error_message
                ):
                    audit_summary["error_message"] = result.error_message
                record = ToolAuditRecord(
                    tool=call.name,
                    arguments=safe_args,
                    status=result.status,
                    error_code=result.error_code,
                    summary=audit_summary,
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
                    if call.name == "search_restaurants":
                        rows = result.structured.get("restaurants")
                        if isinstance(rows, list):
                            for row in rows:
                                if isinstance(row, dict) and isinstance(row.get("id"), str):
                                    verified_restaurants_by_id[row["id"]] = row
                    elif (
                        call.name == "get_menu"
                        and discovery_constraints is not None
                        and not verified_mutating_tools
                        and not rejected_mutators
                        and _menu_satisfies_discovery(
                            discovery_constraints, result, verified_restaurants_by_id
                        )
                    ):
                        synthesis_ready = True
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

            # Skip the redundant final LLM call when a clean preview_order
            # completes the requested ordering workflow (model prose would be
            # discarded in favor of _summarize_verified_actions anyway).
            direct_answer = None
            if (
                [(r.tool, r.status) for r in tool_records]
                == [("search_restaurants", "ok"), ("get_menu", "ok")]
                and not verified_mutating_tools and not rejected_mutators
            ):
                direct_answer = _single_menu_answer(
                    ctx, discovery_constraints, result, verified_restaurants_by_id
                )
            if direct_answer or _is_terminal_preview_eligible(
                user_message=normalized_message,
                tool_records=tool_records,
                verified_successes=verified_successes,
                verified_mutating_tools=verified_mutating_tools,
                rejected_mutators=rejected_mutators,
            ):
                mode: ResponseMode = "read_only" if direct_answer else "verified_mutation"
                final_text = direct_answer or _summarize_verified_actions(verified_successes, [])
                await self._emit(events, on_event, MessageDeltaEvent(text=final_text))
                await self._emit(
                    events,
                    on_event,
                    TurnCompletedEvent(
                        outcome="final_answer",
                        response_mode=mode,
                        tool_calls=tool_calls_used,
                        final_text=final_text,
                    ),
                )
                return AgentTurnResult(
                    outcome="final_answer",
                    response_mode=mode,
                    final_text=final_text,
                    events=events,
                    tool_records=tool_records,
                    tool_call_count=tool_calls_used,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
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
    "MIN_DISCOVERY_SYNTHESIS_DISHES",
    "MessageDeltaEvent",
    "OrderUpdatedEvent",
    "ResponseMode",
    "ToolAuditRecord",
    "ToolCallEvent",
    "ToolResultEvent",
    "TurnCompletedEvent",
    "TurnErrorEvent",
]
