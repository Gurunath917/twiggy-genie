from collections.abc import Sequence
import math

from app.core.errors import AppError
from app.models.enums import EtaSourceEnum

_EARTH_RADIUS_KM = 6371.0
_TRAVEL_SPEED_KMH = 20.0
_MIN_TRAVEL_MINUTES = 5


def _validate_coordinate(
    value: float | int, *, low: float, high: float, name: str
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number.") from exc
    if not math.isfinite(numeric) or numeric < low or numeric > high:
        raise ValueError(f"{name} must be finite and within [{low}, {high}].")
    return numeric


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in kilometers with safe intermediate clamping."""
    v_lat1 = _validate_coordinate(lat1, low=-90.0, high=90.0, name="lat1")
    v_lng1 = _validate_coordinate(lng1, low=-180.0, high=180.0, name="lng1")
    v_lat2 = _validate_coordinate(lat2, low=-90.0, high=90.0, name="lat2")
    v_lng2 = _validate_coordinate(lng2, low=-180.0, high=180.0, name="lng2")

    phi1 = math.radians(v_lat1)
    phi2 = math.radians(v_lat2)
    delta_phi = math.radians(v_lat2 - v_lat1)
    delta_lambda = math.radians(v_lng2 - v_lng1)

    sin_half_phi = math.sin(delta_phi / 2.0)
    sin_half_lambda = math.sin(delta_lambda / 2.0)
    a = sin_half_phi * sin_half_phi + (
        math.cos(phi1) * math.cos(phi2) * sin_half_lambda * sin_half_lambda
    )
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return _EARTH_RADIUS_KM * c


def compute_travel_eta_minutes(distance_km: float) -> int:
    """Compute travel ETA in minutes: max(5, ceil(distance_km / 20 * 60))."""
    if isinstance(distance_km, bool) or not isinstance(distance_km, (int, float)):
        raise ValueError("distance_km must be a non-negative finite number.")
    try:
        numeric = float(distance_km)
    except OverflowError as exc:
        raise ValueError("distance_km must be a non-negative finite number.") from exc
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError("distance_km must be a non-negative finite number.")
    return max(_MIN_TRAVEL_MINUTES, math.ceil(numeric / _TRAVEL_SPEED_KMH * 60.0))


def resolve_restaurant_eta(
    restaurant_lat: float,
    restaurant_lng: float,
    user_lat: float | None,
    user_lng: float | None,
    city_centroid: tuple[float, float] | None,
) -> tuple[int, EtaSourceEnum, bool]:
    """Resolve travel ETA (minutes, source, is_estimated) without prep time.

    Uses explicit 'is not None' checks so valid 0.0 coordinates are honored.
    """
    if (user_lat is None) != (user_lng is None):
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="User delivery coordinates must include both lat and lng.",
            details={},
        )

    if user_lat is not None and user_lng is not None:
        origin_lat, origin_lng = user_lat, user_lng
        source = EtaSourceEnum.USER_COORDINATES
        is_estimated = False
    elif city_centroid is not None:
        origin_lat, origin_lng = city_centroid
        source = EtaSourceEnum.CITY_CENTROID
        is_estimated = True
    else:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Cannot compute ETA without user coordinates or a city centroid.",
            details={},
        )

    try:
        dist_km = haversine_km(origin_lat, origin_lng, restaurant_lat, restaurant_lng)
        eta_minutes = compute_travel_eta_minutes(dist_km)
    except ValueError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Invalid coordinates for ETA calculation.",
            details={},
        ) from exc

    return eta_minutes, source, is_estimated


def compute_delivery_eta_minutes(
    travel_minutes: int,
    prep_minutes_list: Sequence[int | None],
) -> int:
    """Compute authoritative full delivery ETA: travel_minutes + max(prep_minutes).

    Single dish: travel_minutes + prep_minutes.
    Multiple dishes: travel_minutes + max(prep_minutes).
    Never treats missing (None) or invalid prep time as zero.
    """
    if isinstance(travel_minutes, bool) or not isinstance(travel_minutes, int) or travel_minutes < 0:
        raise ValueError("travel_minutes must be a non-negative integer.")
    if not prep_minutes_list:
        raise ValueError("prep_minutes_list must contain at least one dish prep time.")
    validated: list[int] = []
    for prep in prep_minutes_list:
        if prep is None or isinstance(prep, bool) or not isinstance(prep, int) or prep < 0:
            raise ValueError("Dish preparation time is missing or invalid.")
        validated.append(prep)
    return travel_minutes + max(validated)


def check_delivery_deadline(
    travel_minutes: int,
    prep_minutes_list: Sequence[int | None],
    max_eta_minutes: int,
) -> bool:
    """Return True iff full delivery ETA is known and <= max_eta_minutes."""
    if isinstance(max_eta_minutes, bool) or not isinstance(max_eta_minutes, int) or max_eta_minutes < 1:
        raise ValueError("max_eta_minutes must be a positive integer.")
    try:
        total = compute_delivery_eta_minutes(travel_minutes, prep_minutes_list)
    except ValueError:
        return False
    return total <= max_eta_minutes
