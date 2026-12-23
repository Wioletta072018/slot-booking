from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status

from app.api.deps import ContainerDep, CurrentUser, PathId, VerifiedUser, limit_booking
from app.core.errors import AppError
from app.core.metrics import BOOKINGS
from app.models import BookingStatus
from app.schemas.booking import BookingCreate, BookingRead
from app.schemas.common import MAX_OFFSET, ErrorResponse, Page

router = APIRouter(prefix="/bookings", tags=["bookings"])

IdempotencyKeyHeader = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9_\-:.]+$",
        description="Retrying with the same key returns the original result instead "
        "of creating a second booking. Use a UUID per user action.",
    ),
]


@router.post(
    "",
    response_model=BookingRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(limit_booking)],
    responses={
        403: {"model": ErrorResponse, "description": "email_not_verified"},
        404: {"model": ErrorResponse, "description": "Slot not found"},
        409: {"model": ErrorResponse, "description": "slot_full / slot_in_past / already_booked"},
        422: {"description": "Validation error or idempotency_key_reused"},
        429: {"model": ErrorResponse},
        503: {"model": ErrorResponse, "description": "Retry with the same Idempotency-Key"},
    },
)
async def create_booking(
    data: BookingCreate,
    response: Response,
    container: ContainerDep,
    user: VerifiedUser,
    idempotency_key: IdempotencyKeyHeader = None,
) -> BookingRead:
    """Race-safe: N parallel requests for the last seat -> exactly one `201`."""
    try:
        result = await container.bookings.book(
            user_id=user.user_id, slot_id=data.slot_id, idempotency_key=idempotency_key
        )
    except AppError as exc:
        BOOKINGS.labels(exc.code).inc()
        raise
    BOOKINGS.labels("replayed" if result.replayed else "created").inc()
    if result.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return result.booking


@router.get("/me", response_model=Page[BookingRead])
async def my_bookings(
    container: ContainerDep,
    user: CurrentUser,
    status_: Annotated[BookingStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
) -> Page[BookingRead]:
    return await container.bookings.list_for_user(
        user_id=user.user_id, status=status_, limit=limit, offset=offset
    )


@router.post(
    "/{booking_id}/cancel",
    response_model=BookingRead,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def cancel_booking(
    booking_id: PathId, container: ContainerDep, user: CurrentUser
) -> BookingRead:
    """Owner or admin (admin cancellations are audited)."""
    return await container.bookings.cancel(booking_id=booking_id, actor=user)
