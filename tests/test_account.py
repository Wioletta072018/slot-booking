from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update

from app.core.config import Settings
from app.db.engine import Database
from app.models import ActionToken, AuditLog, Booking, OutboxEmail, Slot, User, UserSession
from tests.conftest import PASSWORD, AuthUser, UserFactory, login
from tests.fakes import MemoryMailer

NEW_PASSWORD = "a-brand-new-passphrase"


def container(app: Any) -> Any:
    return app.state.container


async def deliver(app: Any) -> None:
    await container(app).outbox.run_once()


async def register(client: AsyncClient, email: str) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def audit_actions(db: Database) -> list[str]:
    async with db.session_factory() as s:
        return list(await s.scalars(select(AuditLog.action).order_by(AuditLog.id)))


# --------------------------------------------------------------- e-mail confirmation


async def test_registration_sends_confirmation_link(
    client: AsyncClient, app: Any, mailer: MemoryMailer, db: Database
) -> None:
    user = await register(client, "carol@example.com")
    assert user["email_verified"] is False
    assert mailer.sent == []  # nothing leaves before the worker runs

    await deliver(app)
    email = mailer.last_to("carol@example.com")
    assert "confirm your e-mail" in email.subject
    assert "https://slots.example.com/account/verify-email?token=" in email.body
    token = mailer.link_token("carol@example.com")

    page = await client.get("/account/verify-email", params={"token": token})
    assert page.status_code == 200
    assert 'method="post"' in page.text  # a GET only shows the button

    resp = await client.post("/api/v1/auth/email/verify", json={"token": token})
    assert resp.status_code == 204
    tokens = await login(client, "carol@example.com")
    me = await client.get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert me.json()["email_verified"] is True

    again = await client.post("/api/v1/auth/email/verify", json={"token": token})
    assert again.status_code == 400
    assert again.json()["code"] == "invalid_or_expired_token"
    assert "auth.email_verified" in await audit_actions(db)

    async with db.session_factory() as s:
        sent = (await s.scalars(select(OutboxEmail))).one()
    assert sent.sent_at is not None
    assert sent.body == ""  # the link is not kept after sending


async def test_confirmation_page_post(client: AsyncClient, app: Any, mailer: MemoryMailer) -> None:
    await register(client, "dave@example.com")
    await deliver(app)
    token = mailer.link_token("dave@example.com")

    await client.get("/account/verify-email", params={"token": token})
    form = {"token": token, "csrf": client.cookies["sb_csrf"]}
    resp = await client.post("/account/verify-email", data=form)
    assert resp.status_code == 200
    assert "is confirmed" in resp.text
    reused = await client.post("/account/verify-email", data=form)
    assert reused.status_code == 400
    assert "invalid, already used or expired" in reused.text
    forged = await client.post("/account/verify-email", data={"token": token})
    assert forged.status_code == 403  # no CSRF token


async def test_account_pages_are_locked_down(client: AsyncClient) -> None:
    resp = await client.get("/account/reset-password", params={"token": "x" * 43})
    csp = resp.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "unsafe-inline" not in csp
    assert "script-src 'none'" in csp
    assert "style-src 'self'" in csp
    assert "form-action 'self'" in csp
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert "<script" not in resp.text

    hostile = await client.get(
        "/account/reset-password", params={"token": '"><script>alert(1)</script>'}
    )
    assert "<script>" not in hostile.text
    assert "&lt;script&gt;" in hostile.text

    empty = await client.get("/account/verify-email")
    assert empty.status_code == 400


