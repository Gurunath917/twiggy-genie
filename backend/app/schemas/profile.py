import math

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import AllergenEnum, DietEnum
from app.schemas.auth import DatasetCity

PG_INT32_MAX = 2_147_483_647


def _validate_strict_coord(value: object, *, field_name: str, low: float, high: float) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number.")
    if value < low or value > high:
        raise ValueError(f"{field_name} must be between {low} and {high}.")
    try:
        coerced = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field_name} must be a finite number.") from exc
    if not math.isfinite(coerced):
        raise ValueError(f"{field_name} must be a finite number.")
    return coerced


def _omit_default_from_schema(schema: dict[str, object]) -> None:
    schema.pop("default", None)


class ProfileUpdateRequest(BaseModel):
    """PATCH /api/me partial profile update payload."""

    model_config = ConfigDict(extra="forbid")

    diet: DietEnum = Field(default=None, json_schema_extra=_omit_default_from_schema)  # type: ignore[assignment]
    allergens: list[AllergenEnum] = Field(default=None, json_schema_extra=_omit_default_from_schema)  # type: ignore[assignment]
    city: DatasetCity = Field(default=None, json_schema_extra=_omit_default_from_schema)  # type: ignore[assignment]
    budget: int | None = Field(default=None, gt=0, le=PG_INT32_MAX)
    address_line: str | None = Field(default=None, max_length=255)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)

    @field_validator("diet", mode="before")
    @classmethod
    def _reject_null_diet(cls, value: object) -> object:
        if value is None:
            raise ValueError("diet cannot be null.")
        return value

    @field_validator("city", mode="before")
    @classmethod
    def _reject_null_city(cls, value: object) -> object:
        if value is None:
            raise ValueError("city cannot be null.")
        return value

    @field_validator("allergens", mode="before")
    @classmethod
    def _reject_null_allergens(cls, value: object) -> object:
        if value is None:
            raise ValueError("allergens cannot be null.")
        return value

    @field_validator("allergens")
    @classmethod
    def _deduplicate_allergens(
        cls, values: list[AllergenEnum] | None
    ) -> list[AllergenEnum] | None:
        if values is None:
            return None
        return list(dict.fromkeys(values))

    @field_validator("budget", mode="before")
    @classmethod
    def _validate_strict_budget(cls, value: object) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("budget must be an integer.")
        return value

    @field_validator("address_line", mode="before")
    @classmethod
    def _validate_strict_address_line(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("address_line must be a string.")
        if "\x00" in value:
            raise ValueError("address_line cannot contain NUL characters.")
        return value

    @field_validator("lat", mode="before")
    @classmethod
    def _validate_strict_lat(cls, value: object) -> float | None:
        return _validate_strict_coord(value, field_name="lat", low=-90.0, high=90.0)

    @field_validator("lng", mode="before")
    @classmethod
    def _validate_strict_lng(cls, value: object) -> float | None:
        return _validate_strict_coord(value, field_name="lng", low=-180.0, high=180.0)
