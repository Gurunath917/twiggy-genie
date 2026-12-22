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
