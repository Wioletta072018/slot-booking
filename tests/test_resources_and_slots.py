from __future__ import annotations

from datetime import timedelta

from httpx import AsyncClient

from app.models import Resource, Slot
from tests.conftest import AuthUser, SlotFactory, future


def slot_payload(start_in_hours: float = 48, hours: float = 1, capacity: int = 1) -> dict:
    start = future(start_in_hours)
    return {
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(hours=hours)).isoformat(),
        "capacity": capacity,
    }


async def test_admin_creates_resource(client: AsyncClient, admin: AuthUser) -> None:
    resp = await client.post(
        "/api/v1/resources", json={"name": "Court 1", "description": "clay"}, headers=admin.headers
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "Court 1"

    got = await client.get(f"/api/v1/resources/{body['id']}")
    assert got.status_code == 200
    assert got.json()["description"] == "clay"


async def test_regular_user_cannot_create_resource(client: AsyncClient, alice: AuthUser) -> None:
    resp = await client.post("/api/v1/resources", json={"name": "X"}, headers=alice.headers)
    assert resp.status_code == 403
    assert resp.json()["code"] == "permission_denied"


async def test_anonymous_cannot_create_resource(client: AsyncClient) -> None:
    resp = await client.post("/api/v1/resources", json={"name": "X"})
    assert resp.status_code == 401


async def test_duplicate_resource_name(
    client: AsyncClient, admin: AuthUser, resource: Resource
) -> None:
    resp = await client.post(
        "/api/v1/resources", json={"name": resource.name}, headers=admin.headers
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "resource_name_taken"


async def test_get_missing_resource(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/resources/424242")
    assert resp.status_code == 404
    assert resp.json()["code"] == "resource_not_found"


async def test_resources_list_is_cached_and_invalidated(
    client: AsyncClient, admin: AuthUser, resource: Resource
) -> None:
    first = await client.get("/api/v1/resources")
    assert first.headers["x-cache"] == "MISS"
    assert [r["name"] for r in first.json()] == [resource.name]

    second = await client.get("/api/v1/resources")
    assert second.headers["x-cache"] == "HIT"
    assert second.json() == first.json()

    await client.post("/api/v1/resources", json={"name": "Room B"}, headers=admin.headers)
    third = await client.get("/api/v1/resources")
    assert third.headers["x-cache"] == "MISS"
    assert len(third.json()) == 2


async def test_admin_creates_slot(client: AsyncClient, admin: AuthUser, resource: Resource) -> None:
    resp = await client.post(
        f"/api/v1/resources/{resource.id}/slots",
        json=slot_payload(capacity=3),
        headers=admin.headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["capacity"] == 3
    assert body["booked_count"] == 0
    assert body["available"] == 3


async def test_slot_for_missing_resource(client: AsyncClient, admin: AuthUser) -> None:
    resp = await client.post(
        "/api/v1/resources/999/slots", json=slot_payload(), headers=admin.headers
    )
    assert resp.status_code == 404


async def test_overlapping_slots_are_rejected_by_db(
    client: AsyncClient, admin: AuthUser, resource: Resource
) -> None:
    url = f"/api/v1/resources/{resource.id}/slots"
    first = await client.post(url, json=slot_payload(48, hours=2), headers=admin.headers)
    assert first.status_code == 201

    overlapping = slot_payload(49, hours=2)  # starts in the middle of the first one
    resp = await client.post(url, json=overlapping, headers=admin.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "slot_overlap"


async def test_adjacent_slots_are_allowed(
    client: AsyncClient, admin: AuthUser, resource: Resource
) -> None:
    url = f"/api/v1/resources/{resource.id}/slots"
    assert (await client.post(url, json=slot_payload(48), headers=admin.headers)).status_code == 201
    # [48h, 49h) and [49h, 50h) touch but do not overlap
    assert (await client.post(url, json=slot_payload(49), headers=admin.headers)).status_code == 201


async def test_same_time_on_different_resources_is_fine(
    client: AsyncClient, admin: AuthUser, resource: Resource
) -> None:
    other = await client.post("/api/v1/resources", json={"name": "Room B"}, headers=admin.headers)
    payload = slot_payload(48)
    for rid in (resource.id, other.json()["id"]):
        resp = await client.post(
            f"/api/v1/resources/{rid}/slots", json=payload, headers=admin.headers
        )
        assert resp.status_code == 201


async def test_slot_validation(client: AsyncClient, admin: AuthUser, resource: Resource) -> None:
    url = f"/api/v1/resources/{resource.id}/slots"
    start = future(48)
    bad = [
        {"starts_at": start.isoformat(), "ends_at": start.isoformat()},  # empty range
        {"starts_at": start.isoformat(), "ends_at": (start - timedelta(hours=1)).isoformat()},
        {"starts_at": start.isoformat(), "ends_at": (start + timedelta(hours=25)).isoformat()},
        {"starts_at": future(-2).isoformat(), "ends_at": future(-1).isoformat()},  # past
        {"starts_at": "2030-01-01T10:00:00", "ends_at": "2030-01-01T11:00:00"},  # naive
        {**slot_payload(), "capacity": 0},
    ]
    for payload in bad:
        resp = await client.post(url, json=payload, headers=admin.headers)
        assert resp.status_code == 422, payload


async def test_list_slots_filters(
    client: AsyncClient, make_slot: SlotFactory, resource: Resource, alice: AuthUser
) -> None:
    past = await make_slot(starts_at=future(-5))
    s1 = await make_slot(starts_at=future(30))
    s2 = await make_slot(starts_at=future(40))
    s3 = await make_slot(starts_at=future(50))
    # fill s2
    assert (
        await client.post("/api/v1/bookings", json={"slot_id": s2.id}, headers=alice.headers)
    ).status_code == 201

    url = f"/api/v1/resources/{resource.id}/slots"
    ids = lambda r: [s["id"] for s in r.json()]  # noqa: E731

    assert ids(await client.get(url)) == [s1.id, s2.id, s3.id]
    assert ids(await client.get(url, params={"include_past": True})) == [
        past.id,
        s1.id,
        s2.id,
        s3.id,
    ]
    assert ids(await client.get(url, params={"only_available": True})) == [s1.id, s3.id]
    window = {"date_from": future(35).isoformat(), "date_to": future(45).isoformat()}
    assert ids(await client.get(url, params=window)) == [s2.id]
    assert ids(await client.get(url, params={"limit": 1, "offset": 1})) == [s2.id]


async def test_list_slots_of_missing_resource(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/resources/999/slots")
    assert resp.status_code == 404


async def test_slot_list_cache_is_invalidated_by_booking(
    client: AsyncClient, slot: Slot, alice: AuthUser
) -> None:
    url = f"/api/v1/resources/{slot.resource_id}/slots"
    r1 = await client.get(url)
    assert r1.headers["x-cache"] == "MISS"
    assert r1.json()[0]["available"] == 1
    r2 = await client.get(url)
    assert r2.headers["x-cache"] == "HIT"

    booked = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert booked.status_code == 201

    r3 = await client.get(url)
    assert r3.headers["x-cache"] == "MISS"
    assert r3.json()[0]["available"] == 0

    await client.post(f"/api/v1/bookings/{booked.json()['id']}/cancel", headers=alice.headers)
    r4 = await client.get(url)
    assert r4.headers["x-cache"] == "MISS"
    assert r4.json()[0]["available"] == 1


async def test_delete_free_slot(client: AsyncClient, admin: AuthUser, slot: Slot) -> None:
    url = f"/api/v1/resources/{slot.resource_id}/slots"
    assert len((await client.get(url)).json()) == 1
    resp = await client.delete(f"/api/v1/slots/{slot.id}", headers=admin.headers)
    assert resp.status_code == 204
    assert (await client.get(url)).json() == []


async def test_delete_slot_with_bookings_is_conflict(
    client: AsyncClient, admin: AuthUser, alice: AuthUser, slot: Slot
) -> None:
    await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    resp = await client.delete(f"/api/v1/slots/{slot.id}", headers=admin.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "slot_has_bookings"


async def test_delete_slot_after_cancellation(
    client: AsyncClient, admin: AuthUser, alice: AuthUser, slot: Slot
) -> None:
    b = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    await client.post(f"/api/v1/bookings/{b.json()['id']}/cancel", headers=alice.headers)
    resp = await client.delete(f"/api/v1/slots/{slot.id}", headers=admin.headers)
    assert resp.status_code == 204


async def test_delete_missing_slot(client: AsyncClient, admin: AuthUser) -> None:
    resp = await client.delete("/api/v1/slots/999", headers=admin.headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "slot_not_found"


async def test_regular_user_cannot_delete_slot(
    client: AsyncClient, alice: AuthUser, slot: Slot
) -> None:
    resp = await client.delete(f"/api/v1/slots/{slot.id}", headers=alice.headers)
    assert resp.status_code == 403
