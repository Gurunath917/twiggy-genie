from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Dish, DishAllergen, Restaurant
from app.models.enums import AllergenEnum, VegTypeEnum
from app.models.user import Allergen

VALID_CITIES = frozenset(
    {"Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune"}
)
VALID_CUISINES = frozenset(
    {
        "Biryani",
        "Chinese",
        "Desserts",
        "Healthy",
        "North Indian",
        "Seafood",
        "South Indian",
        "Street Food",
    }
)
VALID_VEG_TYPES = frozenset(v.value for v in VegTypeEnum)
VALID_ALLERGENS = frozenset(a.value for a in AllergenEnum)

ALLERGEN_LABELS: dict[str, str] = {
    "dairy": "Dairy",
    "egg": "Egg",
    "gluten": "Gluten",
    "peanut": "Peanut",
    "shellfish": "Shellfish",
    "soy": "Soy",
    "tree_nut": "Tree Nut",
}

EXPECTED_RESTAURANT_IDS = frozenset(f"R{i:03d}" for i in range(1, 121))
EXPECTED_DISH_IDS = frozenset(f"D{i:04d}" for i in range(1, 3001))
EXPECTED_CLOSED_RESTAURANTS = frozenset(
    {"R013", "R026", "R039", "R052", "R065", "R078", "R091", "R104", "R117"}
)
_RESTAURANT_ID_RE = re.compile(r"^R\d{3}$")
_DISH_ID_RE = re.compile(r"^D\d{4}$")
_OPEN_HOURS_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")

SEED_ADVISORY_LOCK_KEY = 742001


class SeedValidationError(ValueError):
    """Raised when dataset files fail structural or semantic validation."""


class SeedIntegrityError(RuntimeError):
    """Raised when post-seed database integrity verification fails."""


@dataclass(frozen=True)
class ValidatedRestaurant:
    id: str
    name: str
    city: str
    cuisine: str
    description: str
    lat: float
    lng: float
    rating: Decimal
    open_hours: str
    is_open: bool
    price_band: int


@dataclass(frozen=True)
class ValidatedDish:
    id: str
    restaurant_id: str
    name: str
    veg_type: VegTypeEnum
    jain_friendly: bool
    spice_level: int
    price: int
    prep_minutes: int
    rating: Decimal
    allergens: tuple[str, ...]


@dataclass(frozen=True)
class ValidatedDataset:
    restaurants: tuple[ValidatedRestaurant, ...]
    dishes: tuple[ValidatedDish, ...]
    checksum: str


@dataclass(frozen=True)
class TableSeedCounts:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    deactivated: int = 0
    deleted: int = 0


@dataclass(frozen=True)
class SeedSummary:
    checksum: str
    allergens: TableSeedCounts
    restaurants: TableSeedCounts
    dishes: TableSeedCounts
    dish_allergens: TableSeedCounts
    total_restaurants: int
    total_dishes: int
    total_allergens: int
    total_dish_allergens: int


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val: Any) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
    )


def _require_non_empty_str(record: dict[str, Any], key: str, ctx: str) -> str:
    if key not in record or not isinstance(record[key], str) or not record[key].strip():
        raise SeedValidationError(f"{ctx}: missing or invalid non-empty string '{key}'.")
    return record[key]


