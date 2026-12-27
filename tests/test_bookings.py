from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select

from app.db.engine import Database
from app.models import Booking, BookingStatus, Slot
from tests.conftest import AuthUser, SlotFactory, future


async def _booked_count(db: Database, slot_id: int) -> int:
    async with db.session_factory() as s:
        return (await s.scalar(select(Slot.booked_count).where(Slot.id == slot_id))) or 0


async def test_book_slot(client: AsyncClient, alice: AuthUser, slot: Slot, db: Database) -> None:
    resp = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "active"
    assert body["user_id"] == alice.user.id
    assert body["cancelled_at"] is None
    assert body["slot"]["id"] == slot.id
    assert body["slot"]["booked_count"] == 1
    assert body["slot"]["available"] == 0
    assert await _booked_count(db, slot.id) == 1


async def test_book_requires_auth(client: AsyncClient, slot: Slot) -> None:
    resp = await client.post("/api/v1/bookings", json={"slot_id": slot.id})
    assert resp.status_code == 401


async def test_book_missing_slot(client: AsyncClient, alice: AuthUser) -> None:
    resp = await client.post("/api/v1/bookings", json={"slot_id": 999}, headers=alice.headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "slot_not_found"


async def test_book_past_slot(client: AsyncClient, alice: AuthUser, make_slot: SlotFactory) -> None:
    past = await make_slot(starts_at=future(-1))
    resp = await client.post("/api/v1/bookings", json={"slot_id": past.id}, headers=alice.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "slot_in_past"


async def test_book_full_slot(
    client: AsyncClient, alice: AuthUser, bob: AuthUser, slot: Slot
) -> None:
    assert (
        await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    ).status_code == 201
    resp = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=bob.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "slot_full"


async def test_same_user_cannot_book_twice(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory, db: Database
) -> None:
    big = await make_slot(capacity=5)
    first = await client.post("/api/v1/bookings", json={"slot_id": big.id}, headers=alice.headers)
    assert first.status_code == 201
    second = await client.post("/api/v1/bookings", json={"slot_id": big.id}, headers=alice.headers)
    assert second.status_code == 409
    assert second.json()["code"] == "already_booked"
    # the counter increment of the failed attempt was rolled back
    assert await _booked_count(db, big.id) == 1


async def test_already_booked_reported_even_if_slot_is_full(
    client: AsyncClient, alice: AuthUser, slot: Slot
) -> None:
    await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    resp = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "already_booked"


async def test_capacity_n(client: AsyncClient, make_user, make_slot: SlotFactory) -> None:  # type: ignore[no-untyped-def]
    s = await make_slot(capacity=3)
    users = [await make_user() for _ in range(4)]
    codes = [
        (
            await client.post("/api/v1/bookings", json={"slot_id": s.id}, headers=u.headers)
        ).status_code
        for u in users
    ]
    assert codes == [201, 201, 201, 409]


async def test_cancel_and_rebook(
    client: AsyncClient, alice: AuthUser, bob: AuthUser, slot: Slot, db: Database
) -> None:
    b = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    booking_id = b.json()["id"]

    resp = await client.post(f"/api/v1/bookings/{booking_id}/cancel", headers=alice.headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "cancelled"
    assert body["cancelled_at"] is not None
    assert body["slot"]["booked_count"] == 0
    assert await _booked_count(db, slot.id) == 0

    # the seat is free again - for bob, and for alice herself (partial unique index)
    again = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert again.status_code == 201
    assert again.json()["id"] != booking_id


async def test_cancel_twice_is_conflict(client: AsyncClient, alice: AuthUser, slot: Slot) -> None:
    b = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    url = f"/api/v1/bookings/{b.json()['id']}/cancel"
    assert (await client.post(url, headers=alice.headers)).status_code == 200
    resp = await client.post(url, headers=alice.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "booking_already_cancelled"


async def test_cannot_cancel_someone_elses_booking(
    client: AsyncClient, alice: AuthUser, bob: AuthUser, slot: Slot
) -> None:
    b = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    resp = await client.post(f"/api/v1/bookings/{b.json()['id']}/cancel", headers=bob.headers)
    assert resp.status_code == 404  # not 403: don't reveal that the id exists


async def test_admin_can_cancel_any_booking(
    client: AsyncClient, alice: AuthUser, admin: AuthUser, slot: Slot
) -> None:
    b = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    resp = await client.post(f"/api/v1/bookings/{b.json()['id']}/cancel", headers=admin.headers)
    assert resp.status_code == 200


async def test_cancel_missing_booking(client: AsyncClient, alice: AuthUser) -> None:
    resp = await client.post("/api/v1/bookings/999/cancel", headers=alice.headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "booking_not_found"


async def test_cannot_cancel_started_slot(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory, db: Database
) -> None:
    started = await make_slot(starts_at=future(-0.5))
    async with db.session_factory() as s:  # booking made before the slot started
        booking = Booking(slot_id=started.id, user_id=alice.user.id, status=BookingStatus.ACTIVE)
        s.add(booking)
        await s.execute(Slot.__table__.update().where(Slot.id == started.id).values(booked_count=1))
        await s.commit()

    resp = await client.post(f"/api/v1/bookings/{booking.id}/cancel", headers=alice.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "slot_in_past"
    assert await _booked_count(db, started.id) == 1


async def test_my_bookings_pagination_and_filter(
    client: AsyncClient, alice: AuthUser, bob: AuthUser, make_slot: SlotFactory
) -> None:
    slots = [await make_slot() for _ in range(3)]
    ids = []
    for s in slots:
        r = await client.post("/api/v1/bookings", json={"slot_id": s.id}, headers=alice.headers)
        ids.append(r.json()["id"])
    await client.post("/api/v1/bookings", json={"slot_id": slots[0].id}, headers=bob.headers)
    await client.post(f"/api/v1/bookings/{ids[0]}/cancel", headers=alice.headers)

    page = (await client.get("/api/v1/bookings/me", headers=alice.headers)).json()
    assert page["total"] == 3
    assert [b["id"] for b in page["items"]] == ids[::-1]  # newest first

    active = (
        await client.get("/api/v1/bookings/me", params={"status": "active"}, headers=alice.headers)
    ).json()
    assert active["total"] == 2
    assert {b["id"] for b in active["items"]} == set(ids[1:])

    paged = (
        await client.get(
            "/api/v1/bookings/me", params={"limit": 1, "offset": 1}, headers=alice.headers
        )
    ).json()
    assert paged["total"] == 3
    assert [b["id"] for b in paged["items"]] == [ids[1]]
    assert paged["limit"] == 1
    assert paged["offset"] == 1
