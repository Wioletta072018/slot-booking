from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from app.core import totp
from app.db.engine import Database
from app.models import AuditLog, Booking, BookingStatus, Slot, User
from tests.conftest import PASSWORD, AuthUser, SlotFactory, UserFactory, login

SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
async def panel(app: Any) -> AsyncIterator[AsyncClient]:
    """A browser-like client: sends Sec-Fetch-Site like every modern browser."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=SAME_ORIGIN
    ) as client:
        yield client


async def panel_login(
    client: AsyncClient, user: AuthUser, *, password: str = PASSWORD, otp: str | None = None
) -> Any:
    if otp is None:
        otp = totp.code_at(user.totp_secret) if user.totp_secret else ""
    return await client.post(
        "/admin/login",
        data={"username": user.user.email, "password": password, "otp": otp},
        follow_redirects=False,
    )


async def _audit(db: Database, action: str) -> list[AuditLog]:
    async with db.session_factory() as s:
        return list(await s.scalars(select(AuditLog).where(AuditLog.action == action)))


async def test_panel_requires_login(panel: AsyncClient) -> None:
    for path in ("/admin/", "/admin/user/list", "/admin/dashboard", "/admin/booking/action/cancel"):
        resp = await panel.get(path, follow_redirects=False)
        assert resp.status_code == 302, path
        assert resp.headers["location"].endswith("/admin/login")
    page = await panel.get("/admin/login")
    assert page.status_code == 200
    assert 'name="otp"' in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


async def test_login_with_otp_sets_hardened_cookie(
    panel: AsyncClient, admin: AuthUser, db: Database
) -> None:
    resp = await panel_login(panel, admin)
    assert resp.status_code == 302
    cookie = resp.headers["set-cookie"].lower()
    for flag in ("sb_admin=", "httponly", "samesite=strict", "path=/admin"):
        assert flag in cookie
    assert len(await _audit(db, "admin.login")) == 1

    dashboard = await panel.get("/admin/dashboard")
    assert dashboard.status_code == 200
    assert "Utilization" in dashboard.text
    assert "admin.login" in dashboard.text

    await panel.get("/admin/logout")
    assert (await panel.get("/admin/dashboard", follow_redirects=False)).status_code == 302


async def test_login_rejections(
    panel: AsyncClient, admin: AuthUser, alice: AuthUser, db: Database
) -> None:
    assert (await panel_login(panel, alice)).status_code == 400  # not an admin
    assert (await panel_login(panel, admin, password="wrong-password")).status_code == 400
    assert (await panel_login(panel, admin, otp="000000")).status_code == 400  # bad OTP
    assert (await panel_login(panel, admin, otp="")).status_code == 400  # missing OTP
    assert len(await _audit(db, "admin.login_failed")) == 4


async def test_admin_without_2fa_must_enrol_first(
    panel: AsyncClient, make_user: UserFactory
) -> None:
    no_mfa = await make_user(email="newadmin@example.com", is_admin=True, mfa=False)
    resp = await panel_login(panel, no_mfa)
    assert resp.status_code == 403
    assert "two-factor" in resp.text


async def test_otp_cannot_be_reused_for_panel(panel: AsyncClient, admin: AuthUser) -> None:
    assert admin.totp_secret
    code = totp.code_at(admin.totp_secret)
    assert (await panel_login(panel, admin, otp=code)).status_code == 302
    await panel.get("/admin/logout")
    assert (await panel_login(panel, admin, otp=code)).status_code == 400


async def test_panel_login_rate_limited_and_locked(panel: AsyncClient, admin: AuthUser) -> None:
    for _ in range(5):
        await panel_login(panel, admin, password="wrong-password")
    assert (await panel_login(panel, admin)).status_code == 429  # e-mail locked
    codes = [
        (
            await panel.post("/admin/login", data={"username": f"x{i}@e.com", "password": "p"})
        ).status_code
        for i in range(10)
    ]
    assert codes[-1] == 429  # per-IP limit


async def test_cross_site_requests_are_rejected(
    app: Any, panel: AsyncClient, admin: AuthUser, alice: AuthUser
) -> None:
    await panel_login(panel, admin)
    url = f"/admin/user/action/ban?pks={alice.user.id}"
    cross_site = await panel.get(url, headers={"Sec-Fetch-Site": "cross-site"})
    assert cross_site.status_code == 403
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as legacy:
        legacy.cookies = panel.cookies
        evil_origin = await legacy.post(
            "/admin/resource/create", data={"name": "x"}, headers={"Origin": "https://evil.example"}
        )
        assert evil_origin.status_code == 403
    # nothing happened
    assert (await panel.get("/api/v1/users/me", headers=alice.headers)).status_code == 200


async def test_session_ends_when_admin_is_demoted(
    panel: AsyncClient, admin: AuthUser, db: Database
) -> None:
    await panel_login(panel, admin)
    assert (await panel.get("/admin/user/list")).status_code == 200
    async with db.session_factory() as s:
        await s.execute(update(User).where(User.id == admin.user.id).values(is_admin=False))
        await s.commit()
    assert (await panel.get("/admin/user/list", follow_redirects=False)).status_code == 302


async def test_idle_timeout(
    panel: AsyncClient, admin: AuthUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    await panel_login(panel, admin)
    assert (await panel.get("/admin/user/list")).status_code == 200
    later = time.time() + 31 * 60
    monkeypatch.setattr("app.admin.panel.time.time", lambda: later)
    assert (await panel.get("/admin/user/list", follow_redirects=False)).status_code == 302


async def test_logout_everywhere_ends_panel_session(
    panel: AsyncClient, client: AsyncClient, admin: AuthUser
) -> None:
    await panel_login(panel, admin)
    await client.post("/api/v1/auth/logout-all", headers=admin.headers)
    assert (await panel.get("/admin/user/list", follow_redirects=False)).status_code == 302


async def test_all_list_pages_render_without_secrets(
    panel: AsyncClient, client: AsyncClient, admin: AuthUser, alice: AuthUser, slot: Slot
) -> None:
    await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    await panel_login(panel, admin)
    for identity in ("user", "resource", "slot", "booking", "audit-log"):
        assert (await panel.get(f"/admin/{identity}/list")).status_code == 200, identity
    users = await panel.get("/admin/user/list")
    details = await panel.get(f"/admin/user/details/{admin.user.id}")
    for page in (users, details):
        assert "argon2" not in page.text  # password hashes never rendered
        assert "v1:" not in page.text  # nor encrypted TOTP secrets
    assert "alice@example.com" in users.text


async def test_cancel_action_goes_through_service(
    panel: AsyncClient,
    client: AsyncClient,
    admin: AuthUser,
    alice: AuthUser,
    slot: Slot,
    db: Database,
) -> None:
    b = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    booking_id = b.json()["id"]
    await panel_login(panel, admin)

    resp = await panel.get(f"/admin/booking/action/cancel?pks={booking_id}", follow_redirects=False)
    assert resp.status_code == 302
    async with db.session_factory() as s:
        booking = await s.get(Booking, booking_id)
        counter = await s.scalar(select(Slot.booked_count).where(Slot.id == slot.id))
    assert booking is not None
    assert booking.status is BookingStatus.CANCELLED
    assert counter == 0  # the seat went back, unlike a raw row edit
    assert len(await _audit(db, "admin.booking_cancelled")) == 1

    again = await panel.get(
        f"/admin/booking/action/cancel?pks={booking_id}", follow_redirects=False
    )
    assert "already+cancelled" in again.headers["location"]


async def test_ban_and_unban_actions(
    panel: AsyncClient, client: AsyncClient, admin: AuthUser, alice: AuthUser
) -> None:
    await panel_login(panel, admin)
    await panel.get(f"/admin/user/action/ban?pks={alice.user.id}")
    assert (await client.get("/api/v1/users/me", headers=alice.headers)).status_code == 401
    await panel.get(f"/admin/user/action/unban?pks={alice.user.id}")
    await login(client, "alice@example.com")
    self_ban = await panel.get(
        f"/admin/user/action/ban?pks={admin.user.id}", follow_redirects=False
    )
    assert "error=" in self_ban.headers["location"]


async def test_delete_safely_and_delete_empty(
    panel: AsyncClient,
    client: AsyncClient,
    admin: AuthUser,
    alice: AuthUser,
    make_slot: SlotFactory,
    db: Database,
) -> None:
    busy, empty = await make_slot(), await make_slot()
    await client.post("/api/v1/bookings", json={"slot_id": busy.id}, headers=alice.headers)
    await panel_login(panel, admin)

    refused = await panel.get(
        f"/admin/slot/action/delete-empty?pks={busy.id}", follow_redirects=False
    )
    assert "active+bookings" in refused.headers["location"]
    await panel.get(f"/admin/slot/action/delete-empty?pks={empty.id}")
    await panel.get(f"/admin/user/action/delete-safely?pks={alice.user.id}")
    async with db.session_factory() as s:
        assert await s.get(Slot, empty.id) is None
        assert await s.get(User, alice.user.id) is None
        assert await s.scalar(select(Slot.booked_count).where(Slot.id == busy.id)) == 0


async def test_edit_user_ends_sessions_and_is_audited(
    panel: AsyncClient, client: AsyncClient, admin: AuthUser, alice: AuthUser, db: Database
) -> None:
    tokens = await login(client, "alice@example.com")
    await panel_login(panel, admin)
    resp = await panel.post(
        f"/admin/user/edit/{alice.user.id}",
        data={"is_admin": "y", "is_active": "y"},
        follow_redirects=False,
    )
    assert resp.status_code == 302, resp.text
    me = await client.get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert me.status_code == 401  # privilege change ended existing sessions
    changes = await _audit(db, "admin.panel_change.update")
    assert len(changes) == 1
    assert changes[0].actor_id == admin.user.id


async def test_admin_cannot_demote_self(panel: AsyncClient, admin: AuthUser, db: Database) -> None:
    await panel_login(panel, admin)
    await panel.post(f"/admin/user/edit/{admin.user.id}", data={"is_active": "y"})
    async with db.session_factory() as s:
        user = await s.get(User, admin.user.id)
    assert user is not None
    assert user.is_admin is True


async def test_create_resource_invalidates_cache(
    panel: AsyncClient, client: AsyncClient, admin: AuthUser
) -> None:
    assert (await client.get("/api/v1/resources")).json() == []  # cached empty list
    await panel_login(panel, admin)
    resp = await panel.post(
        "/admin/resource/create",
        data={"name": "Court 7", "description": "grass"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert [r["name"] for r in (await client.get("/api/v1/resources")).json()] == ["Court 7"]
