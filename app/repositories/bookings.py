from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.models import Booking, BookingStatus


class BookingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add_active(self, *, slot_id: int, user_id: int) -> Booking:
        booking = Booking(slot_id=slot_id, user_id=user_id, status=BookingStatus.ACTIVE)
        self._s.add(booking)
        await self._s.flush()
        return booking

    async def get_with_slot(self, booking_id: int) -> Booking | None:
        return await self._s.scalar(
            select(Booking)
            .options(joinedload(Booking.slot))
            .where(Booking.id == booking_id)
            .execution_options(populate_existing=True)
        )

    async def slot_of(self, booking_id: int, *, owner_id: int | None) -> int | None:
        stmt = select(Booking.slot_id).where(Booking.id == booking_id)
        if owner_id is not None:
            stmt = stmt.where(Booking.user_id == owner_id)
        slot_id: int | None = await self._s.scalar(stmt)
        return slot_id

    async def lock(self, booking_id: int) -> Booking | None:
        return await self._s.scalar(
            select(Booking)
            .where(Booking.id == booking_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def has_active(self, *, slot_id: int, user_id: int) -> bool:
        found = await self._s.scalar(
            select(Booking.id).where(
                Booking.slot_id == slot_id,
                Booking.user_id == user_id,
                Booking.status == BookingStatus.ACTIVE,
            )
        )
        return found is not None

    async def mark_cancelled(self, booking: Booking, at: datetime) -> None:
        booking.status = BookingStatus.CANCELLED
        booking.cancelled_at = at
        await self._s.flush()

    async def active_slot_ids(self, user_id: int) -> list[int]:
        rows = await self._s.scalars(
            select(Booking.slot_id)
            .where(Booking.user_id == user_id, Booking.status == BookingStatus.ACTIVE)
            .order_by(Booking.slot_id)
        )
        return list(rows)

    async def cancel_all_active(self, user_id: int) -> list[int]:
        """Slot id of every booking cancelled here (repeated per booking)."""
        rows = await self._s.scalars(
            update(Booking)
            .where(Booking.user_id == user_id, Booking.status == BookingStatus.ACTIVE)
            .values(status=BookingStatus.CANCELLED, cancelled_at=func.now())
            .returning(Booking.slot_id)
            .execution_options(synchronize_session=False)
        )
        return list(rows)

    async def page_for_user(
        self, *, user_id: int, status: BookingStatus | None, limit: int, offset: int
    ) -> tuple[list[Booking], int]:
        stmt = select(Booking).where(Booking.user_id == user_id)
        if status is not None:
            stmt = stmt.where(Booking.status == status)
        total = await self._s.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await self._s.scalars(
            stmt.options(joinedload(Booking.slot))
            .order_by(Booking.created_at.desc(), Booking.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(rows), total or 0
