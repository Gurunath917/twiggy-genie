from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import ColumnElement, exists, false, select

from app.models.catalog import Dish, DishAllergen
from app.models.enums import AllergenEnum, DietEnum, VegTypeEnum

_ALL_VEG_TYPES = frozenset(
    {VegTypeEnum.VEG, VegTypeEnum.EGG, VegTypeEnum.NONVEG}
)
_DIET_ALLOWED_VEG_TYPES: dict[DietEnum, frozenset[VegTypeEnum]] = {
    DietEnum.VEG: frozenset({VegTypeEnum.VEG}),
    DietEnum.JAIN: frozenset({VegTypeEnum.VEG}),
    DietEnum.EGG: frozenset({VegTypeEnum.VEG, VegTypeEnum.EGG}),
    DietEnum.NONVEG: _ALL_VEG_TYPES,
}


@dataclass(frozen=True)
class CompatibilityPolicy:
    """Resolved deterministic dietary and allergen compatibility policy for a single dish."""

    allowed_veg_types: frozenset[VegTypeEnum]
    require_jain_friendly: bool
    forbidden_allergens: frozenset[str]
    exclude_egg_veg_type: bool


@dataclass(frozen=True)
class DishViolation:
    """Structured deterministic dietary or allergen violation for a single dish."""

    code: str
    message: str
    details: dict[str, object]


def resolve_compatibility_policy(
    *,
    diet: DietEnum,
    profile_allergens: Iterable[str],
    veg_only: bool | None = None,
    jain_friendly: bool | None = None,
    extra_allergens: Iterable[str] | None = None,
) -> CompatibilityPolicy:
    """Resolve tighten-only dietary and allergen rules from profile plus optional filters.

    Explicit False flags add no extra restriction and never relax profile baselines.
    jain_friendly=True always implies vegetarian dishes.
    """
    allowed = _DIET_ALLOWED_VEG_TYPES[diet]
    require_jain = diet == DietEnum.JAIN

    if jain_friendly is True:
        require_jain = True
        allowed = allowed & frozenset({VegTypeEnum.VEG})
    elif veg_only is True:
        allowed = allowed & frozenset({VegTypeEnum.VEG})

    forbidden = frozenset(profile_allergens) | frozenset(extra_allergens or ())
    exclude_egg = AllergenEnum.EGG.value in forbidden
    if exclude_egg:
        allowed = allowed - frozenset({VegTypeEnum.EGG})

    return CompatibilityPolicy(
        allowed_veg_types=allowed,
        require_jain_friendly=require_jain,
        forbidden_allergens=forbidden,
        exclude_egg_veg_type=exclude_egg,
    )


def is_dish_compatible(
    dish_veg_type: VegTypeEnum,
    dish_jain_friendly: bool,
    dish_allergens: Iterable[str],
    policy: CompatibilityPolicy,
) -> bool:
    """Pure individual-dish compatibility check matching build_dish_compatibility_clauses()."""
    if dish_veg_type not in policy.allowed_veg_types:
        return False
    if policy.exclude_egg_veg_type and dish_veg_type == VegTypeEnum.EGG:
        return False
    if policy.require_jain_friendly and not dish_jain_friendly:
        return False
    if policy.forbidden_allergens and (
        policy.forbidden_allergens & frozenset(dish_allergens)
    ):
        return False
    return True


def build_dish_compatibility_clauses(
    policy: CompatibilityPolicy,
) -> list[ColumnElement[bool]]:
    """Build parameterized SQLAlchemy predicates equivalent to is_dish_compatible()."""
    if not policy.allowed_veg_types:
        return [false()]

    ordered_veg_types = sorted(policy.allowed_veg_types, key=lambda v: v.value)
    clauses: list[ColumnElement[bool]] = [Dish.veg_type.in_(ordered_veg_types)]

    if policy.exclude_egg_veg_type:
        clauses.append(Dish.veg_type != VegTypeEnum.EGG)

    if policy.require_jain_friendly:
        clauses.append(Dish.jain_friendly.is_(True))

    if policy.forbidden_allergens:
        has_forbidden_allergen = exists(
            select(1).where(
                DishAllergen.dish_id == Dish.id,
                DishAllergen.allergen_code.in_(sorted(policy.forbidden_allergens)),
            )
        )
        clauses.append(~has_forbidden_allergen)

    return clauses


def evaluate_dish_violations(
    *,
    dish_id: str,
    dish_veg_type: VegTypeEnum,
    dish_jain_friendly: bool,
    dish_allergens: Iterable[str],
    diet: DietEnum,
    user_allergens: Iterable[str],
) -> list[DishViolation]:
    """Return deterministically ordered dietary and allergen violations for one dish.

    Order:
    1. DIET_VIOLATION (when veg_type or Jain requirement is incompatible with diet)
    2. ALLERGEN_VIOLATION (with singular 'allergen' plus sorted complete 'allergens' list,
       applying the conservative egg-category exclusion even without an explicit tag)
    """
    policy = resolve_compatibility_policy(
        diet=diet,
        profile_allergens=user_allergens,
    )
    violations: list[DishViolation] = []

    diet_allowed = _DIET_ALLOWED_VEG_TYPES[diet]
    if dish_veg_type not in diet_allowed or (
        diet == DietEnum.JAIN and not dish_jain_friendly
    ):
        violations.append(
            DishViolation(
                code="DIET_VIOLATION",
                message=f"Dish {dish_id} is incompatible with diet '{diet.value}'.",
                details={
                    "dish": dish_id,
                    "veg_type": dish_veg_type.value,
                    "user_diet": diet.value,
                },
            )
        )

    matched_allergens = set(policy.forbidden_allergens & frozenset(dish_allergens))
    if policy.exclude_egg_veg_type and dish_veg_type == VegTypeEnum.EGG:
        matched_allergens.add(AllergenEnum.EGG.value)

    if matched_allergens:
        sorted_matched = sorted(matched_allergens)
        violations.append(
            DishViolation(
                code="ALLERGEN_VIOLATION",
                message=f"Dish {dish_id} contains forbidden allergen(s): {', '.join(sorted_matched)}.",
                details={
                    "dish": dish_id,
                    "allergen": sorted_matched[0],
                    "allergens": sorted_matched,
                },
            )
        )

    return violations
