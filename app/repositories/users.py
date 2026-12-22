from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, user_id: int) -> User | None:
        return await self._s.get(User, user_id)

    async def get_by_email(self, email: str) -> User | None:
        return await self._s.scalar(select(User).where(User.email == email))

    async def lock(self, user_id: int) -> User | None:
        return await self._s.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def add(self, email: str, hashed_password: str) -> User:
        user = User(email=email, hashed_password=hashed_password)
        self._s.add(user)
        await self._s.flush()
        return user

    async def insert_if_absent(self, email: str, hashed_password: str) -> int | None:
        """Insert a user unless the e-mail exists; returns the new id or None."""
        user_id: int | None = await self._s.scalar(
            pg_insert(User)
            .values(email=email, hashed_password=hashed_password)
            .on_conflict_do_nothing(index_elements=[User.email])
            .returning(User.id)
        )
        return user_id

    async def lock_by_email(self, email: str) -> User | None:
        return await self._s.scalar(
            select(User)
            .where(User.email == email)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def set_password(self, user_id: int, hashed_password: str) -> None:
        await self._s.execute(
            update(User).where(User.id == user_id).values(hashed_password=hashed_password)
        )

    async def mark_email_verified(self, user_id: int) -> bool:
        """False if it was verified already."""
        updated = await self._s.scalar(
            update(User)
            .where(User.id == user_id, User.email_verified_at.is_(None))
            .values(email_verified_at=func.now())
            .returning(User.id)
        )
        return updated is not None

    async def disable_totp(self, user_id: int) -> None:
        await self._s.execute(
            update(User)
            .where(User.id == user_id)
            .values(totp_secret_enc=None, totp_enabled_at=None, totp_last_step=None)
        )

    async def with_totp(self, *, after_id: int, limit: int) -> list[tuple[int, str]]:
        rows = await self._s.execute(
            select(User.id, User.totp_secret_enc)
            .where(User.totp_secret_enc.is_not(None), User.id > after_id)
            .order_by(User.id)
            .limit(limit)
            .with_for_update()
        )
        return [(row[0], row[1]) for row in rows if row[1] is not None]

    async def set_totp_secret(self, user_id: int, secret_enc: str) -> None:
        await self._s.execute(
            update(User).where(User.id == user_id).values(totp_secret_enc=secret_enc)
        )

    async def touch_login(self, user_id: int, at: datetime) -> None:
        await self._s.execute(update(User).where(User.id == user_id).values(last_login_at=at))

    async def set_pending_totp(self, user_id: int, secret_enc: str) -> None:
        await self._s.execute(
            update(User)
            .where(User.id == user_id)
            .values(totp_secret_enc=secret_enc, totp_enabled_at=None, totp_last_step=None)
        )

    async def enable_totp(self, user_id: int) -> None:
        await self._s.execute(
            update(User).where(User.id == user_id).values(totp_enabled_at=func.now())
        )

    async def claim_totp_step(self, user_id: int, step: int) -> bool:
        """Record ``step`` as used unless it (or a later one) already was."""
        claimed = await self._s.scalar(
            update(User)
            .where(
                User.id == user_id,
                (User.totp_last_step.is_(None)) | (User.totp_last_step < step),
            )
            .values(totp_last_step=step)
            .returning(User.id)
        )
        return claimed is not None

    async def delete(self, user_id: int) -> None:
        await self._s.execute(delete(User).where(User.id == user_id))

    async def search(
        self, *, query: str | None, is_active: bool | None, limit: int, offset: int
    ) -> tuple[list[User], int]:
        stmt = select(User)
        if query:
            stmt = stmt.where(User.email.ilike(f"%{_escape_like(query)}%", escape="\\"))
        if is_active is not None:
            stmt = stmt.where(User.is_active.is_(is_active))
        total = await self._s.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await self._s.scalars(stmt.order_by(User.id).limit(limit).offset(offset))
        return list(rows), total or 0
