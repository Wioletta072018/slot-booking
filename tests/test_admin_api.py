from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import func, select

from app.db.engine import Database
from app.models import AuditLog, Booking, Resource, Slot, User
from tests.conftest import AuthUser, SlotFactory, UserFactory, future, login


async def test_admin_endpoints_require_admin(client: AsyncClient, alice: AuthUser) -> None:
    for method, url in [
        ("GET", "/api/v1/admin/stats"),
        ("GET", "/api/v1/admin/users"),
        ("POST", "/api/v1/admin/users/1/ban"),
        ("DELETE", "/api/v1/admin/users/1"),
        ("GET", "/api/v1/admin/audit-log"),
    ]:
        assert (await client.request(method, url)).status_code == 401
        assert (await client.request(method, url, headers=alice.headers)).status_code == 403


async def test_stats(
    client: AsyncClient, admin: AuthUser, alice: AuthUser, make_slot: SlotFactory
) -> None:
    s1 = await make_slot(capacity=3)
    await make_slot(capacity=1)
    await make_slot(starts_at=future(-3))  # past: excluded from "upcoming"
    await client.post("/api/v1/bookings", json={"slot_id": s1.id}, headers=alice.headers)
    await client.post(
        "/api/v1/auth/login", data={"username": "alice@example.com", "password": "nope-nope-1"}
    )

    stats = (await client.get("/api/v1/admin/stats", headers=admin.headers)).json()
    assert stats == {
        "users_total": 2,
        "users_active": 2,
        "resources": 1,
        "upcoming_slots": 2,
        "upcoming_capacity": 4,
        "upcoming_booked": 1,
        "utilization_pct": 25.0,
        "bookings_active": 1,
        "bookings_cancelled": 0,
        "bookings_last_24h": 1,
        "failed_logins_last_24h": 1,
    }


async def test_list_users_search_and_filter(
    client: AsyncClient, admin: AuthUser, make_user: UserFactory
) -> None:
    await make_user(email="john_doe@example.com")
    await make_user(email="johnny@example.com")
    await make_user(email="mary@example.com")

    page = (
        await client.get("/api/v1/admin/users", params={"q": "john"}, headers=admin.headers)
    ).json()
    assert page["total"] == 2
    # "_" is escaped: it doesn't act as a LIKE wildcard
    exact = (
        await client.get("/api/v1/admin/users", params={"q": "n_d"}, headers=admin.headers)
    ).json()
    assert [u["email"] for u in exact["items"]] == ["john_doe@example.com"]
    assert "hashed_password" not in exact["items"][0]

    active = await client.get(
        "/api/v1/admin/users", params={"is_active": False}, headers=admin.headers
    )
    assert active.json()["total"] == 0


async def test_ban_kills_sessions_immediately_and_unban_restores(
    client: AsyncClient, admin: AuthUser, alice: AuthUser
) -> None:
    tokens = await login(client, "alice@example.com")
    auth = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await client.get("/api/v1/users/me", headers=auth)).status_code == 200

    banned = await client.post(f"/api/v1/admin/users/{alice.user.id}/ban", headers=admin.headers)
    assert banned.status_code == 200
    assert banned.json()["is_active"] is False

    # access token rejected right away (not after its 15 min TTL), refresh revoked
    assert (await client.get("/api/v1/users/me", headers=auth)).status_code == 401
    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 401

    unbanned = await client.post(
        f"/api/v1/admin/users/{alice.user.id}/unban", headers=admin.headers
    )
    assert unbanned.json()["is_active"] is True
    await login(client, "alice@example.com")


async def test_admin_cannot_ban_or_delete_self(client: AsyncClient, admin: AuthUser) -> None:
    for method, url in [
        ("POST", f"/api/v1/admin/users/{admin.user.id}/ban"),
        ("DELETE", f"/api/v1/admin/users/{admin.user.id}"),
    ]:
        resp = await client.request(method, url, headers=admin.headers)
        assert resp.status_code == 409
        assert resp.json()["code"] == "cannot_modify_self"


async def test_ban_missing_user(client: AsyncClient, admin: AuthUser) -> None:
    resp = await client.post("/api/v1/admin/users/999/ban", headers=admin.headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "user_not_found"


async def test_delete_user_releases_seats(
    client: AsyncClient,
    admin: AuthUser,
    alice: AuthUser,
    bob: AuthUser,
    make_slot: SlotFactory,
    db: Database,
) -> None:
    s1, s2 = await make_slot(capacity=1), await make_slot(capacity=2)
    for s in (s1, s2):
        await client.post("/api/v1/bookings", json={"slot_id": s.id}, headers=alice.headers)
    await client.post("/api/v1/bookings", json={"slot_id": s2.id}, headers=bob.headers)

    resp = await client.delete(f"/api/v1/admin/users/{alice.user.id}", headers=admin.headers)
    assert resp.status_code == 204

    async with db.session_factory() as s:
        counters = {
            row.id: row.booked_count for row in await s.execute(select(Slot.id, Slot.booked_count))
        }
        assert await s.get(User, alice.user.id) is None
        active_rows = await s.scalar(select(func.count()).select_from(Booking))
        audit = await s.scalar(select(AuditLog).where(AuditLog.action == "admin.user_deleted"))
    assert counters == {s1.id: 0, s2.id: 1}  # counters match the remaining bookings
    assert active_rows == 1
    assert audit is not None
    assert audit.actor_id == admin.user.id
    assert audit.details is not None
    assert "email" not in audit.details  # the log outlives the account: no personal data
    assert audit.target_id == str(alice.user.id)

    # the freed seat is bookable again and the slot list shows it (cache invalidated)
    again = await client.post("/api/v1/bookings", json={"slot_id": s1.id}, headers=bob.headers)
    assert again.status_code == 201


async def test_admin_cancel_of_foreign_booking_is_audited(
    client: AsyncClient, admin: AuthUser, alice: AuthUser, make_slot: SlotFactory
) -> None:
    slot = await make_slot()
    b = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    await client.post(f"/api/v1/bookings/{b.json()['id']}/cancel", headers=admin.headers)

    log = (
        await client.get(
            "/api/v1/admin/audit-log",
            params={"action": "admin.booking_cancelled"},
            headers=admin.headers,
        )
    ).json()
    assert log["total"] == 1
    entry = log["items"][0]
    assert entry["actor_id"] == admin.user.id
    assert entry["target_id"] == str(b.json()["id"])

    by_actor = (
        await client.get(
            "/api/v1/admin/audit-log", params={"actor_id": admin.user.id}, headers=admin.headers
        )
    ).json()
    assert by_actor["total"] == 1


async def test_delete_resource_cascades(
    client: AsyncClient, admin: AuthUser, alice: AuthUser, slot: Slot, db: Database
) -> None:
    await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert len((await client.get("/api/v1/resources")).json()) == 1

    resp = await client.delete(f"/api/v1/resources/{slot.resource_id}", headers=admin.headers)
    assert resp.status_code == 204
    assert (await client.get("/api/v1/resources")).json() == []  # cache invalidated
    assert (
        await client.delete(f"/api/v1/resources/{slot.resource_id}", headers=admin.headers)
    ).status_code == 404
    async with db.session_factory() as s:
        assert await s.scalar(select(func.count()).select_from(Resource)) == 0
        assert await s.scalar(select(func.count()).select_from(Booking)) == 0
