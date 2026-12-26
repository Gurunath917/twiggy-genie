"""In-process adapter connecting the Genie orchestrator to the eight MCP tools.

Calls the exact ``CommerceTool`` instances from ``app.mcp.tools.commerce_tools``
so raw JSON validation, per-call AsyncSession isolation, ownership checks,
allowlisted projections (no restaurant descriptions), and sanitized error
envelopes remain identical to remote ``/mcp`` requests.
"""

import copy
import json
import logging
from collections.abc import Sequence
from typing import Any, Literal, Protocol
from uuid import UUID

from mcp.server.mcpserver.context import Context, ServerRequestContext
from mcp.server.mcpserver.tools import Tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import Request

from app.agent.types import ToolSpec
from app.core.logging import redact_sensitive_text
from app.mcp.tools import PreviewResult, SearchResults, commerce_tools
from app.schemas.cart import CartResponse
from app.schemas.menu import MenuDetails
from app.schemas.order import (
    OrderCancelResponse,
    OrderDetailResponse,
    OrderPlaceResponse,
)

logger = logging.getLogger("twiggy_genie.agent")

EXPECTED_TOOL_NAMES = frozenset(
    {
        "search_restaurants",
        "get_menu",
        "add_to_cart",
        "view_cart",
        "preview_order",
        "place_order",
        "track_order",
        "cancel_order",
    }
)

MAX_RESTAURANTS_IN_MODEL_RESULT = 5
MAX_DISHES_IN_MODEL_RESULT = 8
MAX_EVENTS_IN_MODEL_RESULT = 20

# Model-facing discovery allowlists keep token usage bounded while leaving the
# authoritative ``structured`` payloads (and REST/MCP contracts) untouched.
_MODEL_RESTAURANT_FIELDS = frozenset(
    {
        "id",
        "name",
        "city",
        "cuisine",
        "rating",
        "price_band",
        "is_open",
        "open_hours",
        "eta_minutes",
        "eta_is_estimated",
    }
)
_MODEL_DISH_FIELDS = frozenset(
    {
        "id",
        "name",
        "price",
        "veg_type",
        "allergens",
        "jain_friendly",
        "spice_level",
        "prep_minutes",
        "rating",
    }
)

# Synthetic protocol version label for in-process ServerRequestContext only.
_IN_PROCESS_PROTOCOL_VERSION = "2025-11-25"


