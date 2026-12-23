from __future__ import annotations

from app.core.errors import AppError

NOTICES = {
    "welcome": "Your account is ready. We sent you a link to confirm your e-mail.",
    "signed_out": "You are signed out.",
    "signed_out_everywhere": "You are signed out on every device.",
    "password_changed": "Password changed. Your other devices are signed out.",
    "mfa_on": "Two-factor authentication is on. Your other devices are signed out.",
    "verification_sent": "We sent a new confirmation link. Check your inbox.",
    "cancelled": "Booking cancelled. The seat is free again.",
    "account_deleted": "Your account and your bookings are deleted.",
    "booked": "Booked. See you there.",
}

ERRORS = {
    "invalid_credentials": "Wrong e-mail or password.",
    "too_many_failed_logins": (
        "Too many failed attempts. Try again in 15 minutes, or reset your password."
    ),
    "rate_limited": "Too many attempts. Wait a minute and try again.",
    "account_disabled": "This account is blocked. Contact the administrator.",
    "invalid_otp": "That code didn't work. Codes change every 30 seconds: enter the current one.",
    "invalid_token": "Your sign-in expired. Sign in again.",
    "email_taken": "An account with this e-mail already exists. Sign in or reset your password.",
    "weak_password": "Choose a stronger password.",
    "slot_full": "No seats left at this time. Choose another one.",
    "already_booked": "You already have a booking for this time.",
    "slot_in_past": "This time has already started.",
    "slot_not_found": "This time is no longer on the schedule.",
    "email_not_verified": "Confirm your e-mail first: open the link we sent you.",
    "booking_not_found": "Booking not found.",
    "booking_already_cancelled": "This booking is already cancelled.",
    "invalid_or_expired_token": "This link is invalid, already used or expired. Request a new one.",
    "mfa_already_enabled": "Two-factor authentication is already on.",
    "email_already_verified": "Your e-mail is already confirmed.",
    "form_expired": "The form expired. Reload the page and try again.",
    "challenge_expired": "Signing in took too long. Enter your password again.",
    "busy": "The service is busy right now. Try again in a few seconds.",
}

BUSY = ERRORS["busy"]


def explain(exc: AppError) -> str:
    if exc.code in ERRORS and exc.code != "weak_password":
        return ERRORS[exc.code]
    if exc.status_code == 503:
        return BUSY
    return exc.detail


def error_text(code: str | None) -> str | None:
    return ERRORS.get(code) if code else None


def error_key(exc: AppError) -> str:
    """For ``?error=``: a known key, never the text of the exception."""
    if exc.code in ERRORS:
        return exc.code
    return (
        "busy" if exc.status_code == 503 else "rate_limited" if exc.status_code == 429 else "busy"
    )
