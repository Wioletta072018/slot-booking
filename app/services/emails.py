from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlencode

from app.core.config import Settings
from app.repositories.unit_of_work import UnitOfWork


class Emails:
    def __init__(self, settings: Settings, wake_sender: Callable[[], None]) -> None:
        self._base = settings.public_base_url
        self._app = settings.app_name
        self._reset_minutes = settings.password_reset_ttl_minutes
        self._verify_hours = settings.email_verification_ttl_hours
        self._wake = wake_sender

    def _link(self, path: str, token: str) -> str:
        return f"{self._base}{path}?{urlencode({'token': token})}"

    def _enqueue(self, uow: UnitOfWork, to: str, subject: str, body: str) -> None:
        uow.outbox.enqueue(recipient=to, subject=f"{self._app}: {subject}", body=body)

        async def wake() -> None:
            self._wake()

        uow.after_commit(wake)

    def verification(self, uow: UnitOfWork, to: str, token: str) -> None:
        self._enqueue(
            uow,
            to,
            "confirm your e-mail address",
            f"Confirm your e-mail address for {self._app}:\n\n"
            f"{self._link('/account/verify-email', token)}\n\n"
            f"The link is valid for {self._verify_hours} hours. If you did not sign up, "
            "ignore this message.\n",
        )

    def password_reset(self, uow: UnitOfWork, to: str, token: str) -> None:
        self._enqueue(
            uow,
            to,
            "reset your password",
            f"Someone asked to reset the password of your {self._app} account.\n\n"
            f"{self._link('/account/reset-password', token)}\n\n"
            f"The link works once and for {self._reset_minutes} minutes. If it wasn't you, "
            "ignore this message: your password stays the same.\n",
        )

    def password_changed(self, uow: UnitOfWork, to: str) -> None:
        self._enqueue(
            uow,
            to,
            "your password was changed",
            f"The password of your {self._app} account was just changed and all other "
            "sessions were signed out.\n\nIf it wasn't you, reset your password at once "
            f"({self._base}) and contact the administrator.\n",
        )

    def account_deleted(self, uow: UnitOfWork, to: str) -> None:
        self._enqueue(
            uow,
            to,
            "your account was deleted",
            f"Your {self._app} account and its bookings were deleted at your request.\n",
        )
