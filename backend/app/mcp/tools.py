"""Typed Commerce adapters for the official MCP server."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools import Tool
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.errors import AppError
from app.mcp.context import run_commerce_tool, tool_error, tool_result
from app.models.enums import AllergenEnum, EtaSourceEnum
from app.schemas.cart import CartResponse, CartWarningOut
from app.schemas.menu import MenuDetails, MenuQuery
from app.schemas.order import (
    OrderCancelRequest,
    OrderCancelResponse,
    OrderDetailResponse,
    OrderPlaceRequest,
    OrderPlaceResponse,
    OrderPreviewRequest,
)
from app.schemas.profile import PG_INT32_MAX
from app.schemas.restaurant import RestaurantSummaryOut
from app.services import cart_service, menu_service, order_service, restaurant_service

PositiveAmount = Annotated[StrictInt, Field(gt=0, le=PG_INT32_MAX)]
SpiceLevel = Annotated[StrictInt, Field(ge=0, le=5)]


class SearchResults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    restaurants: list[RestaurantSummaryOut]


def _canonical_uuid(value: object) -> UUID:
    """Accept only the hyphenated UUID strings advertised by the wire schema."""
    if not isinstance(value, str):
        raise ValueError("Expected a UUID string.")
    parsed = UUID(value)
    if str(parsed) != value.lower():
        raise ValueError("Expected a hyphenated UUID.")
    return parsed


WireUUID = Annotated[UUID, BeforeValidator(_canonical_uuid)]


class PreviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    dish_id: str
    quantity: int
    unit_price: int


class PreviewResult(BaseModel):
    """Public MCP projection of the Commerce preview and its line items."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    confirmation_id: UUID
    order_fingerprint: str
    consent_url: str
    expires_at: datetime
    expires_in_seconds: int
    total_amount: int
    eta_minutes: int
    eta_source: EtaSourceEnum
    eta_is_estimated: bool
    items: list[PreviewItem]
    requires_second_confirmation: bool
    warnings: list[CartWarningOut]


async def search_restaurants(
    ctx: Context,
    city: str | None = None,
    cuisine: str | None = None,
    name_query: Annotated[str, Field(max_length=100)] | None = None,
    open_only: StrictBool = True,
    veg_safe: StrictBool | None = None,
    max_price_band: Annotated[StrictInt, Field(ge=1, le=4)] | None = None,
    min_rating: Annotated[float, Field(ge=0.0, le=5.0)] | None = None,
    max_eta_minutes: Annotated[StrictInt, Field(ge=1, le=240)] | None = None,
    max_price: PositiveAmount | None = None,
    price_below: PositiveAmount | None = None,
    spice_min: SpiceLevel | None = None,
    spice_max: SpiceLevel | None = None,
    veg_only: StrictBool | None = None,
    jain_friendly: StrictBool | None = None,
    exclude_allergens: list[AllergenEnum] | None = None,
) -> Annotated[CallToolResult, SearchResults]:
    """Find restaurants by city, cuisine, name, rating, availability, price band, and combined single-dish filters including travel + prep ETA."""
    if spice_min is not None and spice_max is not None and spice_min > spice_max:
        return tool_error(AppError(422, "VALIDATION", "spice_min must be less than or equal to spice_max."))
    async def search(user_id: UUID, session: AsyncSession) -> CallToolResult:
        user = await get_current_user(user_id, session)
        results = await restaurant_service.search_restaurants(
            session,
            profile=user.profile,
            allergen_codes={a.allergen_code for a in user.user_allergens},
            city=city,
            cuisine=cuisine,
            name_query=name_query,
            open_only=open_only,
            veg_safe=veg_safe,
            max_price_band=max_price_band,
            min_rating=min_rating,
            max_eta_minutes=max_eta_minutes,
            max_price=max_price,
            price_below=price_below,
            spice_min=spice_min,
            spice_max=spice_max,
            veg_only=veg_only,
            jain_friendly=jain_friendly,
            exclude_allergens=exclude_allergens,
        )
        return tool_result(SearchResults(restaurants=[r.to_summary_out() for r in results]))

    return await run_commerce_tool(ctx, search)


async def get_menu(
    ctx: Context,
    restaurant_id: Annotated[str, Field(pattern=r"^R\d{3}$")],
    veg_only: StrictBool | None = None,
    jain_friendly: StrictBool | None = None,
    max_price: PositiveAmount | None = None,
    price_below: PositiveAmount | None = None,
    spice_min: SpiceLevel | None = None,
    spice_max: SpiceLevel | None = None,
    exclude_allergens: list[AllergenEnum] | None = None,
    max_eta_minutes: Annotated[StrictInt, Field(ge=1, le=240)] | None = None,
) -> Annotated[CallToolResult, MenuDetails]:
    """Browse a restaurant's menu, including when closed. Filters can only tighten the profile's diet, allergen, price, spice, and travel + prep ETA restrictions."""
    try:
        query = MenuQuery(
            veg_only=veg_only,
            jain_friendly=jain_friendly,
            max_price=max_price,
            price_below=price_below,
            spice_min=spice_min,
            spice_max=spice_max,
            exclude_allergens=exclude_allergens,
            max_eta_minutes=max_eta_minutes,
        )
    except ValidationError:
        return tool_error(AppError(422, "VALIDATION", "Invalid menu filters or spice range."))

    async def menu(user_id: UUID, session: AsyncSession) -> CallToolResult:
        user = await get_current_user(user_id, session)
        result = await menu_service.get_menu_details(
            session,
            restaurant_id=restaurant_id,
            profile=user.profile,
            allergen_codes={a.allergen_code for a in user.user_allergens},
            params=query,
        )
        return tool_result(result)

    return await run_commerce_tool(ctx, menu)


