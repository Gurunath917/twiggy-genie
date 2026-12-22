from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import EtaSourceEnum
from app.schemas.cart import CartWarningOut
from app.schemas.profile import PG_INT32_MAX


def _validate_strict_optional_budget(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("budget must be a positive integer.")
    if value < 1 or value > PG_INT32_MAX:
        raise ValueError(f"budget must be between 1 and {PG_INT32_MAX}.")
    return value


class OrderPreviewRequest(BaseModel):
    """Optional POST /api/orders/preview request body."""

    model_config = ConfigDict(extra="forbid")

    budget: int | None = Field(default=None, gt=0, le=PG_INT32_MAX)

    @field_validator("budget", mode="before")
    @classmethod
    def _validate_budget(cls, value: object) -> int | None:
        return _validate_strict_optional_budget(value)


class OrderPreviewRestaurantOut(BaseModel):
    """Restaurant summary included in OrderPreviewResponse."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str


class OrderPreviewItemOut(BaseModel):
    """Validated line item snapshot included in OrderPreviewResponse."""

    model_config = ConfigDict(extra="forbid")

    dish_id: str
    name: str
    quantity: int
    unit_price: int


class OrderPreviewResponse(BaseModel):
    """Approved REST response contract for POST /api/orders/preview."""

    model_config = ConfigDict(extra="forbid")

    confirmation_id: UUID
    order_fingerprint: str
    consent_url: str
    expires_at: datetime
    expires_in_seconds: int
    restaurant: OrderPreviewRestaurantOut
    items: list[OrderPreviewItemOut]
    total_amount: int
    eta_minutes: int
    eta_source: EtaSourceEnum
    eta_is_estimated: bool
    requires_second_confirmation: bool
    cart_version: int
    warnings: list[CartWarningOut]
