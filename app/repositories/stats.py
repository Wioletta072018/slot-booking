from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Booking, BookingStatus, Resource, Slot, User


@dataclass(frozen=True, slots=True)
class Counters:
    users_total: int
    users_active: int
    resources: int
    upcoming_slots: int
    upcoming_capacity: int
    upcoming_booked: int
    bookings_active: int
    bookings_cancelled: int
    bookings_since: int


class StatsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def counters(self, since: datetime) -> Counters:
        users = (
            await self._s.execute(select(func.count(), func.count().filter(User.is_active)))
        ).one()
        upcoming = (
            await self._s.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(Slot.capacity), 0),
                    func.coalesce(func.sum(Slot.booked_count), 0),
                ).where(Slot.starts_at > func.now())
            )
        ).one()
        bookings = (
            await self._s.execute(
                select(
                    func.count().filter(Booking.status == BookingStatus.ACTIVE),
                    func.count().filter(Booking.status == BookingStatus.CANCELLED),
                    func.count().filter(Booking.created_at > since),
                )
            )
        ).one()
        resources = await self._s.scalar(select(func.count()).select_from(Resource))
        return Counters(
            users_total=users[0],
            users_active=users[1],
            resources=resources or 0,
            upcoming_slots=upcoming[0],
            upcoming_capacity=int(upcoming[1]),
            upcoming_booked=int(upcoming[2]),
            bookings_active=bookings[0],
            bookings_cancelled=bookings[1],
            bookings_since=bookings[2],
        )
