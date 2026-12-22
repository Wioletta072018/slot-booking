from __future__ import annotations

from typing import ClassVar


class AppError(Exception):
    status_code: ClassVar[int] = 400
    code: ClassVar[str] = "bad_request"
    message: ClassVar[str] = "Bad request"

    def __init__(self, message: str | None = None, *, retry_after: int | None = None) -> None:
        self.detail = message or self.message
        self.headers: dict[str, str] = {}
        if retry_after is not None:
            self.headers["Retry-After"] = str(max(retry_after, 1))
        super().__init__(self.detail)


class AuthenticationError(AppError):
    status_code = 401
    code = "invalid_token"
    message = "Could not validate credentials"


class InvalidCredentialsError(AuthenticationError):
    code = "invalid_credentials"
    message = "Incorrect email or password"


class InvalidTokenError(AuthenticationError):
    pass


class InvalidOtpError(AuthenticationError):
    code = "invalid_otp"
    message = "Invalid or already used one-time code"


class PermissionDeniedError(AppError):
    status_code = 403
    code = "permission_denied"
    message = "Not enough permissions"


class AccountDisabledError(PermissionDeniedError):
    code = "account_disabled"
    message = "Account is disabled"


class MfaRequiredError(PermissionDeniedError):
    code = "mfa_required"
    message = "This action requires a session confirmed with a one-time code"


class EmailNotVerifiedError(PermissionDeniedError):
    code = "email_not_verified"
    message = "Confirm your e-mail address first"


class MfaEnrollmentRequiredError(PermissionDeniedError):
    code = "mfa_enrollment_required"
    message = "Administrators must enable two-factor authentication first"


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    message = "Not found"


class ResourceNotFoundError(NotFoundError):
    code = "resource_not_found"
    message = "Resource not found"


class SlotNotFoundError(NotFoundError):
    code = "slot_not_found"
    message = "Slot not found"


class BookingNotFoundError(NotFoundError):
    code = "booking_not_found"
    message = "Booking not found"


class UserNotFoundError(NotFoundError):
    code = "user_not_found"
    message = "User not found"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"
    message = "Conflict"


class EmailTakenError(ConflictError):
    code = "email_taken"
    message = "User with this email already exists"


class ResourceNameTakenError(ConflictError):
    code = "resource_name_taken"
    message = "Resource with this name already exists"


class SlotOverlapError(ConflictError):
    code = "slot_overlap"
    message = "Slot overlaps with an existing slot of this resource"


class SlotFullError(ConflictError):
    code = "slot_full"
    message = "Slot is fully booked"


class SlotInPastError(ConflictError):
    code = "slot_in_past"
    message = "Slot has already started"


class SlotHasBookingsError(ConflictError):
    code = "slot_has_bookings"
    message = "Slot has active bookings"


class CapacityBelowBookedError(ConflictError):
    code = "capacity_below_booked"
    message = "Capacity cannot be lower than the number of active bookings"


class AlreadyBookedError(ConflictError):
    code = "already_booked"
    message = "You already have an active booking for this slot"


class BookingAlreadyCancelledError(ConflictError):
    code = "booking_already_cancelled"
    message = "Booking is already cancelled"


class CannotModifySelfError(ConflictError):
    code = "cannot_modify_self"
    message = "Admins cannot ban, demote or delete themselves"


class MfaAlreadyEnabledError(ConflictError):
    code = "mfa_already_enabled"
    message = "Two-factor authentication is already enabled"


class InvalidActionTokenError(AppError):
    code = "invalid_or_expired_token"
    message = "The link is invalid, expired or was already used"


class EmailAlreadyVerifiedError(ConflictError):
    code = "email_already_verified"
    message = "The e-mail address is already confirmed"


class WeakPasswordError(AppError):
    status_code = 422
    code = "weak_password"
    message = "The password is too weak"


class IdempotencyKeyReusedError(AppError):
    status_code = 422
    code = "idempotency_key_reused"
    message = "Idempotency-Key was already used with a different request"


class RateLimitedError(AppError):
    status_code = 429
    code = "rate_limited"
    message = "Too many requests"


class AccountLockedError(RateLimitedError):
    code = "too_many_failed_logins"
    message = "Too many failed login attempts, try again later"


class ServiceUnavailableError(AppError):
    status_code = 503
    code = "service_busy"
    message = "Service is temporarily overloaded, retry shortly"

    def __init__(self, message: str | None = None, *, retry_after: int = 1) -> None:
        super().__init__(message, retry_after=retry_after)


class DependencyUnavailableError(ServiceUnavailableError):
    code = "dependency_unavailable"
    message = "A dependency is temporarily unavailable"


class PoolExhaustedError(ServiceUnavailableError):
    code = "db_pool_exhausted"
    message = "Service is overloaded, retry shortly"


class QueryTimeoutError(ServiceUnavailableError):
    code = "query_timeout"
    message = "Request took too long, retry shortly"


class OverloadedError(ServiceUnavailableError):
    code = "overloaded"
    message = "Server is at capacity, retry shortly"


class RequestTimeoutError(ServiceUnavailableError):
    code = "request_timeout"
    message = "Request timed out"


class CommitOutcomeUnknownError(ServiceUnavailableError):
    code = "commit_outcome_unknown"
    message = (
        "The connection was lost while committing; the change may or may not have been "
        "applied. Retry with the same Idempotency-Key, or check the current state"
    )
