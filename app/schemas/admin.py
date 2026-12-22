from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.schemas.common import ORMModel


class UserAdminRead(ORMModel):
    id: int
    email: str
    is_admin: bool
    is_active: bool
    email_verified: bool
    mfa_enabled: bool
    created_at: datetime
    last_login_at: datetime | None


class AuditRead(ORMModel):
    id: int
    created_at: datetime
    actor_id: int | None
    action: str
    target_type: str | None
    target_id: str | None
    ip: str | None
    details: dict[str, Any] | None


class Stats(BaseModel):
    users_total: int
    users_active: int
    resources: int
    upcoming_slots: int
    upcoming_capacity: int
    upcoming_booked: int
    utilization_pct: float
    bookings_active: int
    bookings_cancelled: int
    bookings_last_24h: int
    failed_logins_last_24h: int
