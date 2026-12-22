from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SessionToken, User, UserSession


@dataclass(frozen=True, slots=True)
class PrincipalRow:
    user_id: int
    email: str
    is_admin: bool
    is_active: bool
    email_verified: bool
    session_active: bool


class SessionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create(
        self,
        *,
        session_id: str,
        user_id: int,
        amr: list[str],
        expires_at: datetime,
        ip: str | None,
        user_agent: str | None,
    ) -> None:
        self._s.add(
            UserSession(
                id=session_id,
                user_id=user_id,
                amr=amr,
                expires_at=expires_at,
                ip=ip,
                user_agent=(user_agent or "")[:256] or None,
            )
        )
        await self._s.flush()

    async def add_token(self, token_hash: str, session_id: str, expires_at: datetime) -> None:
        self._s.add(
            SessionToken(token_hash=token_hash, session_id=session_id, expires_at=expires_at)
        )
        await self._s.flush()

    async def lock_token(self, token_hash: str) -> tuple[SessionToken, UserSession] | None:
        """Locks the token row, so concurrent refreshes of one token run one at a time."""
        row = (
            await self._s.execute(
                select(SessionToken, UserSession)
                .join(UserSession, UserSession.id == SessionToken.session_id)
                .where(SessionToken.token_hash == token_hash)
                .with_for_update(of=SessionToken)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        return (row[0], row[1]) if row else None

    async def mark_rotated(self, token_hash: str, at: datetime) -> None:
        await self._s.execute(
            update(SessionToken).where(SessionToken.token_hash == token_hash).values(rotated_at=at)
        )

    async def touch(self, session_id: str, at: datetime) -> None:
        await self._s.execute(
            update(UserSession).where(UserSession.id == session_id).values(last_used_at=at)
        )

    async def revoke(self, session_id: str, reason: str) -> bool:
        revoked = await self._s.scalar(
            update(UserSession)
            .where(UserSession.id == session_id, UserSession.revoked_at.is_(None))
            .values(revoked_at=func.now(), revoke_reason=reason)
            .returning(UserSession.id)
        )
        return revoked is not None

    async def revoke_all(self, user_id: int, reason: str, *, keep: str | None = None) -> int:
        stmt = update(UserSession).where(
            UserSession.user_id == user_id, UserSession.revoked_at.is_(None)
        )
        if keep is not None:
            stmt = stmt.where(UserSession.id != keep)
        result = await self._s.scalars(
            stmt.values(revoked_at=func.now(), revoke_reason=reason).returning(UserSession.id)
        )
        return len(list(result))

    async def for_user(self, user_id: int) -> list[UserSession]:
        rows = await self._s.scalars(
            select(UserSession)
            .where(UserSession.user_id == user_id)
            .order_by(UserSession.created_at)
        )
        return list(rows)

    async def find_by_token(self, token_hash: str) -> str | None:
        session_id: str | None = await self._s.scalar(
            select(SessionToken.session_id).where(SessionToken.token_hash == token_hash)
        )
        return session_id

    async def principal(self, user_id: int, session_id: str) -> PrincipalRow | None:
        """The user and whether this session is still active, in one query."""
        row = (
            await self._s.execute(
                select(
                    User.id,
                    User.email,
                    User.is_admin,
                    User.is_active,
                    User.email_verified_at.is_not(None).label("email_verified"),
                    (
                        UserSession.id.is_not(None)
                        & UserSession.revoked_at.is_(None)
                        & (UserSession.expires_at > func.now())
                    ).label("session_active"),
                )
                .outerjoin(
                    UserSession,
                    and_(UserSession.id == session_id, UserSession.user_id == User.id),
                )
                .where(User.id == user_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return PrincipalRow(
            row.id,
            row.email,
            row.is_admin,
            row.is_active,
            bool(row.email_verified),
            bool(row.session_active),
        )

    async def purge(self, older_than: datetime) -> int:
        result = await self._s.scalars(
            delete(UserSession).where(UserSession.expires_at < older_than).returning(UserSession.id)
        )
        return len(list(result))
