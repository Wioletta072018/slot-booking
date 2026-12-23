from __future__ import annotations

import dataclasses
import re
import secrets
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from starlette.responses import Response

from app.core.errors import AppError, ResourceNotFoundError
from app.core.ratelimit import Rate
from app.models import BookingStatus
from app.schemas.common import MAX_ID
from app.schemas.slot import SlotFilters, SlotRead
from app.web.messages import error_key, error_text
from app.web.page import Page, get_page, sign_in_url

router = APIRouter(include_in_schema=False, tags=["web"])
PageDep = Annotated[Page, Depends(get_page)]

DAYS = 14  # how far ahead the pages look
SLOTS_PER_QUERY = 500
IDEMPOTENCY_KEY = re.compile(r"web:[A-Za-z0-9_-]{22}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
SEAT_DOTS = 12  # above this many seats one dot stands for several


def parse_id(value: str | None) -> int | None:
    if not value or not value.isdigit() or len(value) > 10:
        return None
    number = int(value)
    return number if 1 <= number <= MAX_ID else None


def parse_day(value: str | None) -> date | None:
    if not value or not DAY.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time(0), tzinfo=zone)


def seat_dots(slot: SlotRead, mine: bool) -> list[str]:
    """One mark per seat: ``mine``, ``taken`` or ``free``. Large capacities are
    scaled down to SEAT_DOTS marks, rounding taken seats up so a nearly full slot
    never looks empty."""
    total = min(slot.capacity, SEAT_DOTS)
    if slot.capacity <= SEAT_DOTS:
        taken = slot.booked_count
    else:
        taken = -(-slot.booked_count * SEAT_DOTS // slot.capacity)
    taken = min(taken, total)
    dots = ["taken"] * taken + ["free"] * (total - taken)
    if mine and taken:
        dots[0] = "mine"
    return dots


def _new_key() -> str:
    """Idempotency-Key of one Book button: a double click books once."""
    return "web:" + secrets.token_urlsafe(16)


def not_found(page: Page, what: str) -> Response:
    return page.render(
        "message.html",
        status=404,
        heading="Not found",
        text=f"This {what} doesn't exist or was removed.",
        link=("/", "See what you can book"),
    )


@router.get("/")
async def home(page: PageDep) -> Response:
    catalog = page.container.catalog
    resources, _ = await catalog.list_resources(limit=100, offset=0)
    today = midnight(datetime.now(page.tz).date(), page.tz)
    window = SlotFilters(
        date_from=today.astimezone(UTC),
        date_to=(today + timedelta(days=DAYS)).astimezone(UTC),
        only_available=True,
        limit=1,
    )
    rows = []
    for resource in resources:
        slots, _ = await catalog.list_slots(resource.id, window)
        rows.append((resource, slots[0] if slots else None))
    return page.render("home.html", rows=rows, today=today, days=DAYS)


@router.get("/resources/{resource_id}")
async def resource_page(
    page: PageDep, resource_id: str, day: str = "", error: str = ""
) -> Response:
    rid = parse_id(resource_id)
    if rid is None:
        return not_found(page, "page")
    catalog = page.container.catalog
    try:
        resource = await catalog.get_resource(rid)
    except ResourceNotFoundError:
        return not_found(page, "resource")

    first = datetime.now(page.tz).date()
    days = [first + timedelta(days=i) for i in range(DAYS)]
    start = midnight(first, page.tz)
    free, _ = await catalog.list_slots(
        rid,
        SlotFilters(
            date_from=start.astimezone(UTC),
            date_to=(start + timedelta(days=DAYS)).astimezone(UTC),
            only_available=True,
            limit=SLOTS_PER_QUERY,
        ),
    )
    counts = Counter(slot.starts_at.astimezone(page.tz).date() for slot in free)
    # The query stops at SLOTS_PER_QUERY: later days are not counted.
    counted_until = (
        free[-1].starts_at.astimezone(page.tz).date() if len(free) == SLOTS_PER_QUERY else None
    )

    selected = parse_day(day)
    if selected not in days:
        selected = next((d for d in days if counts[d]), first)
    assert selected is not None  # noqa: S101 - for mypy: falls back to `first`
    day_start = midnight(selected, page.tz)
    slots, _ = await catalog.list_slots(
        rid,
        SlotFilters(
            date_from=day_start.astimezone(UTC),
            date_to=(day_start + timedelta(days=1)).astimezone(UTC),
            limit=SLOTS_PER_QUERY,
        ),
    )

    mine: set[int] = set()
    if page.user is not None:
        booked = await page.container.bookings.list_for_user(
            user_id=page.user.user_id, status=BookingStatus.ACTIVE, limit=200, offset=0
        )
        mine = {b.slot.id for b in booked.items}

    return page.render(
        "resource.html",
        resource=resource,
        days=days,
        counts=counts,
        counted_until=counted_until,
        selected=selected,
        slots=[
            (slot, slot.id in mine, seat_dots(slot, slot.id in mine), _new_key()) for slot in slots
        ],
        error=error_text(error),
    )


@router.post("/book")
async def book(page: PageDep) -> Response:
    form = await page.form()
    rid = parse_id(form.get("resource_id"))
    slot_id = parse_id(form.get("slot_id"))
    selected = parse_day(form.get("day"))
    if rid is None or slot_id is None:
        return page.redirect("/")
    back = f"/resources/{rid}" + (f"?day={selected.isoformat()}" if selected else "")
    joiner = "&" if selected else "?"
    if page.user is None:
        return page.redirect(sign_in_url(back))
    user = page.user
    if page.container.settings.email_verification_required and not user.email_verified:
        return page.redirect(f"{back}{joiner}error=email_not_verified")
    key = form.get("idempotency_key", "")
    try:
        rate = Rate(page.container.settings.booking_rate_per_minute, 60)
        await page.container.limiter.check("booking", str(user.user_id), rate)
        result = await page.container.bookings.book(
            user_id=user.user_id,
            slot_id=slot_id,
            idempotency_key=key if IDEMPOTENCY_KEY.fullmatch(key) else None,
        )
    except AppError as exc:
        return page.redirect(f"{back}{joiner}error={error_key(exc)}")
    return page.redirect(f"/bookings?booked={result.booking.id}")


@router.get("/bookings")
async def my_bookings(page: PageDep, booked: str = "", error: str = "") -> Response:
    user = page.require_user()
    container = page.container
    found = await container.bookings.list_for_user(
        user_id=user.user_id, status=None, limit=200, offset=0
    )
    resources, _ = await container.catalog.list_resources(limit=200, offset=0)
    names = {r.id: r.name for r in resources}
    now = datetime.now(UTC)
    upcoming = sorted(
        (b for b in found.items if b.status is BookingStatus.ACTIVE and b.slot.starts_at > now),
        key=lambda b: b.slot.starts_at,
    )
    upcoming_ids = {b.id for b in upcoming}
    history = sorted(
        (b for b in found.items if b.id not in upcoming_ids),
        key=lambda b: b.slot.starts_at,
        reverse=True,
    )[:30]
    new_id = parse_id(booked)
    return page.render(
        "bookings.html",
        upcoming=upcoming,
        history=history,
        names=names,
        new_id=new_id,
        notice="booked" if new_id else None,
        error=error_text(error),
        now=now,
    )


@router.post("/bookings/{booking_id}/cancel")
async def cancel(page: PageDep, booking_id: str) -> Response:
    await page.form()
    if page.user is None:
        return page.redirect(sign_in_url("/bookings"))
    user = page.user
    bid = parse_id(booking_id)
    if bid is None:
        return page.redirect("/bookings?error=booking_not_found")
    try:
        # As the owner only: the pages never act with administrator rights.
        actor = dataclasses.replace(user, is_admin=False)
        await page.container.bookings.cancel(booking_id=bid, actor=actor)
    except AppError as exc:
        return page.redirect(f"/bookings?error={error_key(exc)}")
    return page.redirect("/bookings?notice=cancelled")