class ToolExecutionResult(BaseModel):
    """Validated outcome of one in-process MCP tool invocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str
    status: Literal["ok", "rejected", "unknown"]
    error_code: str | None = None
    error_message: str | None = None
    structured: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(default_factory=dict)
    model_payload_json: str
    state_changed: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class MCPToolExecutor(Protocol):
    """Dependency-injection boundary for agent tool execution."""

    def tool_specs(self) -> list[ToolSpec]: ...

    def is_read_only(self, tool_name: str) -> bool: ...

    async def execute(
        self, user_id: UUID, tool_name: str, arguments: dict[str, Any]
    ) -> ToolExecutionResult: ...


def _compact_json(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _sanitized_error_result(
    *,
    tool: str,
    status: Literal["rejected", "unknown"],
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> ToolExecutionResult:
    safe_message = redact_sensitive_text(str(message))
    safe_details = dict(details) if isinstance(details, dict) else {}
    # Ensure nested strings inside error details are redacted too.
    envelope = {
        "error": {
            "code": str(code),
            "message": safe_message,
            "details": json.loads(
                redact_sensitive_text(
                    json.dumps(safe_details, ensure_ascii=False, allow_nan=False, default=str)
                )
            ),
        }
    }
    return ToolExecutionResult(
        tool=tool,
        status=status,
        error_code=str(code),
        error_message=safe_message,
        structured=envelope,
        summary={"error_code": str(code)},
        model_payload_json=_compact_json(envelope),
        state_changed=False,
    )


def _project_success(
    tool_name: str,
    raw_structured: dict[str, Any],
    *,
    is_read_only: bool,
) -> ToolExecutionResult:
    """Re-validate allowlisted tool outputs and apply quota-safe truncation."""
    if tool_name == "search_restaurants":
        validated = SearchResults.model_validate(raw_structured)
        ordered_restaurants = sorted(
            validated.restaurants, key=lambda item: (-item.rating, item.id)
        )
        total = len(ordered_restaurants)
        shown_models = ordered_restaurants[:MAX_RESTAURANTS_IN_MODEL_RESULT]
        shown = [
            item.model_dump(mode="json", include=_MODEL_RESTAURANT_FIELDS)
            for item in shown_models
        ]
        truncated = total > len(shown)
        model_obj: dict[str, Any] = {
            "restaurants": shown,
            "total_count": total,
            "returned_count": len(shown),
            "truncated": truncated,
        }
        if shown:
            model_obj["eta_note"] = (
                "eta_minutes is travel time only and excludes dish prep_minutes; "
                "total delivery ETA is travel + max dish prep_minutes (authoritative in preview_order)."
            )
        if truncated:
            model_obj["truncation_note"] = (
                "Partial subset; additional matching restaurants exist."
            )
        structured = validated.model_dump(mode="json")
        summary = {"count": total, "returned": len(shown), "truncated": truncated}
    elif tool_name == "get_menu":
        validated = MenuDetails.model_validate(raw_structured)
        # Sort by price ascending (then rating desc, id asc) so truncating the
        # model-facing shortlist never hides affordable options behind Dish ID order.
        ordered_dishes = sorted(
            validated.dishes, key=lambda item: (item.price, -item.rating, item.id)
        )
        total = len(ordered_dishes)
        shown_models = ordered_dishes[:MAX_DISHES_IN_MODEL_RESULT]
        shown = [
            item.model_dump(mode="json", include=_MODEL_DISH_FIELDS)
            for item in shown_models
        ]
        truncated = total > len(shown)
        model_obj = {
            "restaurant": validated.restaurant.model_dump(mode="json"),
            "dishes": shown,
            "total_count": total,
            "returned_count": len(shown),
            "truncated": truncated,
        }
        if shown:
            model_obj["eta_note"] = (
                "Dish prep_minutes are separate from restaurant travel eta_minutes; "
                "total delivery ETA is travel + max dish prep_minutes."
            )
        if truncated:
            model_obj["truncation_note"] = (
                "Partial subset; do not claim no compatible dishes exist from this subset."
            )
        structured = validated.model_dump(mode="json")
        summary = {
            "restaurant_id": validated.restaurant.id,
            "is_open": validated.restaurant.is_open,
            "count": total,
            "returned": len(shown),
            "truncated": truncated,
        }
    elif tool_name in ("add_to_cart", "view_cart"):
        validated = CartResponse.model_validate(raw_structured)
        structured = validated.model_dump(mode="json")
        model_obj = structured
        summary = {
            "restaurant_id": validated.restaurant.id if validated.restaurant else None,
            "item_count": sum(item.quantity for item in validated.items),
            "subtotal": validated.subtotal,
            "version": validated.version,
            "warning_count": len(validated.warnings),
        }
    elif tool_name == "preview_order":
        validated = PreviewResult.model_validate(raw_structured)
        structured = validated.model_dump(mode="json")
        model_obj = structured
        summary = {
            "confirmation_id": str(validated.confirmation_id),
            "total_amount": validated.total_amount,
            "requires_second_confirmation": validated.requires_second_confirmation,
            "expires_in_seconds": validated.expires_in_seconds,
            "warning_count": len(validated.warnings),
        }
    elif tool_name == "place_order":
        validated = OrderPlaceResponse.model_validate(raw_structured)
        structured = validated.model_dump(mode="json")
        model_obj = structured
        summary = {
            "order_id": str(validated.order.id),
            "status": validated.order.status.value,
            "restaurant_id": validated.order.restaurant_id,
            "total_amount": validated.order.total_amount,
        }
    elif tool_name == "cancel_order":
        validated = OrderCancelResponse.model_validate(raw_structured)
        structured = validated.model_dump(mode="json")
        model_obj = structured
        summary = {
            "order_id": str(validated.order.id),
            "status": validated.order.status.value,
            "total_amount": validated.order.total_amount,
        }
    elif tool_name == "track_order":
        validated = OrderDetailResponse.model_validate(raw_structured)
        all_events = [e.model_dump(mode="json") for e in validated.events]
        total = len(all_events)
        shown = all_events[-MAX_EVENTS_IN_MODEL_RESULT:]
        truncated = total > len(shown)
        model_obj = {
            "order": validated.order.model_dump(mode="json"),
            "events": shown,
            "total_event_count": total,
            "returned_event_count": len(shown),
            "truncated": truncated,
        }
        if truncated:
            model_obj["truncation_note"] = (
                "Showing the most recent order timeline events only."
            )
        structured = validated.model_dump(mode="json")
        summary = {
            "order_id": str(validated.order.id),
            "status": validated.order.status.value,
            "event_count": total,
            "returned_events": len(shown),
            "truncated": truncated,
        }
    else:  # pragma: no cover - protected by EXPECTED_TOOL_NAMES allowlist
        raise ValueError(f"Unsupported tool projection: {tool_name}")

    return ToolExecutionResult(
        tool=tool_name,
        status="ok",
        structured=structured,
        summary=summary,
        model_payload_json=_compact_json(model_obj),
        state_changed=not is_read_only,
    )


def build_in_process_mcp_context(user_id: UUID) -> Context:
    """Build a trusted server-side Context compatible with pinned mcp==2.4.1."""
    if not isinstance(user_id, UUID):
        raise ValueError("user_id must be a verified UUID.")
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [],
            "state": {"mcp_user_id": user_id},
        }
    )
    req_ctx = ServerRequestContext(
        session=None,  # type: ignore[arg-type]
        lifespan_context=None,
        protocol_version=_IN_PROCESS_PROTOCOL_VERSION,
        method="tools/call",
        request=request,
    )
    return Context(request_context=req_ctx)


class InProcessMCPExecutor:
    """Execute the exact eight CommerceTool handlers in process."""

    def __init__(self, tools: Sequence[Tool] | None = None) -> None:
        loaded = list(tools) if tools is not None else commerce_tools()
        names = {tool.name for tool in loaded}
        if len(loaded) != len(EXPECTED_TOOL_NAMES) or names != EXPECTED_TOOL_NAMES:
            raise ValueError(
                "MCP tool manifest must contain exactly the eight approved Commerce tools."
            )
        self._tools: dict[str, Tool] = {tool.name: tool for tool in loaded}
        self._read_only: dict[str, bool] = {
            tool.name: bool(tool.annotations and tool.annotations.read_only_hint)
            for tool in loaded
        }
        self._ordered_names: tuple[str, ...] = tuple(tool.name for tool in loaded)

    def tool_specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=self._tools[name].name,
                description=self._tools[name].description or "",
                parameters=copy.deepcopy(self._tools[name].parameters),
            )
            for name in self._ordered_names
        ]

    def is_read_only(self, tool_name: str) -> bool:
        return self._read_only.get(tool_name, False)

    async def execute(
        self, user_id: UUID, tool_name: str, arguments: dict[str, Any]
    ) -> ToolExecutionResult:
        if tool_name not in self._tools:
            return _sanitized_error_result(
                tool=tool_name,
                status="rejected",
                code="UNKNOWN_TOOL",
                message="Requested tool is not available.",
            )
        if not isinstance(arguments, dict):
            return _sanitized_error_result(
                tool=tool_name,
                status="rejected",
                code="VALIDATION",
                message="Tool arguments must be a JSON object.",
            )
        read_only = self._read_only[tool_name]
        tool = self._tools[tool_name]
        ctx = build_in_process_mcp_context(user_id)
        try:
            call_result = await tool.run(arguments, ctx, convert_result=False)
        except Exception:
            logger.error("Unexpected in-process MCP tool error tool=%s", tool_name)
            if not read_only:
                return _sanitized_error_result(
                    tool=tool_name,
                    status="unknown",
                    code="MUTATION_OUTCOME_UNKNOWN",
                    message=(
                        "The outcome of this action could not be confirmed. "
                        "Check your current cart or order status before retrying."
                    ),
                )
            return _sanitized_error_result(
                tool=tool_name,
                status="rejected",
                code="INTERNAL_ERROR",
                message="An unexpected internal error occurred.",
            )

        raw = getattr(call_result, "structured_content", None)
        if getattr(call_result, "is_error", False):
            err_block = raw.get("error") if isinstance(raw, dict) else None
            if isinstance(err_block, dict):
                code = str(err_block.get("code", "INTERNAL_ERROR"))
                message = str(err_block.get("message", "Tool execution failed."))
                details = err_block.get("details")
            else:
                code = "INTERNAL_ERROR"
                message = "Tool execution failed."
                details = {}
            # An unexpected internal failure inside run_commerce_tool may occur
            # after a mutating transaction committed; never mark it safely rejected.
            if not read_only and code == "INTERNAL_ERROR":
                return _sanitized_error_result(
                    tool=tool_name,
                    status="unknown",
                    code="MUTATION_OUTCOME_UNKNOWN",
                    message=(
                        "The outcome of this action could not be confirmed. "
                        "Check your current cart or order status before retrying."
                    ),
                )
            return _sanitized_error_result(
                tool=tool_name,
                status="rejected",
                code=code,
                message=message,
                details=details if isinstance(details, dict) else {},
            )

        if not isinstance(raw, dict):
            if not read_only:
                return _sanitized_error_result(
                    tool=tool_name,
                    status="unknown",
                    code="MUTATION_OUTCOME_UNKNOWN",
                    message=(
                        "The outcome of this action could not be confirmed. "
                        "Check your current cart or order status before retrying."
                    ),
                )
            return _sanitized_error_result(
                tool=tool_name,
                status="rejected",
                code="INVALID_TOOL_RESULT",
                message="Tool returned an invalid structured result.",
            )

        try:
            return _project_success(tool_name, raw, is_read_only=read_only)
        except (ValidationError, ValueError):
            logger.error("Failed to validate tool output projection tool=%s", tool_name)
            if not read_only:
                return _sanitized_error_result(
                    tool=tool_name,
                    status="unknown",
                    code="MUTATION_OUTCOME_UNKNOWN",
                    message=(
                        "The outcome of this action could not be confirmed. "
                        "Check your current cart or order status before retrying."
                    ),
                )
            return _sanitized_error_result(
                tool=tool_name,
                status="rejected",
                code="INVALID_TOOL_RESULT",
                message="Tool returned an unexpected response shape.",
            )


__all__ = [
    "EXPECTED_TOOL_NAMES",
    "InProcessMCPExecutor",
    "MAX_DISHES_IN_MODEL_RESULT",
    "MAX_EVENTS_IN_MODEL_RESULT",
    "MAX_RESTAURANTS_IN_MODEL_RESULT",
    "MCPToolExecutor",
    "ToolExecutionResult",
    "build_in_process_mcp_context",
]
