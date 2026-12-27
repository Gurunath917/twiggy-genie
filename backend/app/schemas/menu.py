import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import AllergenEnum, VegTypeEnum
from app.schemas.profile import PG_INT32_MAX

_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _parse_strict_int(
    value: object,
    *,
    field_name: str,
    low: int,
    high: int,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer between {low} and {high}.")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        if "\x00" in value:
            raise ValueError(f"{field_name} cannot contain NUL characters.")
        stripped = value.strip()
        if not _INT_STR_RE.fullmatch(stripped):
            raise ValueError(f"{field_name} must be an integer between {low} and {high}.")
        parsed = int(stripped)
    else:
        raise ValueError(f"{field_name} must be an integer between {low} and {high}.")
    if parsed < low or parsed > high:
        raise ValueError(f"{field_name} must be between {low} and {high}.")
    return parsed


def _validate_strict_optional_bool(value: object, *, field_name: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean.")
    return value


class MenuQuery(BaseModel):
    """Service-level menu filtering parameters reusable by REST and future MCP get_menu."""

    model_config = ConfigDict(extra="forbid")

    veg_only: bool | None = None
    jain_friendly: bool | None = None
    max_price: int | None = Field(default=None, ge=1, le=PG_INT32_MAX)
    price_below: int | None = Field(default=None, ge=1, le=PG_INT32_MAX)
    spice_min: int | None = Field(default=None, ge=0, le=5)
    spice_max: int | None = Field(default=None, ge=0, le=5)
    exclude_allergens: list[AllergenEnum] | None = None
    max_eta_minutes: int | None = Field(default=None, ge=1, le=240)

    @field_validator("veg_only", mode="before")
    @classmethod
    def _validate_veg_only(cls, value: object) -> bool | None:
        return _validate_strict_optional_bool(value, field_name="veg_only")

    @field_validator("jain_friendly", mode="before")
    @classmethod
    def _validate_jain_friendly(cls, value: object) -> bool | None:
        return _validate_strict_optional_bool(value, field_name="jain_friendly")

    @field_validator("max_price", mode="before")
    @classmethod
    def _validate_max_price(cls, value: object) -> int | None:
        return _parse_strict_int(
            value, field_name="max_price", low=1, high=PG_INT32_MAX
        )

    @field_validator("price_below", mode="before")
    @classmethod
    def _validate_price_below(cls, value: object) -> int | None:
        return _parse_strict_int(
            value, field_name="price_below", low=1, high=PG_INT32_MAX
        )

    @field_validator("max_eta_minutes", mode="before")
    @classmethod
    def _validate_max_eta_minutes(cls, value: object) -> int | None:
        return _parse_strict_int(
            value, field_name="max_eta_minutes", low=1, high=240
        )

    @field_validator("spice_min", mode="before")
    @classmethod
    def _validate_spice_min(cls, value: object) -> int | None:
        return _parse_strict_int(value, field_name="spice_min", low=0, high=5)

    @field_validator("spice_max", mode="before")
    @classmethod
    def _validate_spice_max(cls, value: object) -> int | None:
        return _parse_strict_int(value, field_name="spice_max", low=0, high=5)

    @field_validator("exclude_allergens", mode="before")
    @classmethod
    def _validate_exclude_allergens(cls, value: object) -> list[AllergenEnum] | None:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)):
            raise ValueError("exclude_allergens must be a list of allergen codes.")
        parsed: list[AllergenEnum] = []
        for item in value:
            if isinstance(item, AllergenEnum):
                token = item
            elif isinstance(item, str):
                if "\x00" in item:
                    raise ValueError("exclude_allergens cannot contain NUL characters.")
                normalized = item.strip().lower()
                if not normalized:
                    raise ValueError("exclude_allergens cannot contain blank tokens.")
                token = AllergenEnum(normalized)
            else:
                raise ValueError("exclude_allergens must contain valid allergen codes.")
            parsed.append(token)
        return list(dict.fromkeys(parsed))

    @model_validator(mode="after")
    def _validate_spice_range(self) -> "MenuQuery":
        if (
            self.spice_min is not None
            and self.spice_max is not None
            and self.spice_min > self.spice_max
        ):
            raise ValueError("spice_min must be less than or equal to spice_max.")
        return self


class MenuRestaurantOut(BaseModel):
    """Approved REST menu restaurant summary containing exactly id, name, and is_open."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    is_open: bool


class DishOut(BaseModel):
    """Approved menu dish schema with explicit public field allowlist."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    veg_type: VegTypeEnum
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    rating: float


class MenuResponse(BaseModel):
    """GET /api/restaurants/{id}/menu response envelope."""

    model_config = ConfigDict(extra="forbid")

    restaurant: MenuRestaurantOut
    dishes: list[DishOut]


class MenuRestaurantDetails(MenuRestaurantOut):
    city: str
    open_hours: str


class MenuDetails(MenuResponse):
    """Filtered menu with the restaurant's public location and hours for MCP."""

    restaurant: MenuRestaurantDetails
