from datetime import datetime
import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import EtaSourceEnum, OrderStatusEnum
from app.schemas.cart import CartWarningOut
from app.schemas.profile import PG_INT32_MAX

_FINGERPRINT_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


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


class OrderConsentRequest(BaseModel):
    """Strict POST /api/orders/confirmations/{confirmation_id}/consent request body."""

    model_config = ConfigDict(extra="forbid")

    step: int
    order_fingerprint: str
    total_amount: int

    @field_validator("step", mode="before")
    @classmethod
    def _validate_step(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value not in (1, 2):
            raise ValueError("step must be integer 1 or 2.")
        return value

    @field_validator("order_fingerprint", mode="before")
    @classmethod
    def _validate_fingerprint(cls, value: object) -> str:
        if not isinstance(value, str) or not _FINGERPRINT_HEX_RE.fullmatch(value):
            raise ValueError("order_fingerprint must be 64 lowercase hexadecimal characters.")
        return value

    @field_validator("total_amount", mode="before")
    @classmethod
    def _validate_total_amount(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("total_amount must be a non-negative integer.")
        if value < 0 or value > PG_INT32_MAX:
            raise ValueError(f"total_amount must be between 0 and {PG_INT32_MAX}.")
        return value


class OrderConsentResponse(BaseModel):
    """Approved REST response contract for explicit consent recording."""

    model_config = ConfigDict(extra="forbid")

    confirmation_id: UUID
    step: int
    consented: bool
    requires_second_confirmation: bool
    ready_to_place: bool


class OrderPlaceRequest(BaseModel):
    """Strict POST /api/orders placement request body."""

    model_config = ConfigDict(extra="forbid")

    confirmation_id: UUID


class OrderOut(BaseModel):
    """Public order summary returned on placement."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    status: OrderStatusEnum
    restaurant_id: str
    total_amount: int
    eta_minutes: int
    eta_source: EtaSourceEnum
    eta_is_estimated: bool
    placed_at: datetime


class OrderPlaceResponse(BaseModel):
    """Approved REST response contract for POST /api/orders."""

    model_config = ConfigDict(extra="forbid")

    order: OrderOut


class OrderEventOut(BaseModel):
    """Public order state-transition event (excludes internal notes)."""

    model_config = ConfigDict(extra="forbid")

    from_status: OrderStatusEnum | None
    to_status: OrderStatusEnum
    occurred_at: datetime


class OrderListResponse(BaseModel):
    """Approved REST response contract for GET /api/orders."""

    model_config = ConfigDict(extra="forbid")

    orders: list[OrderOut]


class OrderDetailResponse(BaseModel):
    """Approved REST response contract for GET /api/orders/{id}."""

    model_config = ConfigDict(extra="forbid")

    order: OrderOut
    events: list[OrderEventOut]


class OrderCancelRequest(BaseModel):
    """Optional POST /api/orders/{id}/cancel request body."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=255)

    @field_validator("reason", mode="before")
    @classmethod
    def _validate_reason(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("reason must be a string.")
        if "\x00" in value:
            raise ValueError("reason cannot contain NUL characters.")
        return value


class OrderCancelResponse(BaseModel):
    """Approved REST response contract for POST /api/orders/{id}/cancel."""

    model_config = ConfigDict(extra="forbid")

    order: OrderOut
