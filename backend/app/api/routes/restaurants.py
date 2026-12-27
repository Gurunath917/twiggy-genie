from fastapi import APIRouter, Depends, Path, Query, Request, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.errors import AppError
from app.core.logging import redact_sensitive_text
from app.db.session import get_db
from app.models.enums import AllergenEnum
from app.models.user import User
from app.schemas.profile import PG_INT32_MAX
from app.schemas.restaurant import (
    RestaurantDetailOut,
    RestaurantListResponse,
    RestaurantQuery,
)
from app.services.restaurant_service import get_restaurant_by_id, search_restaurants

router = APIRouter(tags=["restaurants"])

_ALLOWED_LIST_QUERY_PARAMS = frozenset(
    {
        "city",
        "cuisine",
        "name_query",
        "open_only",
        "veg_safe",
        "max_price_band",
        "min_rating",
        "max_eta_minutes",
        "max_price",
        "price_below",
        "spice_min",
        "spice_max",
        "veg_only",
        "jain_friendly",
        "exclude_allergens",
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


def _validate_strict_price_band_params(request: Request) -> None:
    for raw_val in request.query_params.getlist("max_price_band"):
        try:
            RestaurantQuery(max_price_band=raw_val)
        except ValidationError as exc:
            _raise_query_validation_error(exc)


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


def _parse_restaurant_allergens(request: Request) -> list[AllergenEnum] | None:
    raw_values = request.query_params.getlist("exclude_allergens")
    if not raw_values:
        return None
    tokens: list[str] = []
    for raw_val in raw_values:
        if "\x00" in raw_val or len(raw_val) > _MAX_EXCLUDE_ALLERGENS_RAW_LEN or not raw_val.strip():
            raise AppError(422, "VALIDATION", "Invalid exclude_allergens parameter.", {"field": "exclude_allergens"})
        for part in raw_val.split(","):
            norm = part.strip().lower()
            if not norm:
                raise AppError(422, "VALIDATION", "exclude_allergens cannot contain empty tokens.", {"field": "exclude_allergens"})
            tokens.append(norm)
    try:
        return RestaurantQuery(exclude_allergens=tokens).exclude_allergens
    except ValidationError as exc:
        _raise_query_validation_error(exc)
        raise


def _validate_strict_opt_int_params(request: Request, names: tuple[str, ...]) -> None:
    for name in names:
        for raw_val in request.query_params.getlist(name):
            try:
                RestaurantQuery(**{name: raw_val})
            except ValidationError as exc:
                _raise_query_validation_error(exc)


@router.get(
    "/restaurants",
    response_model=RestaurantListResponse,
    status_code=status.HTTP_200_OK,
)
async def list_restaurants(
    request: Request,
    city: str | None = Query(
        default=None,
        description="City filter (defaults to the authenticated user's profile city).",
    ),
    cuisine: str | None = Query(
        default=None,
        description="Cuisine filter.",
    ),
    name_query: str | None = Query(
        default=None,
        max_length=100,
        description="Case-insensitive partial restaurant name search.",
    ),
    open_only: bool = Query(
        default=True,
        description="Filter to restaurants currently open in Asia/Kolkata (IST).",
    ),
    veg_safe: bool | None = Query(
        default=None,
        description="When true, require at least one compatible vegetarian dish (and Jain-friendly for Jain profiles).",
    ),
    max_price_band: int | None = Query(
        default=None,
        ge=1,
        le=4,
        description="Maximum restaurant price band (1 through 4).",
    ),
    min_rating: float | None = Query(
        default=None,
        ge=0.0,
        le=5.0,
        description="Minimum restaurant rating (0 through 5).",
    ),
    max_eta_minutes: int | None = Query(
        default=None,
        ge=1,
        le=240,
        description="Maximum full delivery ETA in minutes (travel + qualifying dish prep_minutes).",
    ),
    max_price: int | None = Query(
        default=None,
        ge=1,
        le=PG_INT32_MAX,
        description="Inclusive maximum qualifying dish price in whole rupees.",
    ),
    price_below: int | None = Query(
        default=None,
        ge=1,
        le=PG_INT32_MAX,
        description="Strict exclusive upper bound on qualifying dish price (dish.price < price_below).",
    ),
    spice_min: int | None = Query(
        default=None,
        ge=0,
        le=5,
        description="Inclusive minimum spice level (0 through 5) on qualifying dish.",
    ),
    spice_max: int | None = Query(
        default=None,
        ge=0,
        le=5,
        description="Inclusive maximum spice level (0 through 5) on qualifying dish.",
    ),
    veg_only: bool | None = Query(
        default=None,
        description="When true, require qualifying dish to be vegetarian (tighten-only).",
    ),
    jain_friendly: bool | None = Query(
        default=None,
        description="When true, require qualifying dish to be Jain-friendly (tighten-only).",
    ),
    exclude_allergens: str | None = Query(
        default=None,
        max_length=_MAX_EXCLUDE_ALLERGENS_RAW_LEN,
        description="Comma-separated allergen codes to exclude on qualifying dish in addition to profile allergens.",
    ),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> RestaurantListResponse:
    """Discover restaurants using the authenticated user's profile, IST availability, travel ETA, and single-dish qualification."""
    _ = exclude_allergens
    _reject_unknown_query_params(request, _ALLOWED_LIST_QUERY_PARAMS)
    _validate_strict_boolean_params(request, ("open_only", "veg_safe", "veg_only", "jain_friendly"))
    _validate_strict_price_band_params(request)
    _validate_strict_opt_int_params(
        request, ("max_eta_minutes", "max_price", "price_below", "spice_min", "spice_max")
    )
    parsed_allergens = _parse_restaurant_allergens(request)

    try:
        query = RestaurantQuery(
            city=city,
            cuisine=cuisine,
            name_query=name_query,
            open_only=open_only,
            veg_safe=veg_safe,
            max_price_band=max_price_band,
            min_rating=min_rating,
            max_eta_minutes=max_eta_minutes,
            max_price=max_price,
            price_below=price_below,
            spice_min=spice_min,
            spice_max=spice_max,
            veg_only=veg_only,
            jain_friendly=jain_friendly,
            exclude_allergens=parsed_allergens,
        )
    except ValidationError as exc:
        _raise_query_validation_error(exc)

    profile = current_user.profile
    if profile is None:
        raise RuntimeError("Authenticated user profile record is missing.")
    allergen_codes = {ua.allergen_code for ua in current_user.user_allergens}

    results = await search_restaurants(
        session,
        profile=profile,
        allergen_codes=allergen_codes,
        city=query.city,
        cuisine=query.cuisine,
        name_query=query.name_query,
        open_only=query.open_only,
        veg_safe=query.veg_safe,
        max_price_band=query.max_price_band,
        min_rating=query.min_rating,
        max_eta_minutes=query.max_eta_minutes,
        max_price=query.max_price,
        price_below=query.price_below,
        spice_min=query.spice_min,
        spice_max=query.spice_max,
        veg_only=query.veg_only,
        jain_friendly=query.jain_friendly,
        exclude_allergens=query.exclude_allergens,
    )
    return RestaurantListResponse(
        restaurants=[item.to_rest_out() for item in results]
    )


@router.get(
    "/restaurants/{id}",
    response_model=RestaurantDetailOut,
    status_code=status.HTTP_200_OK,
)
async def get_restaurant_detail(
    request: Request,
    id: str = Path(..., description="Restaurant identifier (e.g., R001)."),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> RestaurantDetailOut:
    """Retrieve a single restaurant (including closed or out-of-hours ones) with effective IST availability and ETA."""
    _reject_unknown_query_params(request, frozenset())

    profile = current_user.profile
    if profile is None:
        raise RuntimeError("Authenticated user profile record is missing.")

    result = await get_restaurant_by_id(
        session,
        restaurant_id=id,
        profile=profile,
    )
    return result.to_detail_out()
