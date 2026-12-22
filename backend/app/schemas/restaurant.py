import re

from pydantic import BaseModel, ConfigDict, field_validator

from app.models.enums import EtaSourceEnum

SUPPORTED_CITIES: tuple[str, ...] = (
    "Bengaluru",
    "Chennai",
    "Delhi",
    "Hyderabad",
    "Mumbai",
    "Pune",
)

SUPPORTED_CUISINES: tuple[str, ...] = (
    "Biryani",
    "Chinese",
    "Desserts",
    "Healthy",
    "North Indian",
    "Seafood",
    "South Indian",
    "Street Food",
)

_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _normalize_text_param(
    value: object,
    *,
    field_name: str,
    allow_empty_as_none: bool,
    max_length: int | None = None,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    if "\x00" in value:
        raise ValueError(f"{field_name} cannot contain NUL characters.")
    normalized = " ".join(value.strip().split())
    if not normalized:
        if allow_empty_as_none:
            return None
        raise ValueError(f"{field_name} cannot be blank.")
    if max_length is not None and len(normalized) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters.")
    return normalized


class RestaurantQuery(BaseModel):
    """Discovery query parameters usable for both HTTP query parsing and service validation."""

    model_config = ConfigDict(extra="forbid")

    city: str | None = None
    cuisine: str | None = None
    name_query: str | None = None
    open_only: bool = True
    veg_safe: bool | None = None
    max_price_band: int | None = None

    @field_validator("city", mode="before")
    @classmethod
    def _validate_city(cls, value: object) -> str | None:
        return _normalize_text_param(value, field_name="city", allow_empty_as_none=False)

    @field_validator("cuisine", mode="before")
    @classmethod
    def _validate_cuisine(cls, value: object) -> str | None:
        return _normalize_text_param(value, field_name="cuisine", allow_empty_as_none=False)

    @field_validator("name_query", mode="before")
    @classmethod
    def _validate_name_query(cls, value: object) -> str | None:
        return _normalize_text_param(
            value,
            field_name="name_query",
            allow_empty_as_none=True,
            max_length=100,
        )

    @field_validator("max_price_band", mode="before")
    @classmethod
    def _validate_max_price_band(cls, value: object) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("max_price_band must be an integer between 1 and 4.")
        if isinstance(value, int):
            band = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not _INT_STR_RE.fullmatch(stripped):
                raise ValueError("max_price_band must be an integer between 1 and 4.")
            band = int(stripped)
        else:
            raise ValueError("max_price_band must be an integer between 1 and 4.")
        if not (1 <= band <= 4):
            raise ValueError("max_price_band must be between 1 and 4.")
        return band


class RestaurantSummaryOut(BaseModel):
    """MCP-safe restaurant summary schema (structurally excludes description)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    price_band: int
    is_open: bool
    open_hours: str
    eta_minutes: int
    eta_source: EtaSourceEnum
    eta_is_estimated: bool


class RestaurantOut(RestaurantSummaryOut):
    """REST restaurant representation including verbatim untrusted description."""

    description: str


class RestaurantListResponse(BaseModel):
    """GET /api/restaurants response envelope."""

    model_config = ConfigDict(extra="forbid")

    restaurants: list[RestaurantOut]


class RestaurantDetailOut(RestaurantOut):
    """GET /api/restaurants/{id} response schema with menu_url."""

    menu_url: str
