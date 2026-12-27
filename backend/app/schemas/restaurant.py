import math
import re

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.models.enums import AllergenEnum, EtaSourceEnum
from app.schemas.profile import PG_INT32_MAX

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
    min_rating: float | None = None
    max_eta_minutes: int | None = None
    max_price: int | None = None
    price_below: int | None = None
    spice_min: int | None = None
    spice_max: int | None = None
    veg_only: bool | None = None
    jain_friendly: bool | None = None
    exclude_allergens: list[AllergenEnum] | None = None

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

    @field_validator("min_rating", mode="before")
    @classmethod
    def _validate_min_rating(cls, value: object) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("min_rating must be a finite number between 0 and 5.")
        if isinstance(value, (int, float)):
            rating = float(value)
        elif isinstance(value, str):
            stripped = value.strip()
            try:
                rating = float(stripped)
            except ValueError as exc:
                raise ValueError("min_rating must be a finite number between 0 and 5.") from exc
        else:
            raise ValueError("min_rating must be a finite number between 0 and 5.")
        if not math.isfinite(rating) or not (0.0 <= rating <= 5.0):
            raise ValueError("min_rating must be between 0 and 5.")
        return rating

    @field_validator("veg_only", "jain_friendly", mode="before")
    @classmethod
    def _validate_opt_bool(cls, value: object) -> bool | None:
        if value is None:
            return None
        if not isinstance(value, bool):
            raise ValueError("Filter flag must be a boolean.")
        return value

    @field_validator("max_eta_minutes", "max_price", "price_below", "spice_min", "spice_max", mode="before")
    @classmethod
    def _validate_opt_int(cls, value: object, info) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError(f"{info.field_name} must be an integer.")
        if isinstance(value, int):
            parsed = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not _INT_STR_RE.fullmatch(stripped):
                raise ValueError(f"{info.field_name} must be an integer.")
            parsed = int(stripped)
        else:
            raise ValueError(f"{info.field_name} must be an integer.")
        bounds = {
            "max_eta_minutes": (1, 240),
            "max_price": (1, PG_INT32_MAX),
            "price_below": (1, PG_INT32_MAX),
            "spice_min": (0, 5),
            "spice_max": (0, 5),
        }
        low, high = bounds[str(info.field_name)]
        if not (low <= parsed <= high):
            raise ValueError(f"{info.field_name} must be between {low} and {high}.")
        return parsed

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
                normalized = item.strip().lower()
                if not normalized or "\x00" in item:
                    raise ValueError("Invalid allergen code.")
                token = AllergenEnum(normalized)
            else:
                raise ValueError("Invalid allergen code.")
            parsed.append(token)
        return list(dict.fromkeys(parsed))

    @model_validator(mode="after")
    def _validate_spice_range(self) -> "RestaurantQuery":
        if (
            self.spice_min is not None
            and self.spice_max is not None
            and self.spice_min > self.spice_max
        ):
            raise ValueError("spice_min must be less than or equal to spice_max.")
        return self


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
