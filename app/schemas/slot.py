from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Self

from pydantic import AwareDatetime, BaseModel, Field, computed_field, model_validator

from app.schemas.common import MAX_OFFSET, ORMModel

MAX_SLOT_DURATION = timedelta(hours=24)


class SlotCreate(BaseModel):
    starts_at: AwareDatetime = Field(examples=["2030-01-01T10:00:00Z"])
    ends_at: AwareDatetime = Field(examples=["2030-01-01T11:00:00Z"])
    capacity: int = Field(default=1, ge=1, le=10_000)

    @model_validator(mode="after")
    def _validate_range(self) -> Self:
        self.starts_at = self.starts_at.astimezone(UTC)
        self.ends_at = self.ends_at.astimezone(UTC)
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if self.ends_at - self.starts_at > MAX_SLOT_DURATION:
            raise ValueError("slot cannot be longer than 24 hours")
        if self.starts_at <= datetime.now(UTC):
            raise ValueError("slot must start in the future")
        return self


class SlotRead(ORMModel):
    id: int
    resource_id: int
    starts_at: datetime
    ends_at: datetime
    capacity: int
    booked_count: int

    @computed_field  # type: ignore[prop-decorator]
    @property
    def available(self) -> int:
        return self.capacity - self.booked_count


class SlotFilters(BaseModel):
    """Query parameters of the slot listing; also the cache key."""

    date_from: AwareDatetime | None = None
    date_to: AwareDatetime | None = None
    only_available: bool = False
    include_past: bool = False
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET)
