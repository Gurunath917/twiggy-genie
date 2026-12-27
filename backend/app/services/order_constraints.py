"""Deterministic active current-order constraint tracking for first-party Genie chat.

Persists user-scoped active order constraints in ``chat_messages`` using
``role='tool'`` and ``tool_name='__order_constraints'`` (excluded from LLM
history replay) so explicit current-order hard limits (basket total, strict
per-dish price, delivery deadline, extra conversation allergens, diet/spice
tightening) survive across turns even if the LLM omits an optional tool arg.

Scope and separation:
- Saved profile ``budget_max`` remains a soft warning only (never stored here).
- Saved profile diet/allergens always remain enforced by backend services.
- Active constraints apply only to the current order in this user's chat and
  are cleared when an order is placed or when the user explicitly resets them.
- External ``/mcp`` clients do not use chat transcript state; they must supply
  optional filter/cap parameters on each tool call.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chat import ChatMessage as ChatMessageRow

ORDER_CONSTRAINTS_TOOL = "__order_constraints"

_RESET_RE = re.compile(
    r"\b(?:new\s+order|start\s+over|reset\s+(?:my\s+)?constraints?|clear\s+(?:my\s+)?constraints?|forget\s+(?:my\s+)?budget|remove\s+(?:my\s+)?budget)\b",
    re.IGNORECASE,
)
_BASKET_SCOPE_RE = re.compile(
    r"\b(?:entire\s+order|whole\s+order|full\s+order|order\s+total|total|basket|cart|bag|order\s+budget|budget)\b",
    re.IGNORECASE,
)
_BUDGET_CHANGE_RE = re.compile(
    r"\b(?:change|raise|increase|lower|reduce|update|set)\b.{0,30}\b(?:budget|total|limit|cap)\b.{0,20}\bto\s*(?:₹|rs\.?|inr)?\s*(\d{1,6})\b",
    re.IGNORECASE,
)
_BUDGET_FROM_TO_RE = re.compile(
    r"\b(?:from)\s*(?:₹|rs\.?|inr)?\s*\d{1,6}\s+\bto\s*(?:₹|rs\.?|inr)?\s*(\d{1,6})\b",
    re.IGNORECASE,
)
_STRICT_PRICE_RE = re.compile(
    r"\b(?:under|below|less\s+than)\s*(?:₹|rs\.?|inr)?\s*(\d{1,6})(?!\s*(?:min(?:ute)?s?|hrs?|hours?|km)\b)\b",
    re.IGNORECASE,
)
_INCL_PRICE_RE = re.compile(
    r"(?:\b(?:at\s+most|up\s+to|max(?:imum)?|within|limit(?:\s+of)?|cap(?:\s+of)?)\s*(?:₹|rs\.?|inr)?\s*(\d{1,6})(?!\s*(?:min(?:ute)?s?|hrs?|hours?|km)\b)\b|(?:₹|rs\.?|inr)\s*(\d{1,6})\s+or\s+less\b)",
    re.IGNORECASE,
)
_ETA_RE = re.compile(
    r"\b(?:within|in|under|arrives?\s+in|delivered\s+in|delivery\s+within|at\s+most|up\s+to)\s*(\d{1,3})\s*(?:min(?:ute)?s?)\b",
    re.IGNORECASE,
)
_VEG_RE = re.compile(r"\b(?:vegetarian|veg\s+only|pure\s+veg|veg)\b", re.IGNORECASE)
_JAIN_RE = re.compile(r"\bjain\b", re.IGNORECASE)
_SPICY_RE = re.compile(r"\b(?:spicy|extra\s+spicy|very\s+spicy|hot)\b", re.IGNORECASE)
_MILD_RE = re.compile(r"\b(?:mild|not\s+spicy|non[\s-]?spicy)\b", re.IGNORECASE)
_ALLERGEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dairy", re.compile(r"\b(?:dairy[\s-]?free|no\s+dairy|without\s+dairy|avoid\s+dairy|lactose[\s-]?free|allergic\s+to\s+dairy)\b", re.IGNORECASE)),
    ("egg", re.compile(r"\b(?:egg[\s-]?free|no\s+eggs?|without\s+eggs?|avoid\s+eggs?|eggless|allergic\s+to\s+eggs?)\b", re.IGNORECASE)),
    ("gluten", re.compile(r"\b(?:gluten[\s-]?free|no\s+gluten|without\s+gluten|avoid\s+gluten|allergic\s+to\s+gluten)\b", re.IGNORECASE)),
    ("peanut", re.compile(r"\b(?:peanut[\s-]?free|no\s+peanuts?|without\s+peanuts?|avoid\s+peanuts?|allergic\s+to\s+peanuts?)\b", re.IGNORECASE)),
    ("shellfish", re.compile(r"\b(?:shellfish[\s-]?free|no\s+shellfish|without\s+shellfish|avoid\s+shellfish|allergic\s+to\s+shellfish)\b", re.IGNORECASE)),
    ("soy", re.compile(r"\b(?:soy[\s-]?free|soya[\s-]?free|no\s+soy[a]?|without\s+soy[a]?|avoid\s+soy[a]?|allergic\s+to\s+soy[a]?)\b", re.IGNORECASE)),
    ("tree_nut", re.compile(r"\b(?:tree[\s-]?nut[\s-]?free|nut[\s-]?free|no\s+tree[\s-]?nuts?|without\s+tree[\s-]?nuts?|avoid\s+tree[\s-]?nuts?|no\s+nuts?|without\s+nuts?|avoid\s+nuts?|allergic\s+to\s+(?:tree[\s-]?)?nuts?)\b", re.IGNORECASE)),
)


class ActiveOrderConstraints(BaseModel):
    """Server-enforced current-order constraints carried across Genie chat turns."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_total: int | None = None
    max_total_below: int | None = None
    max_price: int | None = None
    price_below: int | None = None
    max_eta_minutes: int | None = None
    spice_min: int | None = None
    spice_max: int | None = None
    veg_only: bool = False
    jain_friendly: bool = False
    exclude_allergens: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return self == ActiveOrderConstraints()

    def to_storage_payload(self) -> dict[str, object]:
        return {
            "kind": "order_constraints",
            "status": "active" if not self.is_empty() else "cleared",
            "constraints": {
                "max_total": self.max_total,
                "max_total_below": self.max_total_below,
                "max_price": self.max_price,
                "price_below": self.price_below,
                "max_eta_minutes": self.max_eta_minutes,
                "spice_min": self.spice_min,
                "spice_max": self.spice_max,
                "veg_only": self.veg_only,
                "jain_friendly": self.jain_friendly,
                "exclude_allergens": list(self.exclude_allergens),
            },
        }


