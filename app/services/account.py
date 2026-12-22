from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.cache import Cache, slots_ns
from app.core.config import Settings
from app.core.errors import (
    EmailAlreadyVerifiedError,
    InvalidActionTokenError,
    InvalidCredentialsError,
    UserNotFoundError,
    WeakPasswordError,
)
from app.core.passwords import hash_password_async, password_problem, verify_password_async
from app.core.ratelimit import LoginGuard, Rate, RateLimiter
from app.core.tokens import hash_refresh_token, new_action_token
from app.models import AuditAction, TokenPurpose
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork
from app.services.auth import ClientInfo, Principal, normalize_email
from app.services.bookings import release_all_seats
from app.services.emails import Emails

RESET_REQUESTS_PER_EMAIL = Rate(3, 3600)
VERIFICATION_EMAILS_PER_USER = Rate(3, 3600)


class AccountService:
    def __init__(
        self,
        *,
        tx: TransactionRunner,
        reads: TransactionRunner,
        emails: Emails,
        limiter: RateLimiter,
        guard: LoginGuard,
        cache: Cache,
        settings: Settings,
    ) -> None:
        self._tx = tx
        self._reads = reads
        self._emails = emails
        self._limiter = limiter
        self._guard = guard
        self._cache = cache
        self._reset_ttl = timedelta(minutes=settings.password_reset_ttl_minutes)
        self._verify_ttl = timedelta(hours=settings.email_verification_ttl_hours)

    async def issue_verification(self, uow: UnitOfWork, user_id: int, email: str) -> None:
        token, token_hash = new_action_token()
        await uow.tokens.invalidate(user_id, TokenPurpose.VERIFY_EMAIL)
        await uow.tokens.add(
            token_hash=token_hash,
            user_id=user_id,
            purpose=TokenPurpose.VERIFY_EMAIL,
            expires_at=datetime.now(UTC) + self._verify_ttl,
        )
        self._emails.verification(uow, email, token)

    async def resend_verification(self, principal: Principal) -> None:
        if principal.email_verified:
            raise EmailAlreadyVerifiedError()
        await self._limiter.check(
            "verification-email", str(principal.user_id), VERIFICATION_EMAILS_PER_USER
        )
        await self._tx(lambda uow: self.issue_verification(uow, principal.user_id, principal.email))

    async def verify_email(self, token: str, client: ClientInfo) -> None:
        token_hash = hash_refresh_token(token)

        async def work(uow: UnitOfWork) -> None:
            user_id = await uow.tokens.consume(token_hash, TokenPurpose.VERIFY_EMAIL)
            if user_id is None:
                raise InvalidActionTokenError()
            if await uow.users.mark_email_verified(user_id):
                uow.audit.record(
                    AuditAction.EMAIL_VERIFIED,
                    actor_id=user_id,
                    target_type="user",
                    target_id=user_id,
                    ip=client.ip,
                )

        await self._tx(work)

    async def request_password_reset(self, email: str, client: ClientInfo) -> None:
        """Sends a reset link if the account exists. Answers the same either way."""
        email = normalize_email(email)
        identity = hashlib.sha256(email.encode()).hexdigest()[:32]
        decision = await self._limiter.decide("password-reset", identity, RESET_REQUESTS_PER_EMAIL)
        if not decision.allowed:
            return
        token, token_hash = new_action_token()

        async def work(uow: UnitOfWork) -> None:
            user = await uow.users.get_by_email(email)
            if user is None or not user.is_active:
                return
            await uow.tokens.invalidate(user.id, TokenPurpose.RESET_PASSWORD)
            await uow.tokens.add(
                token_hash=token_hash,
                user_id=user.id,
                purpose=TokenPurpose.RESET_PASSWORD,
                expires_at=datetime.now(UTC) + self._reset_ttl,
            )
            self._emails.password_reset(uow, user.email, token)
            uow.audit.record(
                AuditAction.PASSWORD_RESET_REQUESTED,
                actor_id=user.id,
                target_type="user",
                target_id=user.id,
                ip=client.ip,
            )

        await self._tx(work)

    async def reset_password(self, token: str, new_password: str, client: ClientInfo) -> None:
        """Sets a new password with a link from the e-mail. Signs out every session and
        confirms the e-mail address: the link proves access to the mailbox."""
        token_hash = hash_refresh_token(token)
        found = await self._reads(
            lambda uow: uow.tokens.peek(token_hash, TokenPurpose.RESET_PASSWORD)
        )
        if found is None:
            raise InvalidActionTokenError()
        _, email = found
        problem = password_problem(new_password, email)
        if problem:
            raise WeakPasswordError(problem)
        hashed = await hash_password_async(new_password)

        async def work(uow: UnitOfWork) -> None:
            user_id = await uow.tokens.consume(token_hash, TokenPurpose.RESET_PASSWORD)
            user = await uow.users.lock(user_id) if user_id is not None else None
            if user is None or not user.is_active:
                raise InvalidActionTokenError()
            await uow.users.set_password(user.id, hashed)
            await uow.users.mark_email_verified(user.id)
            await uow.tokens.invalidate(user.id, TokenPurpose.RESET_PASSWORD)
            await uow.sessions.revoke_all(user.id, "password_reset")
            uow.audit.record(
                AuditAction.PASSWORD_RESET,
                actor_id=user.id,
                target_type="user",
                target_id=user.id,
                ip=client.ip,
            )
            self._emails.password_changed(uow, user.email)

        await self._tx(work)
        await self._guard.reset(email)

    async def change_password(
        self, principal: Principal, current: str, new: str, client: ClientInfo
    ) -> None:
        """Signs out every other session of the account."""
        await self._check_password(principal, current)
        problem = password_problem(new, principal.email)
        if problem:
            raise WeakPasswordError(problem)
        hashed = await hash_password_async(new)

        async def work(uow: UnitOfWork) -> None:
            await uow.users.set_password(principal.user_id, hashed)
            await uow.sessions.revoke_all(
                principal.user_id, "password_changed", keep=principal.session_id
            )
            uow.audit.record(
                AuditAction.PASSWORD_CHANGED,
                actor_id=principal.user_id,
                target_type="user",
                target_id=principal.user_id,
                ip=client.ip,
            )
            self._emails.password_changed(uow, principal.email)

        await self._tx(work)

    async def export(self, principal: Principal) -> dict[str, Any]:
        """Everything stored about the caller (GDPR art. 15 and 20)."""

        async def work(uow: UnitOfWork) -> dict[str, Any]:
            user = await uow.users.get(principal.user_id)
            if user is None:
                raise UserNotFoundError()
            bookings, _ = await uow.bookings.page_for_user(
                user_id=user.id, status=None, limit=10_000, offset=0
            )
            sessions = await uow.sessions.for_user(user.id)
            audit, _ = await uow.audit.page(action=None, actor_id=user.id, limit=10_000, offset=0)
            return {
                "exported_at": datetime.now(UTC).isoformat(),
                "user": {
                    "id": user.id,
                    "email": user.email,
                    "created_at": user.created_at.isoformat(),
                    "email_verified_at": _iso(user.email_verified_at),
                    "last_login_at": _iso(user.last_login_at),
                    "two_factor_enabled": user.mfa_enabled,
                },
                "bookings": [
                    {
                        "id": b.id,
                        "status": b.status.value,
                        "created_at": b.created_at.isoformat(),
                        "cancelled_at": _iso(b.cancelled_at),
                        "slot": {
                            "id": b.slot.id,
                            "resource_id": b.slot.resource_id,
                            "starts_at": b.slot.starts_at.isoformat(),
                            "ends_at": b.slot.ends_at.isoformat(),
                        },
                    }
                    for b in bookings
                ],
                "sessions": [
                    {
                        "created_at": s.created_at.isoformat(),
                        "expires_at": s.expires_at.isoformat(),
                        "revoked_at": _iso(s.revoked_at),
                        "ip": s.ip,
                        "user_agent": s.user_agent,
                    }
                    for s in sessions
                ],
                "activity": [
                    {
                        "at": a.created_at.isoformat(),
                        "action": a.action,
                        "ip": a.ip,
                    }
                    for a in audit
                ],
            }

        return await self._reads(work)

    async def delete_account(self, principal: Principal, password: str, client: ClientInfo) -> None:
        """Deletes the caller's account and bookings after checking the password. The
        audit log keeps only the numeric id of the deleted user."""
        await self._check_password(principal, password)

        async def work(uow: UnitOfWork) -> set[int]:
            user = await uow.users.lock(principal.user_id)
            if user is None:
                raise UserNotFoundError()
            resource_ids = await release_all_seats(uow, user.id)
            await uow.users.delete(user.id)
            uow.audit.record(
                AuditAction.ACCOUNT_DELETED,
                actor_id=user.id,
                target_type="user",
                target_id=user.id,
                ip=client.ip,
            )
            self._emails.account_deleted(uow, user.email)
            return resource_ids

        resource_ids = await self._tx(work)
        await self._cache.invalidate(*map(slots_ns, resource_ids))

    async def _check_password(self, principal: Principal, password: str) -> None:
        await self._guard.ensure_not_locked(principal.email)
        user = await self._reads(lambda uow: uow.users.get(principal.user_id))
        if user is None or not await verify_password_async(password, user.hashed_password):
            await self._guard.register_failure(principal.email)
            raise InvalidCredentialsError("Current password is incorrect")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
