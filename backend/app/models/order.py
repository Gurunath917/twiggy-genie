from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.enums import (
    CONFIRMATION_STATUS_PG_ENUM,
    ETA_SOURCE_PG_ENUM,
    ORDER_STATUS_PG_ENUM,
    ConfirmationStatusEnum,
    EtaSourceEnum,
    OrderStatusEnum,
)

if TYPE_CHECKING:
    from app.models.cart import Cart
    from app.models.catalog import Dish, Restaurant
    from app.models.user import User


class OrderConfirmation(Base):
    """Single-use preview and consent record minted by preview_order."""

    __tablename__ = "order_confirmations"
    __table_args__ = (
        CheckConstraint("total_amount >= 0", name="total_amount_non_negative"),
        CheckConstraint(
            "requires_second_confirmation = (total_amount > 2000)",
            name="second_confirmation_threshold",
        ),
        CheckConstraint(
            "second_consented_at IS NULL OR "
            "(requires_second_confirmation AND first_consented_at IS NOT NULL "
            "AND second_consented_at >= first_consented_at)",
            name="second_consent_requires_first",
        ),
        Index("ix_confirmations_user_status", "user_id", "status"),
        Index("ix_confirmations_expires", "expires_at"),
    )

    confirmation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    cart_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("carts.id"), nullable=False
    )
    cart_version: Mapped[int] = mapped_column(Integer, nullable=False)
    order_fingerprint: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    restaurant_id: Mapped[str] = mapped_column(
        String(8), ForeignKey("restaurants.id"), nullable=False
    )
    items_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    total_amount: Mapped[int] = mapped_column(Integer, nullable=False)
    eta_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    eta_source: Mapped[EtaSourceEnum] = mapped_column(
        ETA_SOURCE_PG_ENUM, nullable=False
    )
    eta_is_estimated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    delivery_address: Mapped[str] = mapped_column(String(255), nullable=False)
    delivery_lat: Mapped[float] = mapped_column(Double, nullable=False)
    delivery_lng: Mapped[float] = mapped_column(Double, nullable=False)
    requires_second_confirmation: Mapped[bool] = mapped_column(Boolean, nullable=False)
    first_consented_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    second_consented_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    consent_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[ConfirmationStatusEnum] = mapped_column(
        CONFIRMATION_STATUS_PG_ENUM,
        nullable=False,
        server_default=ConfirmationStatusEnum.PENDING.value,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    order_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "orders.id", use_alter=True, name="fk_order_confirmations_order_id"
        ),
        nullable=True,
    )

    user: Mapped["User"] = relationship(back_populates="confirmations")
    cart: Mapped["Cart"] = relationship(back_populates="confirmations")
    restaurant: Mapped["Restaurant"] = relationship()
    order: Mapped["Order | None"] = relationship(
        foreign_keys="Order.confirmation_id",
        back_populates="confirmation",
        uselist=False,
        viewonly=True,
    )


class Order(Base):
    """Placed food order bound 1:1 to a consumed confirmation."""

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("total_amount >= 0", name="total_amount_non_negative"),
        Index("ix_orders_user_status", "user_id", "status"),
        Index("ix_orders_restaurant", "restaurant_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    restaurant_id: Mapped[str] = mapped_column(
        String(8), ForeignKey("restaurants.id"), nullable=False
    )
    confirmation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "order_confirmations.confirmation_id", name="fk_orders_confirmation_id"
        ),
        unique=True,
        nullable=False,
    )
    status: Mapped[OrderStatusEnum] = mapped_column(
        ORDER_STATUS_PG_ENUM,
        nullable=False,
        server_default=OrderStatusEnum.PLACED.value,
    )
    total_amount: Mapped[int] = mapped_column(Integer, nullable=False)
    eta_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    eta_source: Mapped[EtaSourceEnum] = mapped_column(
        ETA_SOURCE_PG_ENUM, nullable=False
    )
    eta_is_estimated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    delivery_address: Mapped[str] = mapped_column(String(255), nullable=False)
    delivery_lat: Mapped[float] = mapped_column(Double, nullable=False)
    delivery_lng: Mapped[float] = mapped_column(Double, nullable=False)
    placed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    user: Mapped["User"] = relationship(back_populates="orders")
    restaurant: Mapped["Restaurant"] = relationship()
    confirmation: Mapped["OrderConfirmation"] = relationship(
        foreign_keys=[confirmation_id],
        back_populates="order",
        uselist=False,
    )
    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    # Append-only audit trail: never cascade ORM delete/delete-orphan on historical events.
    events: Mapped[list["OrderEvent"]] = relationship(
        back_populates="order",
        cascade="save-update, merge",
        passive_deletes=True,
    )


class OrderItem(Base):
    """Snapshot of a dish ordered inside an Order."""

    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity BETWEEN 1 AND 50", name="quantity_range"),
        CheckConstraint("unit_price >= 0", name="unit_price_non_negative"),
        Index("ix_order_items_order", "order_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    dish_id: Mapped[str] = mapped_column(
        String(8), ForeignKey("dishes.id"), nullable=False
    )
    dish_name: Mapped[str] = mapped_column(String(128), nullable=False)
    quantity: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    unit_price: Mapped[int] = mapped_column(Integer, nullable=False)

    order: Mapped["Order"] = relationship(back_populates="items")
    dish: Mapped["Dish"] = relationship()


class OrderEvent(Base):
    """Append-only state transition audit event for an Order."""

    __tablename__ = "order_events"
    __table_args__ = (
        Index("ix_order_events_order_occurred", "order_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_status: Mapped[OrderStatusEnum | None] = mapped_column(
        ORDER_STATUS_PG_ENUM, nullable=True
    )
    to_status: Mapped[OrderStatusEnum] = mapped_column(
        ORDER_STATUS_PG_ENUM, nullable=False
    )
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    order: Mapped["Order"] = relationship(back_populates="events")