def extract_turn_order_constraints(message: str) -> tuple[dict[str, Any], bool]:
    """Extract explicit current-order constraints from raw user text.

    Returns ``(delta, reset_requested)``.
    """
    if not isinstance(message, str) or not message.strip():
        return {}, False
    reset = bool(_RESET_RE.search(message))
    delta: dict[str, Any] = {}

    is_basket_scope = bool(_BASKET_SCOPE_RE.search(message))
    change_match = _BUDGET_CHANGE_RE.search(message) or (
        _BUDGET_FROM_TO_RE.search(message) if is_basket_scope else None
    )
    if change_match is not None:
        val = int(change_match.group(1))
        if val > 0:
            delta["max_total"] = val
            delta["max_total_below"] = None
    else:
        strict_m = _STRICT_PRICE_RE.findall(message)
        incl_raw = _INCL_PRICE_RE.findall(message)
        incl_m = [int(a or b) for a, b in incl_raw]
        if strict_m:
            val = int(strict_m[-1])
            if val > 0:
                if is_basket_scope:
                    delta["max_total_below"] = val
                    delta["max_total"] = None
                else:
                    delta["price_below"] = val
                    delta["max_price"] = None
        elif incl_m:
            val = int(incl_m[-1])
            if val > 0:
                if is_basket_scope:
                    delta["max_total"] = val
                    delta["max_total_below"] = None
                else:
                    delta["max_price"] = val
                    delta["price_below"] = None

    eta_m = _ETA_RE.findall(message)
    if eta_m:
        eta_val = int(eta_m[-1])
        if 1 <= eta_val <= 240:
            delta["max_eta_minutes"] = eta_val

    if _JAIN_RE.search(message):
        delta["jain_friendly"] = True
        delta["veg_only"] = True
    elif _VEG_RE.search(message):
        delta["veg_only"] = True

    extra_allergens = sorted(
        {code for code, pattern in _ALLERGEN_PATTERNS if pattern.search(message)}
    )
    if extra_allergens:
        delta["exclude_allergens"] = extra_allergens

    # Avoid treating "swap ... for something less spicy" as a permanent mild-only constraint.
    if _SPICY_RE.search(message) and not _MILD_RE.search(message) and not re.search(r"\bless\s+spicy\b", message, re.IGNORECASE):
        delta["spice_min"] = 4
    elif _MILD_RE.search(message) and not _SPICY_RE.search(message):
        delta["spice_max"] = 2

    return delta, reset


