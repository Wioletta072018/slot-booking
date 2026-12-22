from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Index, text
from sqlalchemy.dialects.postgresql import ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin

if TYPE_CHECKING:
    from app.models.booking import Booking
    from app.models.resource import Resource


class Slot(CreatedAtMixin, Base):
    """A time window of a resource with ``capacity`` seats. ``booked_count`` counts
    active bookings; every booking updates this row, so its lock orders them."""

    __tablename__ = "slots"

    id: Mapped[int] = mapped_column(primary_key=True)
    resource_id: Mapped[int] = mapped_column(ForeignKey("resources.id", ondelete="CASCADE"))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    capacity: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    booked_count: Mapped[int] = mapped_column(default=0, server_default=text("0"))

    resource: Mapped[Resource] = relationship(back_populates="slots", lazy="raise")
    bookings: Mapped[list[Booking]] = relationship(
        back_populates="slot", lazy="raise", passive_deletes=True
    )

    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="time_range_valid"),
        CheckConstraint("capacity > 0", name="capacity_positive"),
        CheckConstraint(
            "booked_count >= 0 AND booked_count <= capacity", name="booked_within_capacity"
        ),
        # No overlapping slots per resource; '[)' lets 10-11 and 11-12 coexist.
        # Needs the btree_gist extension.
        ExcludeConstraint(
            ("resource_id", "="),
            (text("tstzrange(starts_at, ends_at, '[)')"), "&&"),
            name="ex_slots_no_overlap",
            using="gist",
        ),
        Index("ix_slots_resource_id_starts_at", "resource_id", "starts_at"),
    )

    def __str__(self) -> str:
        return f"#{self.id} {self.starts_at:%Y-%m-%d %H:%M}-{self.ends_at:%H:%M} UTC"
