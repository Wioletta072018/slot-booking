from __future__ import annotations

import asyncio
from collections import Counter

from httpx import AsyncClient
from sqlalchemy import func, select

from app.db.engine import Database
from app.models import Booking, BookingStatus, Slot
from tests.conftest import AuthUser, SlotFactory, UserFactory

N = 25


async def _state(db: Database, slot_id: int) -> tuple[int, int]:
    async with db.session_factory() as s:
        booked = await s.scalar(select(Slot.booked_count).where(Slot.id == slot_id))
        active = await s.scalar(
            select(func.count())
            .select_from(Booking)
            .where(Booking.slot_id == slot_id, Booking.status == BookingStatus.ACTIVE)
        )
    return booked or 0, active or 0


async def _book_all(client: AsyncClient, slot_id: int, users: list[AuthUser]) -> Counter[str]:
    responses = await asyncio.gather(
        *(
            client.post("/api/v1/bookings", json={"slot_id": slot_id}, headers=u.headers)
            for u in users
        )
    )
    return Counter(
        "created" if r.status_code == 201 else r.json().get("code", str(r.status_code))
        for r in responses
    )


async def test_last_seat_goes_to_exactly_one_user(
    client: AsyncClient, make_user: UserFactory, make_slot: SlotFactory, db: Database
) -> None:
    slot = await make_slot(capacity=1)
    users = [await make_user() for _ in range(N)]

    outcome = await _book_all(client, slot.id, users)

    assert outcome == Counter({"created": 1, "slot_full": N - 1})
    assert await _state(db, slot.id) == (1, 1)


async def test_capacity_is_never_exceeded(
    client: AsyncClient, make_user: UserFactory, make_slot: SlotFactory, db: Database
) -> None:
    slot = await make_slot(capacity=5)
    users = [await make_user() for _ in range(N)]

    outcome = await _book_all(client, slot.id, users)

    assert outcome == Counter({"created": 5, "slot_full": N - 5})
    assert await _state(db, slot.id) == (5, 5)


async def test_double_click_of_one_user_books_once(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory, db: Database
) -> None:
    slot = await make_slot(capacity=10)

    outcome = await _book_all(client, slot.id, [alice] * 10)

    assert outcome == Counter({"created": 1, "already_booked": 9})
    assert await _state(db, slot.id) == (1, 1)


async def test_parallel_cancels_decrement_once(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory, db: Database
) -> None:
    slot = await make_slot(capacity=3)
    booking = await client.post(
        "/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers
    )
    url = f"/api/v1/bookings/{booking.json()['id']}/cancel"

    responses = await asyncio.gather(*(client.post(url, headers=alice.headers) for _ in range(10)))

    assert sorted(r.status_code for r in responses) == [200] + [409] * 9
    assert await _state(db, slot.id) == (0, 0)


async def test_cancel_and_rebook_storm_keeps_counter_consistent(
    client: AsyncClient, make_user: UserFactory, make_slot: SlotFactory, db: Database
) -> None:
    """Mixed load: users cancel and others book at the same time. Lock ordering
    (slot -> booking) means no deadlocks, and the counter always matches the rows."""
    slot = await make_slot(capacity=5)
    holders = [await make_user() for _ in range(5)]
    challengers = [await make_user() for _ in range(10)]
    booking_ids = []
    for u in holders:
        r = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=u.headers)
        booking_ids.append(r.json()["id"])

    cancels = [
        client.post(f"/api/v1/bookings/{bid}/cancel", headers=u.headers)
        for bid, u in zip(booking_ids, holders, strict=True)
    ]
    books = [
        client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=u.headers)
        for u in challengers
    ]
    responses = await asyncio.gather(*cancels, *books)

    assert all(r.status_code in (200, 201, 409) for r in responses), [
        r.text for r in responses if r.status_code not in (200, 201, 409)
    ]
    booked, active = await _state(db, slot.id)
    assert booked == active
    assert 0 <= booked <= 5


async def test_naive_read_check_write_overbooks(
    make_user: UserFactory, make_slot: SlotFactory, db: Database
) -> None:
    """Counter-example: what happens WITHOUT the atomic conditional UPDATE.

    Every transaction reads ``booked_count = 0``, decides there's room, and writes.
    Result: N bookings for a 1-seat slot and a counter that says 1 (lost update).
    This is exactly the bug ``BookingService.book`` is designed to prevent.
    """
    slot = await make_slot(capacity=1)
    users = [await make_user() for _ in range(10)]
    barrier = asyncio.Barrier(len(users))

    async def naive_book(user_id: int) -> bool:
        async with db.session_factory() as s:
            current = await s.get(Slot, slot.id)
            assert current is not None
            await barrier.wait()  # everyone has read the same "free" state
            if current.booked_count >= current.capacity:
                return False
            current.booked_count += 1  # read-modify-write
            s.add(Booking(slot_id=slot.id, user_id=user_id))
            await s.commit()
            return True

    results = await asyncio.gather(*(naive_book(u.user.id) for u in users))

    booked, active = await _state(db, slot.id)
    assert all(results)  # every "booking" succeeded...
    assert active == 10  # ...10 people hold a 1-seat slot...
    assert booked == 1  # ...and the counter lost 9 updates
