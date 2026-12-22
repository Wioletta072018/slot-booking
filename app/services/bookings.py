from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass

from app.core.cache import Cache, slots_ns
from app.core.errors import (
    AlreadyBookedError,
    AppError,
    BookingAlreadyCancelledError,
    BookingNotFoundError,
    IdempotencyKeyReusedError,
    SlotFullError,
    SlotInPastError,
    SlotNotFoundError,
)
from app.models import AuditAction, BookingStatus
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork
from app.schemas.booking import BookingRead
from app.schemas.common import Page
from app.services.auth import Principal


@dataclass(frozen=True, slots=True)
class BookingResult:
    booking: BookingRead
    replayed: bool = False


def request_fingerprint(payload: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class BookingService:
    def __init__(self, *, tx: TransactionRunner, reads: TransactionRunner, cache: Cache) -> None:
        self._tx = tx
        self._reads = reads  # primary: users must see their own new bookings
        self._cache = cache

    async def book(
        self, *, user_id: int, slot_id: int, idempotency_key: str | None = None
    ) -> BookingResult:
        fingerprint = request_fingerprint({"slot_id": slot_id})

        async def work(uow: UnitOfWork) -> BookingResult:
            claim_id: int | None = None
            if idempotency_key is not None:
                claim_id = await uow.idempotency.claim(
                    user_id=user_id, key=idempotency_key, request_hash=fingerprint
                )
                if claim_id is None:
                    return await _replay(uow, user_id, idempotency_key, fingerprint)

            resource_id = await uow.slots.try_take_seat(slot_id)
            if resource_id is None:
                raise await _why_unavailable(uow, slot_id=slot_id, user_id=user_id)

            booking = await uow.bookings.add_active(slot_id=slot_id, user_id=user_id)
            result = BookingRead.model_validate(await uow.bookings.get_with_slot(booking.id))
            if claim_id is not None:
                await uow.idempotency.store(claim_id, 201, result.model_dump(mode="json"))
            uow.after_commit(lambda: self._cache.invalidate(slots_ns(resource_id)))
            return BookingResult(result)

        return await self._tx(work)

    async def cancel(self, *, booking_id: int, actor: Principal) -> BookingRead:
        async def work(uow: UnitOfWork) -> BookingRead:
            # Another user's booking is reported as not found.
            owner = None if actor.is_admin else actor.user_id
            slot_id = await uow.bookings.slot_of(booking_id, owner_id=owner)
            if slot_id is None:
                raise BookingNotFoundError()

            locked = await uow.slots.lock_with_now(slot_id)
            booking = await uow.bookings.lock(booking_id)
            if locked is None or booking is None:  # deleted concurrently
                raise BookingNotFoundError()
            slot, db_now = locked
            if booking.status is BookingStatus.CANCELLED:
                raise BookingAlreadyCancelledError()
            if slot.starts_at <= db_now:
                raise SlotInPastError("Cannot cancel a booking for a slot that has already started")

            await uow.bookings.mark_cancelled(booking, db_now)
            await uow.slots.release_seats(slot.id)
            if booking.user_id != actor.user_id:
                uow.audit.record(
                    AuditAction.BOOKING_CANCELLED_BY_ADMIN,
                    actor_id=actor.user_id,
                    target_type="booking",
                    target_id=booking.id,
                    details={"user_id": booking.user_id, "slot_id": slot.id},
                )
            resource_id = slot.resource_id
            uow.after_commit(lambda: self._cache.invalidate(slots_ns(resource_id)))
            loaded = await uow.bookings.get_with_slot(booking.id)
            return BookingRead.model_validate(loaded)

        return await self._tx(work)

    async def list_for_user(
        self, *, user_id: int, status: BookingStatus | None, limit: int, offset: int
    ) -> Page[BookingRead]:
        rows, total = await self._reads(
            lambda uow: uow.bookings.page_for_user(
                user_id=user_id, status=status, limit=limit, offset=offset
            )
        )
        return Page[BookingRead](
            items=[BookingRead.model_validate(b) for b in rows],
            total=total,
            limit=limit,
            offset=offset,
        )


async def release_all_seats(uow: UnitOfWork, user_id: int) -> set[int]:
    """Cancels all active bookings of a user and returns their seats; returns the
    ids of the affected resources."""
    slot_ids = await uow.bookings.active_slot_ids(user_id)
    if not slot_ids:
        return set()
    await uow.slots.lock_many(slot_ids)
    released = Counter(await uow.bookings.cancel_all_active(user_id))
    resource_ids: set[int] = set()
    for slot_id, count in sorted(released.items()):
        resource_id = await uow.slots.release_seats(slot_id, count)
        if resource_id is not None:
            resource_ids.add(resource_id)
    return resource_ids


async def _replay(uow: UnitOfWork, user_id: int, key: str, fingerprint: str) -> BookingResult:
    # A new statement under READ COMMITTED sees the row the other request committed.
    stored = await uow.idempotency.get(user_id=user_id, key=key)
    if stored is None or stored.body is None:  # pragma: no cover - purged in between
        raise IdempotencyKeyReusedError("Idempotency-Key is being processed, retry")
    if stored.request_hash != fingerprint:
        raise IdempotencyKeyReusedError()
    return BookingResult(BookingRead.model_validate(stored.body), replayed=True)


async def _why_unavailable(uow: UnitOfWork, *, slot_id: int, user_id: int) -> AppError:
    """Why the conditional UPDATE matched no row."""
    row = await uow.slots.start_and_now(slot_id)
    if row is None:
        return SlotNotFoundError()
    starts_at, db_now = row
    if starts_at <= db_now:
        return SlotInPastError()
    if await uow.bookings.has_active(slot_id=slot_id, user_id=user_id):
        return AlreadyBookedError()
    return SlotFullError()


__all__ = ["BookingResult", "BookingService", "release_all_seats", "request_fingerprint"]