async def test_expired_confirmation_link(
    client: AsyncClient, app: Any, mailer: MemoryMailer, db: Database
) -> None:
    await register(client, "erin@example.com")
    await deliver(app)
    token = mailer.link_token("erin@example.com")
    async with db.session_factory() as s:
        await s.execute(
            update(ActionToken).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await s.commit()
    resp = await client.post("/api/v1/auth/email/verify", json={"token": token})
    assert resp.status_code == 400


async def test_resend_confirmation(
    client: AsyncClient, app: Any, mailer: MemoryMailer, alice: AuthUser
) -> None:
    for _ in range(3):
        resp = await client.post("/api/v1/auth/email/resend", headers=alice.headers)
        assert resp.status_code == 202
    await deliver(app)
    assert len([e for e in mailer.sent if e.to == "alice@example.com"]) == 3
    latest = mailer.link_token("alice@example.com")
    first = mailer.sent[0].body.split("token=", 1)[1].split()[0]

    limited = await client.post("/api/v1/auth/email/resend", headers=alice.headers)
    assert limited.status_code == 429

    # only the latest link works
    assert (
        await client.post("/api/v1/auth/email/verify", json={"token": first})
    ).status_code == 400
    ok = await client.post("/api/v1/auth/email/verify", json={"token": latest})
    assert ok.status_code == 204


async def test_resend_for_confirmed_address(client: AsyncClient, make_user: UserFactory) -> None:
    user = await make_user(email="frank@example.com", verified=True)
    resp = await client.post("/api/v1/auth/email/resend", headers=user.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "email_already_verified"


@pytest.fixture
def require_verification(settings: Settings) -> Settings:
    return settings.model_copy(update={"email_verification_required": True})


async def test_booking_needs_confirmed_address_when_required(
    require_verification: Settings,
    db: Any,
    redis: Any,
    mailer: MemoryMailer,
    make_user: UserFactory,
    slot: Slot,
) -> None:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport

    from app.bootstrap.app import create_app

    application = create_app(require_verification, database=db, redis=redis, mailer=mailer)
    unverified = await make_user(email="gina@example.com")
    verified = await make_user(email="hank@example.com", verified=True)
    async with (
        LifespanManager(application),
        AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as c,
    ):
        denied = await c.post(
            "/api/v1/bookings", json={"slot_id": slot.id}, headers=unverified.headers
        )
        assert denied.status_code == 403
        assert denied.json()["code"] == "email_not_verified"
        # reading stays open
        assert (await c.get("/api/v1/bookings/me", headers=unverified.headers)).status_code == 200

        ok = await c.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=verified.headers)
        assert ok.status_code == 201


# ------------------------------------------------------------------ password reset


async def test_password_reset_flow(
    client: AsyncClient, app: Any, mailer: MemoryMailer, alice: AuthUser, db: Database
) -> None:
    other_session = await login(client, "alice@example.com")

    resp = await client.post("/api/v1/auth/password/forgot", json={"email": "Alice@Example.com"})
    assert resp.status_code == 202
    await deliver(app)
    email = mailer.last_to("alice@example.com")
    assert "/account/reset-password?token=" in email.body
    token = mailer.link_token("alice@example.com")

    weak = await client.post(
        "/api/v1/auth/password/reset", json={"token": token, "new_password": "password123"}
    )
    assert weak.status_code == 422
    assert weak.json()["code"] == "weak_password"

    resp = await client.post(
        "/api/v1/auth/password/reset", json={"token": token, "new_password": NEW_PASSWORD}
    )
    assert resp.status_code == 204

    # every session is gone, the old password too
    assert (await client.get("/api/v1/users/me", headers=alice.headers)).status_code == 401
    refresh = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": other_session["refresh_token"]}
    )
    assert refresh.status_code == 401
    old = await client.post(
        "/api/v1/auth/login", data={"username": "alice@example.com", "password": PASSWORD}
    )
    assert old.status_code == 401
    await login(client, "alice@example.com", NEW_PASSWORD)

    reused = await client.post(
        "/api/v1/auth/password/reset", json={"token": token, "new_password": NEW_PASSWORD + "x"}
    )
    assert reused.status_code == 400

    await deliver(app)
    assert "password was changed" in mailer.last_to("alice@example.com").subject
    actions = await audit_actions(db)
    assert "auth.password_reset_requested" in actions
    assert "auth.password_reset" in actions
    async with db.session_factory() as s:
        user = await s.get(User, alice.user.id)
    assert user is not None
    assert user.email_verified


async def test_forgot_password_does_not_reveal_accounts(
    client: AsyncClient, app: Any, mailer: MemoryMailer, make_user: UserFactory, db: Database
) -> None:
    banned = await make_user(email="banned@example.com")
    async with db.session_factory() as s:
        await s.execute(update(User).where(User.id == banned.user.id).values(is_active=False))
        await s.commit()

    for address in ("nobody@example.com", "banned@example.com"):
        resp = await client.post("/api/v1/auth/password/forgot", json={"email": address})
        assert resp.status_code == 202
        assert resp.json()["detail"].startswith("If the account exists")
    await deliver(app)
    assert mailer.sent == []


