from enum import StrEnum

import sqlalchemy as sa


class DietEnum(StrEnum):
    VEG = "veg"
    EGG = "egg"
    JAIN = "jain"
    NONVEG = "nonveg"


class VegTypeEnum(StrEnum):
    VEG = "veg"
    EGG = "egg"
    NONVEG = "nonveg"


class AllergenEnum(StrEnum):
    """Python-only vocabulary enum matching the allergens.code reference table."""

    DAIRY = "dairy"
    EGG = "egg"
    GLUTEN = "gluten"
    PEANUT = "peanut"
    SHELLFISH = "shellfish"
    SOY = "soy"
    TREE_NUT = "tree_nut"


class OrderStatusEnum(StrEnum):
    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    PREPARING = "PREPARING"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


class ConfirmationStatusEnum(StrEnum):
    PENDING = "PENDING"
    CONSUMED = "CONSUMED"
    EXPIRED = "EXPIRED"


class EtaSourceEnum(StrEnum):
    USER_COORDINATES = "user_coordinates"
    CITY_CENTROID = "city_centroid"


def _pg_enum(enum_cls: type[StrEnum], name: str) -> sa.Enum:
    return sa.Enum(
        enum_cls,
        name=name,
        values_callable=lambda obj: [member.value for member in obj],
        native_enum=True,
    )


DIET_PG_ENUM = _pg_enum(DietEnum, "diet_enum")
VEG_TYPE_PG_ENUM = _pg_enum(VegTypeEnum, "veg_type_enum")
ORDER_STATUS_PG_ENUM = _pg_enum(OrderStatusEnum, "order_status_enum")
CONFIRMATION_STATUS_PG_ENUM = _pg_enum(ConfirmationStatusEnum, "confirmation_status_enum")
ETA_SOURCE_PG_ENUM = _pg_enum(EtaSourceEnum, "eta_source_enum")
