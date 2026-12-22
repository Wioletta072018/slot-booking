from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditAction, AuditLog


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    def record(
        self,
        action: AuditAction | str,
        *,
        actor_id: int | None = None,
        target_type: str | None = None,
        target_id: int | str | None = None,
        ip: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Adds an entry to the current transaction, so it commits with the change."""
        self._s.add(
            AuditLog(
                action=str(action),
                actor_id=actor_id,
                target_type=target_type,
                target_id=str(target_id) if target_id is not None else None,
                ip=ip,
                details=details,
            )
        )

    async def page(
        self, *, action: str | None, actor_id: int | None, limit: int, offset: int
    ) -> tuple[list[AuditLog], int]:
        stmt = select(AuditLog)
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if actor_id is not None:
            stmt = stmt.where(AuditLog.actor_id == actor_id)
        total = await self._s.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await self._s.scalars(
            stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(rows), total or 0

    async def count_since(self, actions: list[str], since: datetime) -> int:
        count = await self._s.scalar(
            select(func.count()).where(AuditLog.action.in_(actions), AuditLog.created_at > since)
        )
        return count or 0