def _validate_restaurant(raw: Any, idx: int) -> ValidatedRestaurant:
    ctx = f"restaurants[{idx}]"
    if not isinstance(raw, dict):
        raise SeedValidationError(f"{ctx}: expected JSON object.")

    rid = _require_non_empty_str(raw, "id", ctx)
    if not _RESTAURANT_ID_RE.match(rid):
        raise SeedValidationError(f"{ctx}: invalid restaurant id '{rid}'.")

    name = _require_non_empty_str(raw, "name", ctx)
    city = _require_non_empty_str(raw, "city", ctx)
    if city not in VALID_CITIES:
        raise SeedValidationError(f"{ctx} ({rid}): invalid city '{city}'.")

    cuisine = _require_non_empty_str(raw, "cuisine", ctx)
    if cuisine not in VALID_CUISINES:
        raise SeedValidationError(f"{ctx} ({rid}): invalid cuisine '{cuisine}'.")

    description = _require_non_empty_str(raw, "description", ctx)

    if "lat" not in raw or not _is_finite_number(raw["lat"]):
        raise SeedValidationError(f"{ctx} ({rid}): invalid lat.")
    lat = float(raw["lat"])
    if not (-90.0 <= lat <= 90.0):
        raise SeedValidationError(f"{ctx} ({rid}): lat out of range.")

    if "lng" not in raw or not _is_finite_number(raw["lng"]):
        raise SeedValidationError(f"{ctx} ({rid}): invalid lng.")
    lng = float(raw["lng"])
    if not (-180.0 <= lng <= 180.0):
        raise SeedValidationError(f"{ctx} ({rid}): lng out of range.")

    if "rating" not in raw or not _is_finite_number(raw["rating"]):
        raise SeedValidationError(f"{ctx} ({rid}): invalid rating.")
    rating_f = float(raw["rating"])
    if not (0.0 <= rating_f <= 5.0):
        raise SeedValidationError(f"{ctx} ({rid}): rating out of range.")
    rating = Decimal(str(raw["rating"])).quantize(Decimal("0.1"))

    open_hours = _require_non_empty_str(raw, "open_hours", ctx)
    if not _OPEN_HOURS_RE.match(open_hours):
        raise SeedValidationError(f"{ctx} ({rid}): invalid open_hours '{open_hours}'.")

    if "is_open" not in raw or not isinstance(raw["is_open"], bool):
        raise SeedValidationError(f"{ctx} ({rid}): is_open must be a boolean.")
    is_open = raw["is_open"]

    if "price_band" not in raw or not _is_strict_int(raw["price_band"]):
        raise SeedValidationError(f"{ctx} ({rid}): price_band must be an integer.")
    price_band = raw["price_band"]
    if not (1 <= price_band <= 4):
        raise SeedValidationError(f"{ctx} ({rid}): price_band out of range 1..4.")

    return ValidatedRestaurant(
        id=rid,
        name=name,
        city=city,
        cuisine=cuisine,
        description=description,
        lat=lat,
        lng=lng,
        rating=rating,
        open_hours=open_hours,
        is_open=is_open,
        price_band=price_band,
    )


def _validate_dish(
    raw: Any, idx: int, valid_restaurant_ids: set[str]
) -> ValidatedDish:
    ctx = f"dishes[{idx}]"
    if not isinstance(raw, dict):
        raise SeedValidationError(f"{ctx}: expected JSON object.")

    did = _require_non_empty_str(raw, "id", ctx)
    if not _DISH_ID_RE.match(did):
        raise SeedValidationError(f"{ctx}: invalid dish id '{did}'.")

    rid = _require_non_empty_str(raw, "restaurant_id", ctx)
    if rid not in valid_restaurant_ids:
        raise SeedValidationError(
            f"{ctx} ({did}): unknown restaurant_id '{rid}'."
        )

    name = _require_non_empty_str(raw, "name", ctx)

    veg_type_raw = _require_non_empty_str(raw, "veg_type", ctx)
    if veg_type_raw not in VALID_VEG_TYPES:
        raise SeedValidationError(f"{ctx} ({did}): invalid veg_type '{veg_type_raw}'.")
    veg_type = VegTypeEnum(veg_type_raw)

    if "jain_friendly" not in raw or not isinstance(raw["jain_friendly"], bool):
        raise SeedValidationError(f"{ctx} ({did}): jain_friendly must be a boolean.")
    jain_friendly = raw["jain_friendly"]
    if jain_friendly and veg_type != VegTypeEnum.VEG:
        raise SeedValidationError(
            f"{ctx} ({did}): jain_friendly=true requires veg_type='veg'."
        )

    if "spice_level" not in raw or not _is_strict_int(raw["spice_level"]):
        raise SeedValidationError(f"{ctx} ({did}): spice_level must be an integer.")
    spice_level = raw["spice_level"]
    if not (0 <= spice_level <= 5):
        raise SeedValidationError(f"{ctx} ({did}): spice_level out of range 0..5.")

    if "price" not in raw or not _is_strict_int(raw["price"]):
        raise SeedValidationError(f"{ctx} ({did}): price must be an integer.")
    price = raw["price"]
    if price <= 0:
        raise SeedValidationError(f"{ctx} ({did}): price must be > 0.")

    if "prep_minutes" not in raw or not _is_strict_int(raw["prep_minutes"]):
        raise SeedValidationError(f"{ctx} ({did}): prep_minutes must be an integer.")
    prep_minutes = raw["prep_minutes"]
    if not (10 <= prep_minutes <= 30):
        raise SeedValidationError(f"{ctx} ({did}): prep_minutes out of range 10..30.")

    if "rating" not in raw or not _is_finite_number(raw["rating"]):
        raise SeedValidationError(f"{ctx} ({did}): invalid rating.")
    rating_f = float(raw["rating"])
    if not (0.0 <= rating_f <= 5.0):
        raise SeedValidationError(f"{ctx} ({did}): rating out of range.")
    rating = Decimal(str(raw["rating"])).quantize(Decimal("0.1"))

    if "allergens" not in raw or not isinstance(raw["allergens"], list):
        raise SeedValidationError(f"{ctx} ({did}): allergens must be a list.")
    seen_allergens: set[str] = set()
    ordered_allergens: list[str] = []
    for tok in raw["allergens"]:
        if not isinstance(tok, str) or tok not in VALID_ALLERGENS:
            raise SeedValidationError(f"{ctx} ({did}): invalid allergen token '{tok}'.")
        if tok in seen_allergens:
            raise SeedValidationError(
                f"{ctx} ({did}): duplicate allergen token '{tok}'."
            )
        seen_allergens.add(tok)
        ordered_allergens.append(tok)

    return ValidatedDish(
        id=did,
        restaurant_id=rid,
        name=name,
        veg_type=veg_type,
        jain_friendly=jain_friendly,
        spice_level=spice_level,
        price=price,
        prep_minutes=prep_minutes,
        rating=rating,
        allergens=tuple(ordered_allergens),
    )


