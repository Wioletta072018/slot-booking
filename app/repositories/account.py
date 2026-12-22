from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ActionToken, OutboxEmail, User


class ActionTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(
        self, *, token_hash: str, user_id: int, purpose: str, expires_at: datetime
    ) -> None:
        self._s.add(
            ActionToken(
                token_hash=token_hash, user_id=user_id, purpose=purpose, expires_at=expires_at
            )
        )
        await self._s.flush()

    async def peek(self, token_hash: str, purpose: str) -> tuple[int, str] | None:
        """``(user id, e-mail)`` for a valid unused token, without using it up."""
        row = (
            await self._s.execute(
                select(User.id, User.email)
                .join(ActionToken, ActionToken.user_id == User.id)
                .where(
                    ActionToken.token_hash == token_hash,
                    ActionToken.purpose == purpose,
                    ActionToken.used_at.is_(None),
                    ActionToken.expires_at > func.now(),
                )
            )
        ).one_or_none()
        return (row[0], row[1]) if row else None

    async def consume(self, token_hash: str, purpose: str) -> int | None:
        """Marks the token used and returns its user, if it is valid and unused."""
        user_id: int | None = await self._s.scalar(
            update(ActionToken)
            .where(
                ActionToken.token_hash == token_hash,
                ActionToken.purpose == purpose,
                ActionToken.used_at.is_(None),
                ActionToken.expires_at > func.now(),
            )
            .values(used_at=func.now())
            .returning(ActionToken.user_id)
        )
        return user_id

    async def invalidate(self, user_id: int, purpose: str) -> None:
        await self._s.execute(
            update(ActionToken)
            .where(
                ActionToken.user_id == user_id,
                ActionToken.purpose == purpose,
                ActionToken.used_at.is_(None),
            )
            .values(used_at=func.now())
        )

    async def purge(self, older_than: datetime) -> int:
        rows = await self._s.scalars(
            delete(ActionToken)
            .where(ActionToken.expires_at < older_than)
            .returning(ActionToken.token_hash)
        )
        return len(list(rows))


@dataclass(frozen=True, slots=True)
class ClaimedEmail:
    id: int
    recipient: str
    subject: str
    body: str
    attempts: int


@dataclass(frozen=True, slots=True)
class OutboxState:
    pending: int
    failed: int
    oldest_pending_seconds: float


CLAIM_SQL = text(
    """
    UPDATE outbox_emails
       SET attempts = attempts + 1,
           next_attempt_at = now() + make_interval(secs => :lease)
     WHERE id IN (SELECT id FROM outbox_emails
                   WHERE sent_at IS NULL AND failed_at IS NULL AND next_attempt_at <= now()
                   ORDER BY id
                   LIMIT :limit
                   FOR UPDATE SKIP LOCKED)
    RETURNING id, recipient, subject, body, attempts
    """
)


class OutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    def enqueue(self, *, recipient: str, subject: str, body: str) -> None:
        self._s.add(OutboxEmail(recipient=recipient, subject=subject, body=body))

    async def claim(self, *, limit: int, lease_seconds: float) -> list[ClaimedEmail]:
        """Takes due e-mails for sending. Until the lease runs out, no other worker
        takes them; if this worker dies, they are sent again after the lease."""
        rows = await self._s.execute(CLAIM_SQL, {"limit": limit, "lease": lease_seconds})
        return [ClaimedEmail(*row) for row in rows]

    async def mark_sent(self, email_id: int) -> None:
        await self._s.execute(
            update(OutboxEmail)
            .where(OutboxEmail.id == email_id)
            .values(sent_at=func.now(), body="", last_error=None)
        )

    async def mark_retry(self, email_id: int, *, delay_seconds: float, error: str) -> None:
        await self._s.execute(
            update(OutboxEmail)
            .where(OutboxEmail.id == email_id)
            .values(
                next_attempt_at=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, delay_seconds),
                last_error=error[:500],
            )
        )

    async def mark_failed(self, email_id: int, *, error: str) -> None:
        await self._s.execute(
            update(OutboxEmail)
            .where(OutboxEmail.id == email_id)
            .values(failed_at=func.now(), body="", last_error=error[:500])
        )

    async def state(self) -> OutboxState:
        pending = (OutboxEmail.sent_at.is_(None)) & (OutboxEmail.failed_at.is_(None))
        oldest = func.min(OutboxEmail.created_at).filter(pending)
        row = (
            await self._s.execute(
                select(
                    func.count().filter(pending),
                    func.count().filter(OutboxEmail.failed_at.is_not(None)),
                    func.coalesce(func.extract("epoch", func.now() - oldest), 0),
                )
            )
        ).one()
        return OutboxState(int(row[0]), int(row[1]), float(row[2]))

    async def purge(self, older_than: datetime) -> int:
        rows = await self._s.scalars(
            delete(OutboxEmail)
            .where(
                OutboxEmail.created_at < older_than,
                or_(OutboxEmail.sent_at.is_not(None), OutboxEmail.failed_at.is_not(None)),
            )
            .returning(OutboxEmail.id)
        )
        return len(list(rows))
