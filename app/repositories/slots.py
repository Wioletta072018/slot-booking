from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Slot


class SlotRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(
        self, *, resource_id: int, starts_at: datetime, ends_at: datetime, capacity: int
    ) -> Slot:
        slot = Slot(
            resource_id=resource_id, starts_at=starts_at, ends_at=ends_at, capacity=capacity
        )
        self._s.add(slot)
        await self._s.flush()
        return slot

    async def try_take_seat(self, slot_id: int) -> int | None:
        """Check and increment in one statement. Concurrent callers wait on the row
        lock and Postgres re-evaluates the WHERE clause on the committed row.
        Returns the resource id, or None if the slot is full, started or missing."""
        resource_id: int | None = await self._s.scalar(
            update(Slot)
            .where(
                Slot.id == slot_id,
                Slot.booked_count < Slot.capacity,
                Slot.starts_at > func.now(),
            )
            .values(booked_count=Slot.booked_count + 1)
            .returning(Slot.resource_id)
            .execution_options(synchronize_session=False)
        )
        return resource_id

    async def release_seats(self, slot_id: int, count: int = 1) -> int | None:
        resource_id: int | None = await self._s.scalar(
            update(Slot)
            .where(Slot.id == slot_id)
            .values(booked_count=Slot.booked_count - count)
            .returning(Slot.resource_id)
            .execution_options(synchronize_session=False)
        )
        return resource_id

    async def start_and_now(self, slot_id: int) -> tuple[datetime, datetime] | None:
        row = (
            await self._s.execute(select(Slot.starts_at, func.now()).where(Slot.id == slot_id))
        ).one_or_none()
        return (row[0], row[1]) if row else None

    async def lock_with_now(self, slot_id: int) -> tuple[Slot, datetime] | None:
        row = (
            await self._s.execute(
                select(Slot, func.now())
                .where(Slot.id == slot_id)
                .with_for_update(of=Slot)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        return (row[0], row[1]) if row else None

    async def lock_many(self, slot_ids: list[int]) -> None:
        """Locks in ascending id order, the order every bulk operation uses."""
        await self._s.execute(
            select(Slot.id).where(Slot.id.in_(slot_ids)).order_by(Slot.id).with_for_update()
        )

    async def delete_if_empty(self, slot_id: int) -> int | None:
        """Deletes the slot only if nobody booked it; a concurrent booking either
        commits first or finds the slot gone."""
        resource_id: int | None = await self._s.scalar(
            delete(Slot)
            .where(Slot.id == slot_id, Slot.booked_count == 0)
            .returning(Slot.resource_id)
            .execution_options(synchronize_session=False)
        )
        return resource_id

    async def exists(self, slot_id: int) -> bool:
        return await self._s.scalar(select(Slot.id).where(Slot.id == slot_id)) is not None

    async def for_resource(
        self,
        resource_id: int,
        *,
        date_from: datetime | None,
        date_to: datetime | None,
        only_available: bool,
        include_past: bool,
        limit: int,
        offset: int,
    ) -> list[Slot]:
        stmt = select(Slot).where(Slot.resource_id == resource_id)
        if not include_past:
            stmt = stmt.where(Slot.starts_at > func.now())
        if date_from is not None:
            stmt = stmt.where(Slot.starts_at >= date_from)
        if date_to is not None:
            stmt = stmt.where(Slot.starts_at < date_to)
        if only_available:
            stmt = stmt.where(Slot.booked_count < Slot.capacity)
        stmt = stmt.order_by(Slot.starts_at).limit(limit).offset(offset)
        return list(await self._s.scalars(stmt))
