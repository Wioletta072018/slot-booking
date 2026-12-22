from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin

if TYPE_CHECKING:
    from app.models.slot import Slot


class Resource(CreatedAtMixin, Base):
    """Something that can be booked, such as a room or a court."""

    __tablename__ = "resources"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    description: Mapped[str | None] = mapped_column(Text)

    # Relationships must be loaded explicitly; implicit lazy loads fail in async code.
    slots: Mapped[list[Slot]] = relationship(
        back_populates="resource", lazy="raise", passive_deletes=True
    )

    def __str__(self) -> str:
        return self.name
