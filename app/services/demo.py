from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.passwords import hash_password_async
from app.models import Booking, BookingStatus, Resource, Slot, User

DEMO_DOMAIN = "demo.example.com"
DEMO_PASSWORD = "demo-password-2026"  # noqa: S105 - published on purpose, demo only
LOCAL_TIME = timezone(timedelta(hours=1), "CET")  # fixed offset: no tzdata needed
HISTORY_DAYS = 7
BATCH = 1000


@dataclass(frozen=True, slots=True)
class Kind:
    """How a resource is booked: slot length, seats, opening hours, popular hours."""

    minutes: int
    capacity: int
    starts: Sequence[time]
    weekdays: frozenset[int]  # 0 = Monday
    peak_hours: frozenset[int]
    demand: float  # share of seats taken in an ordinary hour


def _every(start: int, end: int, minutes: int, skip: frozenset[int] = frozenset()) -> list[time]:
    times, at = [], start * 60
    while at + minutes <= end * 60:
        if at // 60 not in skip:
            times.append(time(at // 60, at % 60))
        at += minutes
    return times


WORKDAYS = frozenset(range(5))
EVERY_DAY = frozenset(range(7))

ROOM = Kind(60, 1, _every(9, 18, 60), WORKDAYS, frozenset({10, 11, 14, 15}), 0.45)
BOOTH = Kind(30, 1, _every(9, 18, 30), WORKDAYS, frozenset({10, 11, 16}), 0.35)
DOCTOR = Kind(30, 1, _every(8, 16, 30, skip=frozenset({12})), WORKDAYS, frozenset({8, 9, 15}), 0.6)
COURT = Kind(60, 1, _every(7, 22, 60), EVERY_DAY, frozenset({7, 18, 19, 20}), 0.4)
CLASS = Kind(60, 16, [time(7, 30), time(12, 15), time(18, 30)], EVERY_DAY, frozenset({18}), 0.55)
SPIN = Kind(45, 20, [time(7, 0), time(19, 0)], WORKDAYS, frozenset({19}), 0.6)
WORKSHOP = Kind(180, 8, [time(11, 0)], frozenset({5}), frozenset({11}), 0.8)

CATALOG: list[tuple[str, str, Kind]] = [
    ("Meeting room Aurora", "Coworking, 2nd floor. 4 seats, TV, whiteboard.", ROOM),
    ("Meeting room Borealis", "Coworking, 2nd floor. 8 seats, video conferencing.", ROOM),
    ("Meeting room Cassiopeia", "Coworking, 3rd floor. 12 seats, projector.", ROOM),
    ("Phone booth 1", "Coworking, 2nd floor. One person, soundproof.", BOOTH),
    ("Phone booth 2", "Coworking, 3rd floor. One person, soundproof.", BOOTH),
    ("Dr. Anna Weber, general practitioner", "Clinic, room 101. 30-minute visits.", DOCTOR),
    ("Dr. Lukas Novak, dentist", "Clinic, room 204. 30-minute visits.", DOCTOR),
    ("Dr. Sofia Rossi, physiotherapist", "Clinic, room 110. 30-minute sessions.", DOCTOR),
    ("Dr. Mateo Garcia, dermatologist", "Clinic, room 305. 30-minute visits.", DOCTOR),
    ("Tennis court 1 (clay)", "Sports club, outdoor, lights until 22:00.", COURT),
    ("Tennis court 2 (hard)", "Sports club, indoor.", COURT),
    ("Padel court", "Sports club, indoor, rackets for rent.", COURT),
    ("Squash court", "Sports club, basement.", COURT),
    ("Yoga flow, studio A", "Group class, mats provided. Up to 16 people.", CLASS),
    ("Pilates, studio B", "Group class. Up to 16 people.", CLASS),
    ("Spinning, cycle room", "Group class, 45 minutes. Up to 20 people.", SPIN),
    ("Pottery workshop", "Saturdays, 3 hours, materials included. Up to 8 people.", WORKSHOP),
]

FIRST_NAMES = [
    "Emma",
    "Liam",
    "Olivia",
    "Noah",
    "Mia",
    "Lukas",
    "Sofia",
    "Mateo",
    "Anna",
    "Elias",
    "Lea",
    "Jonas",
    "Clara",
    "Felix",
    "Ida",
    "Leon",
    "Nora",
    "Oskar",
    "Ella",
    "Paul",
    "Lina",
    "Max",
    "Alma",
    "Hugo",
    "Marta",
    "Erik",
    "Zoe",
    "Adam",
    "Julia",
    "Theo",
    "Iris",
    "Jan",
    "Eva",
    "Milan",
    "Lara",
    "Tom",
    "Ava",
    "Nils",
    "Maja",
    "Luca",
]
LAST_NAMES = [
    "Schmidt",
    "Muller",
    "Weber",
    "Novak",
    "Rossi",
    "Garcia",
    "Martin",
    "Bernard",
    "Dubois",
    "Jensen",
    "Nielsen",
    "Hansen",
    "Kowalski",
    "Nowak",
    "Horvat",
    "Kovacs",
    "Silva",
    "Santos",
    "Ferrari",
    "Bianchi",
    "Moreau",
    "Laurent",
    "Fischer",
    "Wagner",
    "Becker",
    "Hoffmann",
    "Lindqvist",
    "Berg",
    "Virtanen",
    "Korhonen",
]


class DemoDataError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class DemoSummary:
    users: int
    resources: int
    slots: int
    bookings: int
    cancelled: int
    full_slots: int


async def seed_demo(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    users: int = 150,
    days: int = 14,
    seed: int = 2026,
    today: date | None = None,
) -> DemoSummary:
    """Creates the demo data. Refuses if it is already there: remove it first."""
    rng = random.Random(seed)  # noqa: S311 - repeatable demo data, not security
    today = today or datetime.now(LOCAL_TIME).date()
    now = datetime.now(UTC)
    password_hash = await hash_password_async(DEMO_PASSWORD)

    async with session_factory() as session, session.begin():
        names = [name for name, _, _ in CATALOG]
        existing = await session.scalar(
            select(func.count()).select_from(Resource).where(Resource.name.in_(names))
        )
        if existing:
            raise DemoDataError("demo data is already loaded: remove it first (--remove)")

        user_ids = await _create_users(session, rng, users, password_hash, now)
        bookers = list(
            await session.scalars(
                select(User.id).where(User.id.in_(user_ids), User.is_active.is_(True))
            )
        )
        resource_ids = list(
            await session.scalars(
                insert(Resource).returning(Resource.id),
                [{"name": name, "description": text} for name, text, _ in CATALOG],
            )
        )
        totals = {"slots": 0, "bookings": 0, "cancelled": 0, "full": 0}
        for resource_id, (_, _, kind) in zip(resource_ids, CATALOG, strict=True):
            await _fill_resource(session, rng, resource_id, kind, bookers, today, days, now, totals)

    return DemoSummary(
        users=len(user_ids),
        resources=len(resource_ids),
        slots=totals["slots"],
        bookings=totals["bookings"],
        cancelled=totals["cancelled"],
        full_slots=totals["full"],
    )


async def remove_demo(session_factory: async_sessionmaker[AsyncSession]) -> list[int]:
    """Deletes demo users and demo resources (with their slots and bookings). Returns
    the ids of the removed resources, for cache invalidation."""
    names = [name for name, _, _ in CATALOG]
    async with session_factory() as session, session.begin():
        resource_ids = list(
            await session.scalars(
                delete(Resource).where(Resource.name.in_(names)).returning(Resource.id)
            )
        )
        await session.execute(delete(User).where(User.email.like(f"%@{DEMO_DOMAIN}")))
    return resource_ids


async def _create_users(
    session: AsyncSession, rng: random.Random, count: int, password_hash: str, now: datetime
) -> list[int]:
    rows = []
    for n in range(count):
        first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
        created = now - timedelta(days=rng.uniform(1, 90))
        rows.append(
            {
                "email": f"{first}.{last}.{n + 1}@{DEMO_DOMAIN}".lower(),
                "hashed_password": password_hash,
                "created_at": created,
                "email_verified_at": (
                    created + timedelta(minutes=rng.uniform(1, 600)) if rng.random() < 0.9 else None
                ),
                "last_login_at": now - timedelta(hours=rng.uniform(1, 24 * 14)),
                "is_active": rng.random() > 0.02,
            }
        )
    ids: list[int] = []
    for start in range(0, len(rows), BATCH):
        ids += await session.scalars(insert(User).returning(User.id), rows[start : start + BATCH])
    return ids


async def _fill_resource(
    session: AsyncSession,
    rng: random.Random,
    resource_id: int,
    kind: Kind,
    user_ids: list[int],
    today: date,
    days: int,
    now: datetime,
    totals: dict[str, int],
) -> None:
    slots: list[dict[str, object]] = []
    plans: list[list[dict[str, object]]] = []
    for offset in range(-HISTORY_DAYS, days):
        day = today + timedelta(days=offset)
        if day.weekday() not in kind.weekdays:
            continue
        for start in kind.starts:
            starts_at = datetime.combine(day, start, LOCAL_TIME).astimezone(UTC)
            plan = _plan_bookings(rng, kind, user_ids, starts_at, now)
            active = sum(b["status"] == BookingStatus.ACTIVE for b in plan)
            slots.append(
                {
                    "resource_id": resource_id,
                    "starts_at": starts_at,
                    "ends_at": starts_at + timedelta(minutes=kind.minutes),
                    "capacity": kind.capacity,
                    "booked_count": active,
                }
            )
            plans.append(plan)
            totals["full"] += active == kind.capacity

    slot_ids: list[int] = []
    for start_at in range(0, len(slots), BATCH):
        slot_ids += await session.scalars(
            insert(Slot).returning(Slot.id), slots[start_at : start_at + BATCH]
        )
    bookings = [
        {**booking, "slot_id": slot_id}
        for slot_id, plan in zip(slot_ids, plans, strict=True)
        for booking in plan
    ]
    for start_at in range(0, len(bookings), BATCH):
        await session.execute(insert(Booking), bookings[start_at : start_at + BATCH])
    totals["slots"] += len(slot_ids)
    totals["bookings"] += len(bookings)
    totals["cancelled"] += sum(b["status"] == BookingStatus.CANCELLED for b in bookings)


def _plan_bookings(
    rng: random.Random, kind: Kind, user_ids: list[int], starts_at: datetime, now: datetime
) -> list[dict[str, object]]:
    """Bookings of one slot: `taken` active ones plus the cancellations before them.
    Different people each, as the unique index requires."""
    taken = _seats_taken(rng, kind, starts_at, now)
    plan: list[dict[str, object]] = []
    active = 0
    for user_id in rng.sample(user_ids, min(len(user_ids), taken + 3)):
        if active == taken:
            break
        created = starts_at - timedelta(hours=rng.uniform(2, 24 * 10))
        created = min(created, now - timedelta(minutes=rng.uniform(1, 600)))
        cancelled = rng.random() < 0.12
        plan.append(
            {
                "user_id": user_id,
                "status": BookingStatus.CANCELLED if cancelled else BookingStatus.ACTIVE,
                "created_at": created,
                "cancelled_at": (
                    min(created + timedelta(hours=rng.uniform(1, 48)), now) if cancelled else None
                ),
            }
        )
        active += not cancelled
    return plan


def _seats_taken(rng: random.Random, kind: Kind, starts_at: datetime, now: datetime) -> int:
    hour = starts_at.astimezone(LOCAL_TIME).hour
    demand = kind.demand * (1.6 if hour in kind.peak_hours else 1.0)
    days_ahead = (starts_at - now).total_seconds() / 86400
    if days_ahead > 0:  # later dates are still filling up
        demand *= max(0.15, 1 - days_ahead / 14)
    demand = min(1.0, demand * rng.uniform(0.6, 1.4))
    return sum(rng.random() < demand for _ in range(kind.capacity))