async def add_to_cart(
    ctx: Context,
    dish_id: Annotated[str, Field(pattern=r"^D\d{4}$")],
    quantity: Annotated[StrictInt, Field(ge=0, le=50)] = 1,
    budget: PositiveAmount | None = None,
    confirm_switch: StrictBool = False,
    mode: Literal["add", "set", "remove", "replace"] = "add",
    replace_dish_id: Annotated[str, Field(pattern=r"^D\d{4}$")] | None = None,
    max_total: PositiveAmount | None = None,
    max_total_below: PositiveAmount | None = None,
    max_eta_minutes: Annotated[StrictInt, Field(ge=1, le=240)] | None = None,
    exclude_allergens: list[AllergenEnum] | None = None,
    require_lower_spice_than_replaced: StrictBool = False,
    require_lower_price_than_replaced: StrictBool = False,
) -> Annotated[CallToolResult, CartResponse]:
    """Edit the active cart: mode='add' adds quantity, 'set' sets exact final quantity (0 removes), 'remove' removes dish_id, 'replace' atomically swaps replace_dish_id for dish_id. Hard max_total, max_total_below, max_eta_minutes, exclude_allergens, and comparison flags enforce guardrails in code."""
    async def add(user_id: UUID, session: AsyncSession) -> CallToolResult:
        return tool_result(
            await cart_service.edit_cart_for_mcp(
                session,
                user_id,
                dish_id=dish_id,
                quantity=quantity,
                mode=mode,
                replace_dish_id=replace_dish_id,
                budget=budget,
                confirm_switch=confirm_switch,
                max_total=max_total,
                max_total_below=max_total_below,
                max_eta_minutes=max_eta_minutes,
                exclude_allergens=exclude_allergens,
                require_lower_spice_than_replaced=require_lower_spice_than_replaced,
                require_lower_price_than_replaced=require_lower_price_than_replaced,
            )
        )

    return await run_commerce_tool(ctx, add)


async def view_cart(
    ctx: Context, budget: PositiveAmount | None = None
) -> Annotated[CallToolResult, CartResponse]:
    """View the active cart, price snapshots, compatibility issues and optional budget warnings."""
    async def view(user_id: UUID, session: AsyncSession) -> CallToolResult:
        return tool_result(await cart_service.get_cart(session, user_id, budget=budget))

    return await run_commerce_tool(ctx, view)


async def preview_order(
    ctx: Context, budget: PositiveAmount | None = None
) -> Annotated[CallToolResult, PreviewResult]:
    """Refresh cart prices and create a single-use preview. This replaces earlier previews and grants no consent."""
    async def preview(user_id: UUID, session: AsyncSession) -> CallToolResult:
        result = await order_service.preview_order(session, user_id, OrderPreviewRequest(budget=budget))
        return tool_result(PreviewResult.model_validate(result))

    return await run_commerce_tool(ctx, preview)


async def place_order(
    ctx: Context, confirmation_id: WireUUID
) -> Annotated[CallToolResult, OrderPlaceResponse]:
    """Place the previewed order once the user has recorded all required approvals via the consent URL."""
    async def place(user_id: UUID, session: AsyncSession) -> CallToolResult:
        request = OrderPlaceRequest(confirmation_id=confirmation_id)
        return tool_result(await order_service.place_order(session, user_id, request))

    return await run_commerce_tool(ctx, place)


async def track_order(
    ctx: Context, order_id: WireUUID
) -> Annotated[CallToolResult, OrderDetailResponse]:
    """Read the current status, totals, ETA and chronological events for an owned order."""
    async def track(user_id: UUID, session: AsyncSession) -> CallToolResult:
        return tool_result(await order_service.get_order_detail(session, user_id, order_id))

    return await run_commerce_tool(ctx, track)


async def cancel_order(
    ctx: Context,
    order_id: WireUUID,
    reason: Annotated[str, Field(max_length=255, pattern=r"^[^\u0000]*$")] | None = None,
) -> Annotated[CallToolResult, OrderCancelResponse]:
    """Cancel an owned PLACED or ACCEPTED order, optionally recording a reason."""
    async def cancel(user_id: UUID, session: AsyncSession) -> CallToolResult:
        request = OrderCancelRequest(reason=reason)
        return tool_result(await order_service.cancel_order(session, user_id, order_id, request))

    return await run_commerce_tool(ctx, cancel)


class CommerceTool(Tool):
    """Validate raw JSON before SDK argument preprocessing can coerce or drop inputs."""

    async def run(self, arguments: dict[str, Any], context: Context, convert_result: bool = False):
        try:
            self.fn_metadata.arg_model.model_validate(arguments, extra="forbid")
        except ValidationError as exc:
            # Report only known field names, never supplied values or arbitrary keys.
            fields = self.parameters["properties"]
            invalid = sorted({
                err["loc"][0] for err in exc.errors(include_input=False)
                if err["loc"] and err["loc"][0] in fields
            })
            return tool_error(AppError(422, "VALIDATION", "Invalid tool arguments.", {"fields": invalid}))
        return await super().run(arguments, context, convert_result=convert_result)


def commerce_tools() -> list[Tool]:
    tools = []
    for handler in (
        search_restaurants, get_menu, add_to_cart, view_cart,
        preview_order, place_order, track_order, cancel_order,
    ):
        read_only = handler in (search_restaurants, get_menu, view_cart, track_order)
        tool = CommerceTool.from_function(
            handler,
            annotations=ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=not read_only,
                # A replayed placement or cancellation fails without further writes.
                idempotent_hint=handler not in (add_to_cart, preview_order),
                open_world_hint=False,
            ),
        )
        tool.parameters["additionalProperties"] = False
        tools.append(tool)
    return tools
