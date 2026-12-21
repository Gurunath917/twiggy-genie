from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Double,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.enums import VEG_TYPE_PG_ENUM, VegTypeEnum

if TYPE_CHECKING:
    from app.models.user import Allergen


class Restaurant(Base):
    """Seeded restaurant catalog entry preserving dataset IDs (R001-R120)."""

    __tablename__ = "restaurants"
    __table_args__ = (
        CheckConstraint("price_band BETWEEN 1 AND 4", name="price_band_range"),
        Index("ix_restaurants_city", "city"),
        Index("ix_restaurants_is_open", "is_open"),
        Index("ix_restaurants_cuisine", "cuisine"),
        Index("ix_restaurants_city_open", "city", "is_open"),
    )

    id: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    city: Mapped[str] = mapped_column(String(64), nullable=False)
    cuisine: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    lat: Mapped[float] = mapped_column(Double, nullable=False)
    lng: Mapped[float] = mapped_column(Double, nullable=False)
    rating: Mapped[Decimal] = mapped_column(Numeric(2, 1), nullable=False)
    open_hours: Mapped[str] = mapped_column(String(32), nullable=False)
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False)
    price_band: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    seed_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)

    dishes: Mapped[list["Dish"]] = relationship(back_populates="restaurant")


class Dish(Base):
    """Seeded dish catalog entry preserving dataset IDs (D0001-D3000)."""

    __tablename__ = "dishes"
    __table_args__ = (
        CheckConstraint("spice_level BETWEEN 0 AND 5", name="spice_level_range"),
        CheckConstraint("price > 0", name="price_positive"),
        CheckConstraint("prep_minutes BETWEEN 10 AND 30", name="prep_minutes_range"),
        Index("ix_dishes_restaurant", "restaurant_id"),
        Index("ix_dishes_diet", "veg_type", "jain_friendly"),
        Index("ix_dishes_price", "price"),
        Index("ix_dishes_menu_filter", "restaurant_id", "veg_type"),
    )

    id: Mapped[str] = mapped_column(String(8), primary_key=True)
    restaurant_id: Mapped[str] = mapped_column(
        String(8), ForeignKey("restaurants.id"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    veg_type: Mapped[VegTypeEnum] = mapped_column(VEG_TYPE_PG_ENUM, nullable=False)
    jain_friendly: Mapped[bool] = mapped_column(Boolean, nullable=False)
    spice_level: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    prep_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    rating: Mapped[Decimal] = mapped_column(Numeric(2, 1), nullable=False)

    restaurant: Mapped["Restaurant"] = relationship(back_populates="dishes")
    dish_allergens: Mapped[list["DishAllergen"]] = relationship(back_populates="dish")


class DishAllergen(Base):
    """Join table linking a dish to its declared allergens."""

    __tablename__ = "dish_allergens"
    __table_args__ = (Index("ix_dish_allergens_allergen", "allergen_code"),)

    dish_id: Mapped[str] = mapped_column(
        String(8), ForeignKey("dishes.id"), primary_key=True
    )
    allergen_code: Mapped[str] = mapped_column(
        String(32), ForeignKey("allergens.code"), primary_key=True
    )

    dish: Mapped["Dish"] = relationship(back_populates="dish_allergens")
    allergen: Mapped["Allergen"] = relationship()
