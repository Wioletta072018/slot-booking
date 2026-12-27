from __future__ import annotations

import asyncio
import uuid

from httpx import AsyncClient
from sqlalchemy import func, select

from app.db.engine import Database
from app.models import Booking, IdempotencyKey, Slot
from tests.conftest import AuthUser, SlotFactory


def with_key(user: AuthUser, key: str) -> dict[str, str]:
    return {**user.headers, "Idempotency-Key": key}


async def _count_bookings(db: Database, slot_id: int) -> tuple[int, int]:
    async with db.session_factory() as s:
        rows = await s.scalar(select(func.count()).where(Booking.slot_id == slot_id))
        counter = await s.scalar(select(Slot.booked_count).where(Slot.id == slot_id))
    return rows or 0, counter or 0


async def test_retry_with_same_key_replays_original_response(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory, db: Database
) -> None:
    slot = await make_slot(capacity=5)
    key = str(uuid.uuid4())
    first = await client.post(
        "/api/v1/bookings", json={"slot_id": slot.id}, headers=with_key(alice, key)
    )
    assert first.status_code == 201
    assert "idempotent-replayed" not in first.headers

    # "The response got lost" -> client retries with the same key
    retry = await client.post(
        "/api/v1/bookings", json={"slot_id": slot.id}, headers=with_key(alice, key)
    )
    assert retry.status_code == 201
    assert retry.headers["idempotent-replayed"] == "true"
    assert retry.json() == first.json()
    assert await _count_bookings(db, slot.id) == (1, 1)


async def test_without_key_a_retry_is_a_conflict(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory
) -> None:
    slot = await make_slot(capacity=5)
    await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    retry = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert retry.json()["code"] == "already_booked"  # correct, but useless to a retrying client


async def test_same_key_different_payload_is_rejected(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory
) -> None:
    s1, s2 = await make_slot(), await make_slot()
    key = str(uuid.uuid4())
    assert (
        await client.post("/api/v1/bookings", json={"slot_id": s1.id}, headers=with_key(alice, key))
    ).status_code == 201
    resp = await client.post(
        "/api/v1/bookings", json={"slot_id": s2.id}, headers=with_key(alice, key)
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "idempotency_key_reused"


async def test_keys_are_scoped_per_user(
    client: AsyncClient, alice: AuthUser, bob: AuthUser, make_slot: SlotFactory
) -> None:
    slot = await make_slot(capacity=2)
    key = "shared-key-123"
    a = await client.post(
        "/api/v1/bookings", json={"slot_id": slot.id}, headers=with_key(alice, key)
    )
    b = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=with_key(bob, key))
    assert a.status_code == b.status_code == 201
    assert a.json()["id"] != b.json()["id"]
    assert "idempotent-replayed" not in b.headers


async def test_parallel_requests_with_same_key_create_one_booking(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory, db: Database
) -> None:
    """A client with an aggressive retry policy fires the same request 10x at once."""
    slot = await make_slot(capacity=10)
    key = str(uuid.uuid4())
    responses = await asyncio.gather(
        *(
            client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=with_key(alice, key))
            for _ in range(10)
        )
    )
    assert {r.status_code for r in responses} == {201}
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum(r.headers.get("idempotent-replayed") == "true" for r in responses) == 9
    assert await _count_bookings(db, slot.id) == (1, 1)


async def test_failed_attempt_is_not_stored(
    client: AsyncClient, alice: AuthUser, bob: AuthUser, make_slot: SlotFactory, db: Database
) -> None:
    """Only successes are remembered: a 409 'slot_full' must not be replayed forever
    once a seat frees up."""
    slot = await make_slot(capacity=1)
    taken = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=bob.headers)
    key = str(uuid.uuid4())
    full = await client.post(
        "/api/v1/bookings", json={"slot_id": slot.id}, headers=with_key(alice, key)
    )
    assert full.status_code == 409
    async with db.session_factory() as s:
        assert await s.scalar(select(func.count()).select_from(IdempotencyKey)) == 0

    await client.post(f"/api/v1/bookings/{taken.json()['id']}/cancel", headers=bob.headers)
    retry = await client.post(
        "/api/v1/bookings", json={"slot_id": slot.id}, headers=with_key(alice, key)
    )
    assert retry.status_code == 201
    assert "idempotent-replayed" not in retry.headers


async def test_invalid_keys_are_rejected(
    client: AsyncClient, alice: AuthUser, make_slot: SlotFactory
) -> None:
    slot = await make_slot()
    for bad in ("short", "has spaces in it", "x" * 129, "semi;colon-key"):
        resp = await client.post(
            "/api/v1/bookings", json={"slot_id": slot.id}, headers=with_key(alice, bad)
        )
        assert resp.status_code == 422, bad
