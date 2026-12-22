from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import IdempotencyKey


@dataclass(frozen=True, slots=True)
class StoredResponse:
    request_hash: str
    status_code: int | None
    body: dict[str, Any] | None


class IdempotencyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def claim(self, *, user_id: int, key: str, request_hash: str) -> int | None:
        """Insert the key first: a concurrent request with the same key waits on the
        unique index until this transaction ends. None if the key already exists."""
        claim_id: int | None = await self._s.scalar(
            pg_insert(IdempotencyKey)
            .values(user_id=user_id, key=key, request_hash=request_hash)
            .on_conflict_do_nothing(constraint="uq_idempotency_keys_user_key")
            .returning(IdempotencyKey.id)
        )
        return claim_id

    async def get(self, *, user_id: int, key: str) -> StoredResponse | None:
        row = (
            await self._s.execute(
                select(
                    IdempotencyKey.request_hash,
                    IdempotencyKey.status_code,
                    IdempotencyKey.response_body,
                ).where(IdempotencyKey.user_id == user_id, IdempotencyKey.key == key)
            )
        ).one_or_none()
        return StoredResponse(row[0], row[1], row[2]) if row else None

    async def store(self, claim_id: int, status_code: int, body: dict[str, Any]) -> None:
        await self._s.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.id == claim_id)
            .values(status_code=status_code, response_body=body)
        )

    async def purge(self, older_than: datetime) -> int:
        rows = await self._s.scalars(
            delete(IdempotencyKey)
            .where(IdempotencyKey.created_at < older_than)
            .returning(IdempotencyKey.id)
        )
        return len(list(rows))
