from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import Enum, ForeignKey, Index, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin

if TYPE_CHECKING:
    from app.models.slot import Slot


class BookingStatus(StrEnum):
    ACTIVE = "active"
    CANCELLED = "cancelled"


UQ_ACTIVE_BOOKING = "uq_bookings_active_slot_user"


class Booking(CreatedAtMixin, Base):
    __tablename__ = "bookings"

    id: Mapped[int] = mapped_column(primary_key=True)
    slot_id: Mapped[int] = mapped_column(ForeignKey("slots.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    status: Mapped[BookingStatus] = mapped_column(
        Enum(
            BookingStatus,
            name="booking_status",
            native_enum=False,
            create_constraint=True,
            length=16,
            values_callable=lambda enum: [member.value for member in enum],
        ),
        default=BookingStatus.ACTIVE,
        server_default=BookingStatus.ACTIVE.value,
    )
    cancelled_at: Mapped[datetime | None]

    slot: Mapped[Slot] = relationship(back_populates="bookings", lazy="raise")

    __table_args__ = (
        # One active booking per user and slot; cancelled ones don't count.
        Index(
            UQ_ACTIVE_BOOKING,
            "slot_id",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_bookings_user_id_created_at", "user_id", "created_at"),
    )

    def __str__(self) -> str:
        return f"Booking #{self.id} ({self.status})"