async def test_forgot_password_is_limited_per_address(
    client: AsyncClient, app: Any, mailer: MemoryMailer, alice: AuthUser
) -> None:
    for _ in range(5):
        resp = await client.post(
            "/api/v1/auth/password/forgot", json={"email": "alice@example.com"}
        )
        assert resp.status_code == 202  # same answer, so the limit reveals nothing
    await deliver(app)
    assert len(mailer.sent) == 3


async def test_new_reset_link_cancels_the_previous_one(
    client: AsyncClient, app: Any, mailer: MemoryMailer, alice: AuthUser
) -> None:
    await client.post("/api/v1/auth/password/forgot", json={"email": "alice@example.com"})
    await deliver(app)
    first = mailer.link_token("alice@example.com")
    await client.post("/api/v1/auth/password/forgot", json={"email": "alice@example.com"})
    await deliver(app)
    second = mailer.link_token("alice@example.com")
    assert first != second
    stale = await client.post(
        "/api/v1/auth/password/reset", json={"token": first, "new_password": NEW_PASSWORD}
    )
    assert stale.status_code == 400
    fresh = await client.post(
        "/api/v1/auth/password/reset", json={"token": second, "new_password": NEW_PASSWORD}
    )
    assert fresh.status_code == 204


async def test_reset_page(
    client: AsyncClient, app: Any, mailer: MemoryMailer, alice: AuthUser
) -> None:
    await client.post("/api/v1/auth/password/forgot", json={"email": "alice@example.com"})
    await deliver(app)
    token = mailer.link_token("alice@example.com")

    form = await client.get("/account/reset-password", params={"token": token})
    assert form.status_code == 200
    assert 'autocomplete="new-password"' in form.text
    csrf = client.cookies["sb_csrf"]

    mismatch = await client.post(
        "/account/reset-password",
        data={
            "csrf": csrf,
            "token": token,
            "password": NEW_PASSWORD,
            "confirm": NEW_PASSWORD + "!",
        },
    )
    assert mismatch.status_code == 422
    assert "don&#39;t match" in mismatch.text

    weak = await client.post(
        "/account/reset-password",
        data={
            "csrf": csrf,
            "token": token,
            "password": "alice@example.com1",
            "confirm": "alice@example.com1",
        },
    )
    assert weak.status_code == 422
    assert "e-mail" in weak.text

    done = await client.post(
        "/account/reset-password",
        data={"csrf": csrf, "token": token, "password": NEW_PASSWORD, "confirm": NEW_PASSWORD},
    )
    assert done.status_code == 200
    assert "has been changed" in done.text
    await login(client, "alice@example.com", NEW_PASSWORD)

    used = await client.post(
        "/account/reset-password",
        data={"csrf": csrf, "token": token, "password": NEW_PASSWORD, "confirm": NEW_PASSWORD},
    )
    assert used.status_code == 400


async def test_reset_clears_login_lockout(
    client: AsyncClient, app: Any, mailer: MemoryMailer, alice: AuthUser
) -> None:
    for _ in range(5):
        await client.post(
            "/api/v1/auth/login", data={"username": "alice@example.com", "password": "wrong-pass"}
        )
    locked = await client.post(
        "/api/v1/auth/login", data={"username": "alice@example.com", "password": PASSWORD}
    )
    assert locked.status_code == 429

    await client.post("/api/v1/auth/password/forgot", json={"email": "alice@example.com"})
    await deliver(app)
    token = mailer.link_token("alice@example.com")
    resp = await client.post(
        "/api/v1/auth/password/reset", json={"token": token, "new_password": NEW_PASSWORD}
    )
    assert resp.status_code == 204
    await login(client, "alice@example.com", NEW_PASSWORD)


# ----------------------------------------------------------------- password change


