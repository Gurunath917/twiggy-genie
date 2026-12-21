import math
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import AllergenEnum, DietEnum

_USERNAME_RE = re.compile(r"^[a-z0-9_.-]{3,64}$")

DatasetCity = Literal[
    "Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune"
]


class RegisterRequest(BaseModel):
    """POST /api/auth/register request payload."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)
    diet: DietEnum
    allergens: list[AllergenEnum] = Field(default_factory=list)
    city: DatasetCity
    budget: int | None = Field(default=None, gt=0)
    address_line: str | None = Field(default=None, max_length=255)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)

    @field_validator("username")
    @classmethod
    def _normalize_username(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not _USERNAME_RE.match(normalized):
            raise ValueError(
                "Username must be 3-64 characters of lowercase letters, digits, '_', '.', or '-'."
            )
        return normalized

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Password cannot be blank.")
        return value

    @field_validator("address_line")
    @classmethod
    def _validate_address_line(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("address_line cannot contain NUL characters.")
        return value

    @field_validator("allergens")
    @classmethod
    def _deduplicate_allergens(cls, values: list[AllergenEnum]) -> list[AllergenEnum]:
        return list(dict.fromkeys(values))

    @model_validator(mode="after")
    def _validate_coords(self) -> "RegisterRequest":
        if (self.lat is None) != (self.lng is None):
            raise ValueError("lat and lng must both be provided or both omitted.")
        if self.lat is not None and not (
            math.isfinite(self.lat) and math.isfinite(self.lng or 0.0)
        ):
            raise ValueError("lat and lng must be finite numbers.")
        return self


class ProfileOut(BaseModel):
    """User profile representation in auth responses."""

    diet: DietEnum
    allergens: list[str]
    city: str
    budget: int | None
    lat: float | None
    lng: float | None


class UserOut(BaseModel):
    """Authenticated user representation."""

    id: UUID
    username: str
    profile: ProfileOut


class RegisterResponse(BaseModel):
    """POST /api/auth/register 201 response payload."""

    user: UserOut


class LoginRequest(BaseModel):
    """POST /api/auth/login request payload."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("username")
    @classmethod
    def _normalize_username(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("Username cannot be blank.")
        return normalized


class LoginResponse(BaseModel):
    """POST /api/auth/login 200 response payload."""

    token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