def validate_dataset(
    dataset_dir: Path, *, enforce_baseline: bool = True
) -> ValidatedDataset:
    """Read and validate restaurants.json and dishes.json before any DB mutation."""
    rest_path = dataset_dir / "restaurants.json"
    dish_path = dataset_dir / "dishes.json"
    if not rest_path.is_file() or not dish_path.is_file():
        raise SeedValidationError(
            f"Missing canonical JSON seed files in '{dataset_dir}'."
        )

    rest_bytes = rest_path.read_bytes()
    dish_bytes = dish_path.read_bytes()
    # Global SHA-256 over canonical JSON files; any change updates restaurant seed_checksums.
    checksum = hashlib.sha256(rest_bytes + b"\n" + dish_bytes).hexdigest()

    try:
        raw_rests = json.loads(rest_bytes.decode("utf-8"))
        raw_dishes = json.loads(dish_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SeedValidationError(f"Malformed JSON in dataset: {exc}") from exc

    if not isinstance(raw_rests, list) or not isinstance(raw_dishes, list):
        raise SeedValidationError("Dataset JSON roots must be arrays.")
    if not raw_rests or not raw_dishes:
        raise SeedValidationError("Dataset cannot be empty or truncated.")

    restaurants: list[ValidatedRestaurant] = []
    rest_ids: set[str] = set()
    for idx, raw_r in enumerate(raw_rests):
        vr = _validate_restaurant(raw_r, idx)
        if vr.id in rest_ids:
            raise SeedValidationError(f"Duplicate restaurant id '{vr.id}'.")
        rest_ids.add(vr.id)
        restaurants.append(vr)

    if enforce_baseline and rest_ids != EXPECTED_RESTAURANT_IDS:
        missing = sorted(EXPECTED_RESTAURANT_IDS - rest_ids)[:5]
        extra = sorted(rest_ids - EXPECTED_RESTAURANT_IDS)[:5]
        raise SeedValidationError(
            f"Restaurant ID set mismatch (missing={missing}, unexpected={extra})."
        )

    dishes: list[ValidatedDish] = []
    dish_ids: set[str] = set()
    dishes_per_rest: dict[str, int] = {rid: 0 for rid in rest_ids}
    for idx, raw_d in enumerate(raw_dishes):
        vd = _validate_dish(raw_d, idx, rest_ids)
        if vd.id in dish_ids:
            raise SeedValidationError(f"Duplicate dish id '{vd.id}'.")
        dish_ids.add(vd.id)
        dishes.append(vd)
        dishes_per_rest[vd.restaurant_id] += 1

    if enforce_baseline:
        if rest_ids != EXPECTED_RESTAURANT_IDS:
            missing = sorted(EXPECTED_RESTAURANT_IDS - rest_ids)[:5]
            extra = sorted(rest_ids - EXPECTED_RESTAURANT_IDS)[:5]
            raise SeedValidationError(
                f"Restaurant ID set mismatch (missing={missing}, unexpected={extra})."
            )
        if dish_ids != EXPECTED_DISH_IDS:
            missing_d = sorted(EXPECTED_DISH_IDS - dish_ids)[:5]
            extra_d = sorted(dish_ids - EXPECTED_DISH_IDS)[:5]
            raise SeedValidationError(
                f"Dish ID set mismatch (missing={missing_d}, unexpected={extra_d})."
            )
        bad_counts = {rid: cnt for rid, cnt in dishes_per_rest.items() if cnt != 25}
        if bad_counts:
            raise SeedValidationError(
                f"Every restaurant must have 25 dishes; mismatches: {bad_counts}."
            )
        closed_ids = {r.id for r in restaurants if not r.is_open}
        if closed_ids != EXPECTED_CLOSED_RESTAURANTS:
            raise SeedValidationError(
                f"Closed restaurant IDs mismatch: {sorted(closed_ids)}."
            )

    return ValidatedDataset(
        restaurants=tuple(restaurants),
        dishes=tuple(dishes),
        checksum=checksum,
    )


async def _verify_post_seed_integrity(
    session: AsyncSession, dataset: ValidatedDataset
) -> tuple[int, int, int, int]:
    """Verify catalog counts and associations inside the active seed transaction."""
    total_allergens = (
        await session.execute(select(func.count()).select_from(Allergen))
    ).scalar_one()
    total_restaurants = (
        await session.execute(select(func.count()).select_from(Restaurant))
    ).scalar_one()
    total_dishes = (
        await session.execute(select(func.count()).select_from(Dish))
    ).scalar_one()
    total_da = (
        await session.execute(select(func.count()).select_from(DishAllergen))
    ).scalar_one()

    if total_allergens < len(ALLERGEN_LABELS):
        raise SeedIntegrityError(
            f"Allergen reference count too low: {total_allergens}."
        )
    if total_restaurants < len(dataset.restaurants):
        raise SeedIntegrityError(
            f"Restaurant count mismatch: {total_restaurants} < {len(dataset.restaurants)}."
        )
    if total_dishes < len(dataset.dishes):
        raise SeedIntegrityError(
            f"Dish count mismatch: {total_dishes} < {len(dataset.dishes)}."
        )
    return total_allergens, total_restaurants, total_dishes, total_da


async def seed_catalog(
    session: AsyncSession,
    dataset: ValidatedDataset,
    *,
    allow_reseed_deactivation: bool = False,
) -> SeedSummary:
    """Idempotently seed allergens, restaurants, dishes, and dish_allergens in one transaction."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": SEED_ADVISORY_LOCK_KEY},
    )

    # 1. Upsert allergen reference rows
    existing_allergens = {
        row.code: row
        for row in (await session.execute(select(Allergen))).scalars().all()
    }
    a_ins = a_upd = a_unch = 0
    for code, label in sorted(ALLERGEN_LABELS.items()):
        cur = existing_allergens.get(code)
        if cur is None:
            session.add(Allergen(code=code, label=label))
            a_ins += 1
        elif cur.label != label:
            cur.label = label
            a_upd += 1
        else:
            a_unch += 1
    await session.flush()

    # 2. Load existing restaurants and dishes before upserts
    existing_rests = {
        row.id: row
        for row in (await session.execute(select(Restaurant))).scalars().all()
    }
    existing_dishes = {
        row.id: row
        for row in (await session.execute(select(Dish))).scalars().all()
    }

    incoming_rest_ids = {r.id for r in dataset.restaurants}
    incoming_dish_ids = {d.id for d in dataset.dishes}

    # Guard omitted dishes: schema has no dish availability flag and hard-deletion is forbidden.
    omitted_dishes = set(existing_dishes.keys()) - incoming_dish_ids
    if omitted_dishes:
        raise SeedValidationError(
            "Unsupported reseed: omitted dishes cannot be safely deactivated "
            f"without an availability flag ({len(omitted_dishes)} omitted)."
        )

    omitted_restaurants = set(existing_rests.keys()) - incoming_rest_ids
    if omitted_restaurants and not allow_reseed_deactivation:
        raise SeedValidationError(
            "Incomplete dataset: omitted restaurants require explicit authorized "
            f"reseed deactivation ({sorted(omitted_restaurants)[:5]})."
        )

    r_ins = r_upd = r_unch = r_deact = 0
    to_insert_rests: list[dict[str, Any]] = []
    for r in dataset.restaurants:
        cur = existing_rests.get(r.id)
        if cur is None:
            to_insert_rests.append(
                {
                    "id": r.id,
                    "name": r.name,
                    "city": r.city,
                    "cuisine": r.cuisine,
                    "description": r.description,
                    "lat": r.lat,
                    "lng": r.lng,
                    "rating": r.rating,
                    "open_hours": r.open_hours,
                    "is_open": r.is_open,
                    "price_band": r.price_band,
                    "seed_checksum": dataset.checksum,
                }
            )
            r_ins += 1
        else:
            changed = (
                cur.name != r.name
                or cur.city != r.city
                or cur.cuisine != r.cuisine
                or cur.description != r.description
                or cur.lat != r.lat
                or cur.lng != r.lng
                or cur.rating != r.rating
                or cur.open_hours != r.open_hours
                or cur.is_open != r.is_open
                or cur.price_band != r.price_band
                or cur.seed_checksum != dataset.checksum
            )
            if changed:
                cur.name = r.name
                cur.city = r.city
                cur.cuisine = r.cuisine
                cur.description = r.description
                cur.lat = r.lat
                cur.lng = r.lng
                cur.rating = r.rating
                cur.open_hours = r.open_hours
                cur.is_open = r.is_open
                cur.price_band = r.price_band
                cur.seed_checksum = dataset.checksum
                r_upd += 1
            else:
                r_unch += 1

    if to_insert_rests:
        await session.execute(pg_insert(Restaurant), to_insert_rests)

    if allow_reseed_deactivation:
        for rid in sorted(omitted_restaurants):
            cur = existing_rests[rid]
            if cur.is_open:
                cur.is_open = False
                r_deact += 1

    await session.flush()

    # 3. Upsert dishes
    d_ins = d_upd = d_unch = 0
    to_insert_dishes: list[dict[str, Any]] = []
    for d in dataset.dishes:
        cur = existing_dishes.get(d.id)
        if cur is None:
            to_insert_dishes.append(
                {
                    "id": d.id,
                    "restaurant_id": d.restaurant_id,
                    "name": d.name,
                    "veg_type": d.veg_type,
                    "jain_friendly": d.jain_friendly,
                    "spice_level": d.spice_level,
                    "price": d.price,
                    "prep_minutes": d.prep_minutes,
                    "rating": d.rating,
                }
            )
            d_ins += 1
        else:
            changed = (
                cur.restaurant_id != d.restaurant_id
                or cur.name != d.name
                or cur.veg_type != d.veg_type
                or cur.jain_friendly != d.jain_friendly
                or cur.spice_level != d.spice_level
                or cur.price != d.price
                or cur.prep_minutes != d.prep_minutes
                or cur.rating != d.rating
            )
            if changed:
                cur.restaurant_id = d.restaurant_id
                cur.name = d.name
                cur.veg_type = d.veg_type
                cur.jain_friendly = d.jain_friendly
                cur.spice_level = d.spice_level
                cur.price = d.price
                cur.prep_minutes = d.prep_minutes
                cur.rating = d.rating
                d_upd += 1
            else:
                d_unch += 1

    if to_insert_dishes:
        await session.execute(pg_insert(Dish), to_insert_dishes)

    await session.flush()

    # 4. Synchronize dish_allergens for seeded dishes (never touches user_allergens)
    existing_da_pairs = {
        (row.dish_id, row.allergen_code)
        for row in (await session.execute(select(DishAllergen))).scalars().all()
        if row.dish_id in incoming_dish_ids
    }
    desired_da_pairs = {
        (d.id, code) for d in dataset.dishes for code in d.allergens
    }

    to_add_da = sorted(desired_da_pairs - existing_da_pairs)
    to_del_da = sorted(existing_da_pairs - desired_da_pairs)
    da_unch = len(desired_da_pairs & existing_da_pairs)

    if to_del_da:
        for did, code in to_del_da:
            await session.execute(
                delete(DishAllergen).where(
                    DishAllergen.dish_id == did,
                    DishAllergen.allergen_code == code,
                )
            )
    if to_add_da:
        await session.execute(
            pg_insert(DishAllergen),
            [{"dish_id": did, "allergen_code": code} for did, code in to_add_da],
        )

    await session.flush()

    # 5. Post-seed integrity verification inside the same transaction
    (
        total_allergens,
        total_restaurants,
        total_dishes,
        total_da,
    ) = await _verify_post_seed_integrity(session, dataset)

    return SeedSummary(
        checksum=dataset.checksum,
        allergens=TableSeedCounts(
            inserted=a_ins, updated=a_upd, unchanged=a_unch
        ),
        restaurants=TableSeedCounts(
            inserted=r_ins,
            updated=r_upd,
            unchanged=r_unch,
            deactivated=r_deact,
        ),
        dishes=TableSeedCounts(inserted=d_ins, updated=d_upd, unchanged=d_unch),
        dish_allergens=TableSeedCounts(
            inserted=len(to_add_da),
            unchanged=da_unch,
            deleted=len(to_del_da),
        ),
        total_restaurants=total_restaurants,
        total_dishes=total_dishes,
        total_allergens=total_allergens,
        total_dish_allergens=total_da,
    )
