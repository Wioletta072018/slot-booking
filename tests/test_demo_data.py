from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text

from app.db.engine import Database
from app.models import Booking, BookingStatus, Resource, Slot, User
from app.services.demo import (
    CATALOG,
    DEMO_DOMAIN,
    DEMO_PASSWORD,
    DemoDataError,
    remove_demo,
    seed_demo,
)
from tests.conftest import AuthUser

TODAY = date(2030, 6, 3)  # a Monday


async def count(db: Database, statement: Any) -> int:
    async with db.session_factory() as s:
        return int(await s.scalar(statement) or 0)


async def test_seed_is_consistent(db: Database) -> None:
    summary = await seed_demo(db.session_factory, users=40, days=7, today=TODAY)

    assert summary.resources == len(CATALOG)
    assert summary.users == 40
    assert summary.slots > 500
    assert summary.bookings > summary.cancelled > 0
    assert summary.full_slots > 0

    # the counters equal the active bookings, as the booking code keeps them
    mismatched = await count(
        db,
        text(
            "SELECT count(*) FROM slots s WHERE s.booked_count <> (SELECT count(*) "
            "FROM bookings b WHERE b.slot_id = s.id AND b.status = 'active')"
        ),
    )
    assert mismatched == 0
    assert await count(db, select(func.count()).select_from(Booking)) == summary.bookings
    cancelled = select(func.count()).where(Booking.status == BookingStatus.CANCELLED)
    assert await count(db, cancelled) == summary.cancelled

    # a mix of people: most confirmed their e-mail, some did not
    unverified = select(func.count()).where(User.email_verified_at.is_(None))
    assert 0 < await count(db, unverified) < 40
    # banned people hold no active bookings
    banned_active = (
        select(func.count())
        .select_from(Booking)
        .join(User, User.id == Booking.user_id)
        .where(User.is_active.is_(False), Booking.status == BookingStatus.ACTIVE)
    )
    assert await count(db, banned_active) == 0


async def test_same_seed_same_data(db: Database) -> None:
    first = await seed_demo(db.session_factory, users=20, days=3, today=TODAY)
    await remove_demo(db.session_factory)
    second = await seed_demo(db.session_factory, users=20, days=3, today=TODAY)
    assert first == second


async def test_refuses_twice_and_removes_only_its_own_data(
    db: Database, alice: AuthUser, slot: Slot
) -> None:
    await seed_demo(db.session_factory, users=10, days=2, today=TODAY)
    with pytest.raises(DemoDataError):
        await seed_demo(db.session_factory, users=10, days=2, today=TODAY)

    removed = await remove_demo(db.session_factory)
    assert len(removed) == len(CATALOG)
    assert await count(db, select(func.count()).select_from(User)) == 1  # alice stays
    assert await count(db, select(func.count()).select_from(Resource)) == 1  # her resource
    assert await count(db, select(func.count()).where(Slot.id == slot.id)) == 1


async def test_demo_user_can_sign_in_and_book(db: Database, client: AsyncClient) -> None:
    await seed_demo(db.session_factory, users=10, days=3)
    async with db.session_factory() as s:
        email = await s.scalar(
            select(User.email).where(User.is_active.is_(True), User.email.like(f"%@{DEMO_DOMAIN}"))
        )
    assert email is not None
    login = await client.post(
        "/api/v1/auth/login", data={"username": email, "password": DEMO_PASSWORD}
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    resources = (await client.get("/api/v1/resources", params={"limit": 50})).json()
    court = next(r for r in resources if r["name"].startswith("Tennis court 2"))
    slots = (
        await client.get(
            f"/api/v1/resources/{court['id']}/slots", params={"only_available": "true"}
        )
    ).json()
    assert slots
    booked = await client.post(
        "/api/v1/bookings", json={"slot_id": slots[-1]["id"]}, headers=headers
    )
    assert booked.status_code == 201, booked.text


def test_cli_refuses_in_production(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    from app.cli import main
    from app.core.config import get_settings

    for name, value in {
        "ENVIRONMENT": "production",
        "JWT_SIGNING_KEY": "prod-signing-key-" + "a" * 40,
        "SESSION_SECRET": "prod-session-secret-" + "b" * 40,
        "DATA_ENCRYPTION_KEY": "prod-data-key-" + "c" * 40,
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as exited:
            main(["seed-demo"])
    finally:
        get_settings.cache_clear()
    assert exited.value.code == 1
    assert "ENVIRONMENT=production" in capsys.readouterr().err
