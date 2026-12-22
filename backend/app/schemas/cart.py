import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import VegTypeEnum
from app.schemas.profile import PG_INT32_MAX

_DISH_ID_RE = re.compile(r"^D\d{4}$")


def _validate_strict_int(
    value: object, *, field_name: str, low: int, high: int
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer between {low} and {high}.")
    if value < low or value > high:
        raise ValueError(f"{field_name} must be between {low} and {high}.")
    return value


def _validate_strict_optional_budget(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("budget must be a positive integer.")
    if value <= 0 or value > PG_INT32_MAX:
        raise ValueError(f"budget must be between 1 and {PG_INT32_MAX}.")
    return value


class CartItemAddRequest(BaseModel):
    """POST /api/cart/items request payload."""

    model_config = ConfigDict(extra="forbid")

    dish_id: str
    quantity: int = Field(default=1, ge=1, le=50)
    budget: int | None = Field(default=None, gt=0, le=PG_INT32_MAX)
    confirm_switch: bool = False

    @field_validator("dish_id", mode="before")
    @classmethod
    def _validate_dish_id(cls, value: object) -> str:
        if not isinstance(value, str) or "\x00" in value or not _DISH_ID_RE.fullmatch(value):
            raise ValueError("dish_id must match format 'D####'.")
        return value

    @field_validator("quantity", mode="before")
    @classmethod
    def _validate_quantity(cls, value: object) -> int:
        return _validate_strict_int(value, field_name="quantity", low=1, high=50)

    @field_validator("budget", mode="before")
    @classmethod
    def _validate_budget(cls, value: object) -> int | None:
        return _validate_strict_optional_budget(value)

    @field_validator("confirm_switch", mode="before")
    @classmethod
    def _validate_confirm_switch(cls, value: object) -> bool:
        if not isinstance(value, bool):
            raise ValueError("confirm_switch must be a boolean.")
        return value


class CartItemUpdateRequest(BaseModel):
    """PATCH /api/cart/items/{dish_id} request payload (quantity=0 deletes the item)."""

    model_config = ConfigDict(extra="forbid")

    quantity: int = Field(..., ge=0, le=50)

    @field_validator("quantity", mode="before")
    @classmethod
    def _validate_quantity(cls, value: object) -> int:
        return _validate_strict_int(value, field_name="quantity", low=0, high=50)


class CartRestaurantOut(BaseModel):
    """Restaurant summary inside CartResponse."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    is_open: bool


class CartViolationOut(BaseModel):
    """Structured deterministic dietary or allergen violation on a cart line item."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    details: dict[str, Any]


class CartItemOut(BaseModel):
    """Line item serialized inside CartResponse."""

    model_config = ConfigDict(extra="forbid")

    dish_id: str
    name: str
    quantity: int
    unit_price: int
    veg_type: VegTypeEnum
    allergens: list[str]
    violations: list[CartViolationOut]


class CartWarningOut(BaseModel):
    """Non-blocking cart warning (e.g., BUDGET_WARNING)."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str


class CartResponse(BaseModel):
    """Approved cart response contract shared by GET/POST/PATCH cart operations."""

    model_config = ConfigDict(extra="forbid")

    restaurant: CartRestaurantOut | None
    items: list[CartItemOut]
    subtotal: int
    warnings: list[CartWarningOut]
    version: int
