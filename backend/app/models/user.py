from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.enums import DIET_PG_ENUM, DietEnum

if TYPE_CHECKING:
    from app.models.cart import Cart
    from app.models.chat import ChatMessage
    from app.models.order import Order, OrderConfirmation


class Allergen(Base):
    """Reference table for the fixed 7-token allergen vocabulary."""

    __tablename__ = "allergens"

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    label: Mapped[str] = mapped_column(String(64), nullable=False)


class User(Base):
    """Authenticated user account."""

    __tablename__ = "users"
    __table_args__ = (
        Index("uq_users_username_lower", func.lower(text("username")), unique=True),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, server_default="user")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    profile: Mapped["UserProfile | None"] = relationship(
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    user_allergens: Mapped[list["UserAllergen"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    carts: Mapped[list["Cart"]] = relationship(back_populates="user")
    confirmations: Mapped[list["OrderConfirmation"]] = relationship(
        back_populates="user"
    )
    orders: Mapped[list["Order"]] = relationship(back_populates="user")
    chat_messages: Mapped[list["ChatMessage"]] = relationship(back_populates="user")


class UserProfile(Base):
    """Dietary, allergen-city, budget, and delivery profile for a user."""

    __tablename__ = "user_profiles"
    __table_args__ = (
        CheckConstraint(
            "budget_max IS NULL OR budget_max > 0", name="budget_max_positive"
        ),
    )

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    diet: Mapped[DietEnum] = mapped_column(
        DIET_PG_ENUM, nullable=False, server_default=DietEnum.NONVEG.value
    )
    city: Mapped[str] = mapped_column(String(64), nullable=False)
    budget_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    address_line: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lat: Mapped[float | None] = mapped_column(Double, nullable=True)
    lng: Mapped[float | None] = mapped_column(Double, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    user: Mapped["User"] = relationship(back_populates="profile")


class UserAllergen(Base):
    """Join table linking a user to their declared allergens."""

    __tablename__ = "user_allergens"

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    allergen_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("allergens.code"),
        primary_key=True,
    )

    user: Mapped["User"] = relationship(back_populates="user_allergens")
    allergen: Mapped["Allergen"] = relationship()
