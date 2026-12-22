from __future__ import annotations

import socket

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.errors import (
    AlreadyBookedError,
    AppError,
    CapacityBelowBookedError,
    EmailTakenError,
    ResourceNameTakenError,
    ResourceNotFoundError,
    SlotOverlapError,
)

CONSTRAINT_ERRORS: dict[str, type[AppError]] = {
    "uq_users_email": EmailTakenError,
    "uq_resources_name": ResourceNameTakenError,
    "ex_slots_no_overlap": SlotOverlapError,
    "fk_slots_resource_id_resources": ResourceNotFoundError,
    "uq_bookings_active_slot_user": AlreadyBookedError,
    "ck_slots_booked_within_capacity": CapacityBelowBookedError,
}

RETRYABLE_SQLSTATES = frozenset(
    {
        "40001",  # serialization_failure
        "40P01",  # deadlock_detected
        "55P03",  # lock_not_available (lock_timeout)
        "57P01",  # admin_shutdown (server restarting / failover)
        "57P02",  # crash_shutdown
        "57P03",  # cannot_connect_now (starting up / in recovery)
        "25006",  # read_only_sql_transaction: we reached a demoted ex-primary
        "08000",
        "08001",
        "08003",
        "08004",
        "08006",  # connection exceptions
    }
)
# The connection is unusable or points at the wrong node.
INVALIDATING_SQLSTATES = frozenset({"25006", "57P01", "57P02", "57P03"})
# With these errors the server has rolled the transaction back.
ROLLED_BACK_SQLSTATES = frozenset({"40001", "40P01", "55P03", "25006"})
QUERY_CANCELED = "57014"  # statement_timeout

CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionError,
    TimeoutError,
    socket.gaierror,
)

DB_ERRORS: tuple[type[BaseException], ...] = (DBAPIError, *CONNECTION_ERRORS)


def sqlstate_of(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        code = getattr(candidate, "sqlstate", None)
        if code:
            return str(code)
    return None


def constraint_name(exc: IntegrityError) -> str | None:
    for candidate in (exc.orig, getattr(exc.orig, "__cause__", None)):
        name = getattr(candidate, "constraint_name", None)
        if name:
            return str(name)
    return None


def translate_integrity_error(exc: IntegrityError) -> AppError | None:
    error = CONSTRAINT_ERRORS.get(constraint_name(exc) or "")
    return error() if error else None


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, DBAPIError):
        if exc.connection_invalidated or sqlstate_of(exc) in RETRYABLE_SQLSTATES:
            return True
        cause = getattr(exc.orig, "__cause__", None)
        return isinstance(cause, CONNECTION_ERRORS)
    return isinstance(exc, CONNECTION_ERRORS)


def needs_reconnect(exc: BaseException) -> bool:
    return isinstance(exc, DBAPIError) and sqlstate_of(exc) in INVALIDATING_SQLSTATES
