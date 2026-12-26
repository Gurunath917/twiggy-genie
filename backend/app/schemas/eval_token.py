from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import AllergenEnum, DietEnum
from app.schemas.auth import DatasetCity
from app.schemas.profile import PG_INT32_MAX

EvalDiet = Literal["veg", "jain", "eggetarian", "nonveg"]

_EVAL_DIET_MAP: dict[str, DietEnum] = {
    "veg": DietEnum.VEG,
    "jain": DietEnum.JAIN,
    "eggetarian": DietEnum.EGG,
    "nonveg": DietEnum.NONVEG,
}


class EvalTokenRequest(BaseModel):
    """POST /api/eval/token request payload matching the organizer contract."""

    model_config = ConfigDict(extra="forbid")

    diet: EvalDiet
    allergens: list[AllergenEnum] = Field(default_factory=list)
    city: DatasetCity
    budget: int | None = Field(default=None, gt=0, le=PG_INT32_MAX)

    @field_validator("diet", mode="before")
    @classmethod
    def _validate_strict_diet(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("diet must be one of: veg, jain, eggetarian, nonveg.")
        return value

    @field_validator("allergens", mode="before")
    @classmethod
    def _normalize_allergens(cls, value: object) -> object:
        if value is None:
            raise ValueError("allergens cannot be null.")
        if not isinstance(value, list):
            raise ValueError("allergens must be a list of allergen codes.")
        normalized: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Each allergen must be a string code.")
            cleaned = item.strip().lower()
            if not cleaned:
                raise ValueError("Allergen codes cannot be blank.")
            normalized.append(cleaned)
        return normalized

    @field_validator("allergens")
    @classmethod
    def _deduplicate_and_sort_allergens(
        cls, values: list[AllergenEnum]
    ) -> list[AllergenEnum]:
        return sorted(set(values), key=lambda a: a.value)

    @field_validator("city", mode="before")
    @classmethod
    def _validate_strict_city(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("city must be a supported city string.")
        return value

    @field_validator("budget", mode="before")
    @classmethod
    def _validate_strict_budget(cls, value: object) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("budget must be an integer.")
        return value

    def to_diet_enum(self) -> DietEnum:
        """Map organizer evaluation diet tokens to internal DietEnum values."""
        return _EVAL_DIET_MAP[self.diet]


class EvalTokenResponse(BaseModel):
    """POST /api/eval/token 200 response containing only the bearer JWT."""

    token: str
