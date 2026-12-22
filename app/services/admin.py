from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.cache import Cache, slots_ns
from app.core.errors import CannotModifySelfError, UserNotFoundError
from app.models import AuditAction
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork
from app.schemas.admin import AuditRead, Stats, UserAdminRead
from app.schemas.common import Page
from app.services.auth import Principal
from app.services.bookings import release_all_seats

FAILED_LOGINS = [
    AuditAction.LOGIN_FAILED.value,
    AuditAction.MFA_FAILED.value,
    AuditAction.ADMIN_LOGIN_FAILED.value,
]


class AdminService:
    def __init__(self, *, tx: TransactionRunner, reads: TransactionRunner, cache: Cache) -> None:
        self._tx = tx
        self._reads = reads
        self._cache = cache

    async def stats(self) -> Stats:
        since = datetime.now(UTC) - timedelta(hours=24)

        async def work(uow: UnitOfWork) -> Stats:
            c = await uow.stats.counters(since)
            failed = await uow.audit.count_since(FAILED_LOGINS, since)
            return Stats(
                users_total=c.users_total,
                users_active=c.users_active,
                resources=c.resources,
                upcoming_slots=c.upcoming_slots,
                upcoming_capacity=c.upcoming_capacity,
                upcoming_booked=c.upcoming_booked,
                utilization_pct=(
                    round(100 * c.upcoming_booked / c.upcoming_capacity, 1)
                    if c.upcoming_capacity
                    else 0.0
                ),
                bookings_active=c.bookings_active,
                bookings_cancelled=c.bookings_cancelled,
                bookings_last_24h=c.bookings_since,
                failed_logins_last_24h=failed,
            )

        return await self._reads(work)

    async def list_users(
        self, *, query: str | None, is_active: bool | None, limit: int, offset: int
    ) -> Page[UserAdminRead]:
        rows, total = await self._reads(
            lambda uow: uow.users.search(
                query=query, is_active=is_active, limit=limit, offset=offset
            )
        )
        return Page[UserAdminRead](
            items=[UserAdminRead.model_validate(u) for u in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def set_active(
        self, *, admin: Principal, user_id: int, active: bool, ip: str | None = None
    ) -> UserAdminRead:
        if user_id == admin.user_id:
            raise CannotModifySelfError()

        async def work(uow: UnitOfWork) -> UserAdminRead:
            user = await uow.users.lock(user_id)
            if user is None:
                raise UserNotFoundError()
            user.is_active = active
            if not active:
                await uow.sessions.revoke_all(user_id, "banned")
            uow.audit.record(
                AuditAction.USER_UNBANNED if active else AuditAction.USER_BANNED,
                actor_id=admin.user_id,
                target_type="user",
                target_id=user_id,
                ip=ip,
            )
            return UserAdminRead.model_validate(user)

        return await self._tx(work)

    async def delete_user(self, *, admin: Principal, user_id: int, ip: str | None = None) -> None:
        """Releases the user's seats before deleting, so seat counters stay correct."""
        if user_id == admin.user_id:
            raise CannotModifySelfError()

        async def work(uow: UnitOfWork) -> None:
            user = await uow.users.lock(user_id)
            if user is None:
                raise UserNotFoundError()
            resource_ids = await release_all_seats(uow, user_id)
            await uow.users.delete(user_id)
            uow.audit.record(
                AuditAction.USER_DELETED,
                actor_id=admin.user_id,
                target_type="user",
                target_id=user_id,
                ip=ip,
                details={"released_resources": sorted(resource_ids)},
            )
            uow.after_commit(lambda: self._cache.invalidate(*map(slots_ns, resource_ids)))

        await self._tx(work)

    async def verify_email(self, *, admin: Principal, user_id: int, ip: str | None = None) -> None:
        async def work(uow: UnitOfWork) -> None:
            if await uow.users.get(user_id) is None:
                raise UserNotFoundError()
            if await uow.users.mark_email_verified(user_id):
                uow.audit.record(
                    AuditAction.EMAIL_VERIFIED_BY_ADMIN,
                    actor_id=admin.user_id,
                    target_type="user",
                    target_id=user_id,
                    ip=ip,
                )

        await self._tx(work)

    async def reset_mfa(self, *, admin: Principal, user_id: int, ip: str | None = None) -> None:
        """For a user who lost the authenticator: removes 2FA and ends all sessions."""
        if user_id == admin.user_id:
            raise CannotModifySelfError()

        async def work(uow: UnitOfWork) -> None:
            if await uow.users.lock(user_id) is None:
                raise UserNotFoundError()
            await uow.users.disable_totp(user_id)
            await uow.sessions.revoke_all(user_id, "mfa_reset")
            uow.audit.record(
                AuditAction.MFA_RESET_BY_ADMIN,
                actor_id=admin.user_id,
                target_type="user",
                target_id=user_id,
                ip=ip,
            )

        await self._tx(work)

    async def record_panel_change(
        self,
        *,
        actor_id: int | None,
        operation: str,
        target_type: str,
        target_id: str | None,
        ip: str | None,
        changes: dict[str, Any] | None,
    ) -> None:
        async def work(uow: UnitOfWork) -> None:
            uow.audit.record(
                f"{AuditAction.ADMIN_PANEL_CHANGE}.{operation}",
                actor_id=actor_id,
                target_type=target_type[:32],
                target_id=target_id,
                ip=ip,
                details=changes,
            )

        await self._tx(work)

    async def audit_log(
        self, *, action: str | None, actor_id: int | None, limit: int, offset: int
    ) -> Page[AuditRead]:
        rows, total = await self._reads(
            lambda uow: uow.audit.page(action=action, actor_id=actor_id, limit=limit, offset=offset)
        )
        return Page[AuditRead](
            items=[AuditRead.model_validate(a) for a in rows],
            total=total,
            limit=limit,
            offset=offset,
        )