async def test_change_password(
    client: AsyncClient, app: Any, mailer: MemoryMailer, alice: AuthUser, db: Database
) -> None:
    other = await login(client, "alice@example.com")

    wrong = await client.post(
        "/api/v1/auth/password/change",
        json={"current_password": "not-it", "new_password": NEW_PASSWORD},
        headers=alice.headers,
    )
    assert wrong.status_code == 401

    same_as_email = await client.post(
        "/api/v1/auth/password/change",
        json={"current_password": PASSWORD, "new_password": "alice@example.com!!"},
        headers=alice.headers,
    )
    assert same_as_email.status_code == 422

    resp = await client.post(
        "/api/v1/auth/password/change",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=alice.headers,
    )
    assert resp.status_code == 204
    # this session continues, the other one is signed out
    assert (await client.get("/api/v1/users/me", headers=alice.headers)).status_code == 200
    stale = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": other["refresh_token"]}
    )
    assert stale.status_code == 401
    await login(client, "alice@example.com", NEW_PASSWORD)

    await deliver(app)
    assert "password was changed" in mailer.last_to("alice@example.com").subject
    assert "auth.password_changed" in await audit_actions(db)


# ------------------------------------------------------------------ GDPR: export, erase


async def test_export_my_data(
    client: AsyncClient, alice: AuthUser, bob: AuthUser, slot: Slot
) -> None:
    booked = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert booked.status_code == 201
    await login(client, "alice@example.com")
    resp = await client.get("/api/v1/users/me/export", headers=alice.headers)
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]
    assert resp.headers["cache-control"] == "no-store"
    data = resp.json()
    assert data["user"]["email"] == "alice@example.com"
    assert [b["slot"]["id"] for b in data["bookings"]] == [slot.id]
    assert len(data["sessions"]) == 2
    assert [a["action"] for a in data["activity"]] == ["auth.login_succeeded"]
    text = resp.text
    assert "hashed_password" not in text
    assert "argon2" not in text
    assert "bob@example.com" not in text


async def test_delete_my_account(
    client: AsyncClient,
    app: Any,
    mailer: MemoryMailer,
    alice: AuthUser,
    make_slot: Any,
    db: Database,
) -> None:
    slot = await make_slot(capacity=2)
    booked = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert booked.status_code == 201

    wrong = await client.request(
        "DELETE", "/api/v1/users/me", json={"password": "nope"}, headers=alice.headers
    )
    assert wrong.status_code == 401

    resp = await client.request(
        "DELETE", "/api/v1/users/me", json={"password": PASSWORD}, headers=alice.headers
    )
    assert resp.status_code == 204
    assert (await client.get("/api/v1/users/me", headers=alice.headers)).status_code == 401

    async with db.session_factory() as s:
        assert await s.get(User, alice.user.id) is None
        assert await s.scalar(select(func.count()).select_from(Booking)) == 0
        assert await s.scalar(select(func.count()).select_from(UserSession)) == 0
        refreshed = await s.get(Slot, slot.id)
        assert refreshed is not None
        assert refreshed.booked_count == 0
        entry = (
            await s.scalars(select(AuditLog).where(AuditLog.action == "user.account_deleted"))
        ).one()
    assert entry.target_id == str(alice.user.id)
    assert "alice" not in str(entry.details or {})

    await deliver(app)
    assert "deleted" in mailer.last_to("alice@example.com").subject


# --------------------------------------------------------------------- admin tools


async def test_admin_confirms_address_and_resets_2fa(
    client: AsyncClient, admin: AuthUser, make_user: UserFactory, db: Database
) -> None:
    from tests.conftest import login_with_otp

    tokens = await login_with_otp(client, admin)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    target = await make_user(email="lost-phone@example.com", mfa=True)

    resp = await client.post(f"/api/v1/admin/users/{target.user.id}/verify-email", headers=headers)
    assert resp.status_code == 204
    resp = await client.post(f"/api/v1/admin/users/{target.user.id}/reset-mfa", headers=headers)
    assert resp.status_code == 204

    async with db.session_factory() as s:
        user = await s.get(User, target.user.id)
        assert user is not None
        assert user.email_verified
        assert not user.mfa_enabled
    assert (await client.get("/api/v1/users/me", headers=target.headers)).status_code == 401

    listed = await client.get("/api/v1/admin/users", params={"q": "lost-phone"}, headers=headers)
    assert listed.json()["items"][0]["email_verified"] is True
    assert listed.json()["items"][0]["mfa_enabled"] is False

    self_reset = await client.post(
        f"/api/v1/admin/users/{admin.user.id}/reset-mfa", headers=headers
    )
    assert self_reset.status_code == 409
    missing = await client.post("/api/v1/admin/users/999999/verify-email", headers=headers)
    assert missing.status_code == 404
    actions = await audit_actions(db)
    assert "admin.email_verified" in actions
    assert "admin.mfa_reset" in actions
