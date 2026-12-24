"""Typed Commerce adapters for the official MCP server."""

from typing import Annotated, Any
from uuid import UUID

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools import Tool
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.errors import AppError
from app.mcp.context import run_commerce_tool, tool_error, tool_result
from app.models.enums import AllergenEnum
from app.schemas.cart import CartItemAddRequest, CartResponse
from app.schemas.menu import MenuDetails, MenuQuery
from app.schemas.profile import PG_INT32_MAX
from app.schemas.restaurant import RestaurantSummaryOut
from app.services import cart_service, menu_service, restaurant_service

PositiveAmount = Annotated[StrictInt, Field(gt=0, le=PG_INT32_MAX)]
SpiceLevel = Annotated[StrictInt, Field(ge=0, le=5)]


class SearchResults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    restaurants: list[RestaurantSummaryOut]


async def search_restaurants(
    ctx: Context,
    city: str | None = None,
    cuisine: str | None = None,
    name_query: Annotated[str, Field(max_length=100)] | None = None,
    open_only: StrictBool = True,
    veg_safe: StrictBool | None = None,
    max_price_band: Annotated[StrictInt, Field(ge=1, le=4)] | None = None,
) -> Annotated[CallToolResult, SearchResults]:
    """Find restaurants by city, cuisine, name, availability and price. Defaults to the profile city and vegetarian safety preferences."""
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
        )
        return tool_result(SearchResults(restaurants=[r.to_summary_out() for r in results]))

    return await run_commerce_tool(ctx, search)


async def get_menu(
    ctx: Context,
    restaurant_id: Annotated[str, Field(pattern=r"^R\d{3}$")],
    veg_only: StrictBool | None = None,
    jain_friendly: StrictBool | None = None,
    max_price: PositiveAmount | None = None,
    spice_min: SpiceLevel | None = None,
    spice_max: SpiceLevel | None = None,
    exclude_allergens: list[AllergenEnum] | None = None,
) -> Annotated[CallToolResult, MenuDetails]:
    """Browse a restaurant's menu, including when closed. Filters can only tighten the profile's diet and allergen restrictions."""
    try:
        query = MenuQuery(
            veg_only=veg_only,
            jain_friendly=jain_friendly,
            max_price=max_price,
            spice_min=spice_min,
            spice_max=spice_max,
            exclude_allergens=exclude_allergens,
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
    quantity: Annotated[StrictInt, Field(ge=1, le=50)] = 1,
    budget: PositiveAmount | None = None,
    confirm_switch: StrictBool = False,
) -> Annotated[CallToolResult, CartResponse]:
    """Add a dish to the active cart. Set confirm_switch only after a restaurant mismatch and explicit user approval to replace the cart contents."""
    async def add(user_id: UUID, session: AsyncSession) -> CallToolResult:
        payload = CartItemAddRequest(
            dish_id=dish_id, quantity=quantity, budget=budget, confirm_switch=confirm_switch
        )
        return tool_result(await cart_service.add_to_cart(session, user_id, payload))

    return await run_commerce_tool(ctx, add)


async def view_cart(
    ctx: Context, budget: PositiveAmount | None = None
) -> Annotated[CallToolResult, CartResponse]:
    """View the active cart, price snapshots, compatibility issues and optional budget warnings."""
    async def view(user_id: UUID, session: AsyncSession) -> CallToolResult:
        return tool_result(await cart_service.get_cart(session, user_id, budget=budget))

    return await run_commerce_tool(ctx, view)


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
    for handler in (search_restaurants, get_menu, add_to_cart, view_cart):
        read_only = handler is not add_to_cart
        tool = CommerceTool.from_function(
            handler,
            annotations=ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=not read_only,
                idempotent_hint=read_only,
                open_world_hint=False,
            ),
        )
        tool.parameters["additionalProperties"] = False
        tools.append(tool)
    return tools