def merge_order_constraints(
    existing: ActiveOrderConstraints,
    delta: dict[str, Any],
    *,
    reset: bool = False,
) -> tuple[ActiveOrderConstraints, bool]:
    """Merge extracted delta into existing constraints. Returns ``(merged, changed)``."""
    base = ActiveOrderConstraints() if reset else existing
    if not delta:
        return base, (reset and not existing.is_empty())

    merged_allergens = tuple(
        sorted(set(base.exclude_allergens) | set(delta.get("exclude_allergens", ())))
    )
    candidate = ActiveOrderConstraints(
        max_total=delta["max_total"] if "max_total" in delta else base.max_total,
        max_total_below=(
            delta["max_total_below"] if "max_total_below" in delta else base.max_total_below
        ),
        max_price=delta["max_price"] if "max_price" in delta else base.max_price,
        price_below=delta["price_below"] if "price_below" in delta else base.price_below,
        max_eta_minutes=(
            delta["max_eta_minutes"] if "max_eta_minutes" in delta else base.max_eta_minutes
        ),
        spice_min=delta["spice_min"] if "spice_min" in delta else base.spice_min,
        spice_max=delta["spice_max"] if "spice_max" in delta else base.spice_max,
        veg_only=bool(base.veg_only or delta.get("veg_only", False)),
        jain_friendly=bool(base.jain_friendly or delta.get("jain_friendly", False)),
        exclude_allergens=merged_allergens,
    )
    return candidate, (candidate != existing or reset)


def apply_order_constraints_to_tool_args(
    tool_name: str,
    arguments: dict[str, Any],
    constraints: ActiveOrderConstraints | None,
) -> dict[str, Any]:
    """Deterministically apply active current-order constraints to tool arguments.

    Tighten-only merge: prevents the LLM from accidentally dropping active
    hard limits, extra allergens, or delivery deadlines on later turns.
    """
    if constraints is None or constraints.is_empty():
        return arguments
    out = dict(arguments)

    def _merge_allergens() -> None:
        if not constraints.exclude_allergens:
            return
        existing = out.get("exclude_allergens")
        merged = set(constraints.exclude_allergens)
        if isinstance(existing, list):
            merged.update(str(x).strip().lower() for x in existing if isinstance(x, str) and x.strip())
        out["exclude_allergens"] = sorted(merged)

    def _tighten_upper(key: str, active_val: int | None) -> None:
        if active_val is None:
            return
        cur = out.get(key)
        if isinstance(cur, int) and not isinstance(cur, bool) and cur > 0:
            out[key] = min(cur, active_val)
        elif cur is None:
            out[key] = active_val

    def _tighten_lower(key: str, active_val: int | None) -> None:
        if active_val is None:
            return
        cur = out.get(key)
        if isinstance(cur, int) and not isinstance(cur, bool):
            out[key] = max(cur, active_val)
        elif cur is None:
            out[key] = active_val

    if tool_name == "add_to_cart":
        mode = out.get("mode", "add")
        if mode == "remove":
            return out
        _merge_allergens()
        _tighten_upper("max_total", constraints.max_total)
        _tighten_upper("max_total_below", constraints.max_total_below)
        _tighten_upper("max_eta_minutes", constraints.max_eta_minutes)
        return out

    if tool_name in ("search_restaurants", "get_menu"):
        _merge_allergens()
        if constraints.veg_only:
            out["veg_only"] = True
        if constraints.jain_friendly:
            out["jain_friendly"] = True
        _tighten_lower("spice_min", constraints.spice_min)
        _tighten_upper("spice_max", constraints.spice_max)
        _tighten_upper("max_eta_minutes", constraints.max_eta_minutes)
        # Enforce explicit per-dish cap; if only an entire-order cap is active,
        # each qualifying dish must individually fit within that cap too.
        _tighten_upper("price_below", constraints.price_below or constraints.max_total_below)
        _tighten_upper("max_price", constraints.max_price or constraints.max_total)
        return out

    return out


async def load_active_order_constraints(
    session: AsyncSession,
    user_id: object,
) -> ActiveOrderConstraints:
    """Load the user's latest server-owned active order constraints row."""
    payload = (
        await session.execute(
            select(ChatMessageRow.tool_payload)
            .where(
                ChatMessageRow.user_id == user_id,
                ChatMessageRow.role == "tool",
                ChatMessageRow.tool_name == ORDER_CONSTRAINTS_TOOL,
            )
            .order_by(ChatMessageRow.id.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if not isinstance(payload, dict) or payload.get("status") != "active":
        return ActiveOrderConstraints()
    raw = payload.get("constraints")
    if not isinstance(raw, dict):
        return ActiveOrderConstraints()
    try:
        return ActiveOrderConstraints.model_validate(raw)
    except Exception:
        return ActiveOrderConstraints()


__all__ = [
    "ORDER_CONSTRAINTS_TOOL",
    "ActiveOrderConstraints",
    "apply_order_constraints_to_tool_args",
    "extract_turn_order_constraints",
    "load_active_order_constraints",
    "merge_order_constraints",
]
