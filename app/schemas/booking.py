from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from app.models.booking import BookingStatus
from app.schemas.common import Id, ORMModel
from app.schemas.slot import SlotRead


class BookingCreate(BaseModel):
    slot_id: Id


class BookingRead(ORMModel):
    id: int
    user_id: int
    status: BookingStatus
    created_at: datetime
    cancelled_at: datetime | None
    slot: SlotRead
