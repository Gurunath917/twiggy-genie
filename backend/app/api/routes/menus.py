from fastapi import APIRouter, Depends, Path, Query, Request, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.errors import AppError
from app.core.logging import redact_sensitive_text
from app.db.session import get_db
from app.models.enums import AllergenEnum
from app.models.user import User
from app.schemas.menu import MenuQuery, MenuResponse
from app.schemas.profile import PG_INT32_MAX
from app.services.menu_service import get_restaurant_menu

router = APIRouter(tags=["menus"])

_ALLOWED_MENU_QUERY_PARAMS = frozenset(
    {
        "veg_only",
        "jain_friendly",
        "max_price",
        "price_below",
        "spice_min",
        "spice_max",
        "exclude_allergens",
        "max_eta_minutes",
    }
)
_MAX_EXCLUDE_ALLERGENS_RAW_LEN = 256


def _reject_unknown_query_params(request: Request, allowed: frozenset[str]) -> None:
    if set(request.query_params.keys()) - allowed:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Unsupported query parameter.",
            details={},
        )


def _raise_query_validation_error(exc: ValidationError) -> None:
    sanitized_errors = [
        {
            "loc": [str(part) for part in err.get("loc", ())],
            "msg": redact_sensitive_text(str(err.get("msg", "Invalid value."))),
            "type": str(err.get("type", "value_error")),
        }
        for err in exc.errors()
    ]
    raise AppError(
        status_code=422,
        code="VALIDATION",
        message="Request validation failed.",
        details={"errors": sanitized_errors},
    ) from exc


def _validate_strict_boolean_params(request: Request, names: tuple[str, ...]) -> None:
    for name in names:
        for raw_val in request.query_params.getlist(name):
            if raw_val.lower() not in {"true", "false"}:
                raise AppError(
                    status_code=422,
                    code="VALIDATION",
                    message=f"{name} must be 'true' or 'false'.",
                    details={"field": name},
                )


def _validate_strict_int_params(request: Request, names: tuple[str, ...]) -> None:
    for name in names:
        for raw_val in request.query_params.getlist(name):
            try:
                MenuQuery(**{name: raw_val})
            except ValidationError as exc:
                _raise_query_validation_error(exc)


def _parse_exclude_allergens_params(request: Request) -> list[AllergenEnum] | None:
    raw_values = request.query_params.getlist("exclude_allergens")
    if not raw_values:
        return None
    tokens: list[str] = []
    for raw_val in raw_values:
        if "\x00" in raw_val:
            raise AppError(
                status_code=422,
                code="VALIDATION",
                message="exclude_allergens cannot contain NUL characters.",
                details={"field": "exclude_allergens"},
            )
        if len(raw_val) > _MAX_EXCLUDE_ALLERGENS_RAW_LEN:
            raise AppError(
                status_code=422,
                code="VALIDATION",
                message=f"exclude_allergens must be at most {_MAX_EXCLUDE_ALLERGENS_RAW_LEN} characters.",
                details={"field": "exclude_allergens"},
            )
        if not raw_val.strip():
            raise AppError(
                status_code=422,
                code="VALIDATION",
                message="exclude_allergens cannot be blank.",
                details={"field": "exclude_allergens"},
            )
        for part in raw_val.split(","):
            normalized = part.strip().lower()
            if not normalized:
                raise AppError(
                    status_code=422,
                    code="VALIDATION",
                    message="exclude_allergens cannot contain empty tokens.",
                    details={"field": "exclude_allergens"},
                )
            tokens.append(normalized)
    try:
        validated = MenuQuery(exclude_allergens=tokens)
    except ValidationError as exc:
        _raise_query_validation_error(exc)
    return validated.exclude_allergens


@router.get(
    "/restaurants/{id}/menu",
    response_model=MenuResponse,
    status_code=status.HTTP_200_OK,
)
async def get_menu(
    request: Request,
    id: str = Path(..., description="Restaurant identifier (e.g., R001)."),
    veg_only: bool | None = Query(
        default=None,
        description="When true, restrict to vegetarian dishes (tighten-only).",
    ),
    jain_friendly: bool | None = Query(
        default=None,
        description="When true, restrict to vegetarian Jain-friendly dishes (tighten-only).",
    ),
    max_price: int | None = Query(
        default=None,
        ge=1,
        le=PG_INT32_MAX,
        description="Inclusive maximum dish price in whole rupees.",
    ),
    price_below: int | None = Query(
        default=None,
        ge=1,
        le=PG_INT32_MAX,
        description="Strict exclusive upper bound on dish price in whole rupees (dish.price < price_below).",
    ),
    max_eta_minutes: int | None = Query(
        default=None,
        ge=1,
        le=240,
        description="Inclusive maximum full delivery ETA in minutes (travel + dish prep_minutes).",
    ),
    spice_min: int | None = Query(
        default=None,
        ge=0,
        le=5,
        description="Inclusive minimum spice level (0 through 5).",
    ),
    spice_max: int | None = Query(
        default=None,
        ge=0,
        le=5,
        description="Inclusive maximum spice level (0 through 5).",
    ),
    exclude_allergens: str | None = Query(
        default=None,
        max_length=_MAX_EXCLUDE_ALLERGENS_RAW_LEN,
        description="Comma-separated allergen codes to exclude in addition to profile allergens (e.g., peanut,dairy). Repeated occurrences are unioned.",
    ),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> MenuResponse:
    """Return a restaurant's menu filtered with tighten-only authenticated profile guardrails."""
    _ = exclude_allergens  # Raw occurrences parsed from request.query_params.getlist below.
    _reject_unknown_query_params(request, _ALLOWED_MENU_QUERY_PARAMS)
    _validate_strict_boolean_params(request, ("veg_only", "jain_friendly"))
    _validate_strict_int_params(
        request, ("max_price", "price_below", "spice_min", "spice_max", "max_eta_minutes")
    )
    parsed_allergens = _parse_exclude_allergens_params(request)

    try:
        query = MenuQuery(
            veg_only=veg_only,
            jain_friendly=jain_friendly,
            max_price=max_price,
            price_below=price_below,
            spice_min=spice_min,
            spice_max=spice_max,
            exclude_allergens=parsed_allergens,
            max_eta_minutes=max_eta_minutes,
        )
    except ValidationError as exc:
        _raise_query_validation_error(exc)

    profile = current_user.profile
    if profile is None:
        raise RuntimeError("Authenticated user profile record is missing.")
    allergen_codes = {ua.allergen_code for ua in current_user.user_allergens}

    return await get_restaurant_menu(
        session,
        restaurant_id=id,
        profile=profile,
        allergen_codes=allergen_codes,
        params=query,
    )
