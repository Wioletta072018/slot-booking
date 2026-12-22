from __future__ import annotations

from dataclasses import dataclass

from app.core.crypto import SecretBox
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork
from app.services.auth import totp_context


@dataclass(frozen=True, slots=True)
class ReencryptResult:
    checked: int
    reencrypted: int


async def reencrypt_totp_secrets(
    tx: TransactionRunner, box: SecretBox, *, batch: int = 200
) -> ReencryptResult:
    """Moves every TOTP secret to the current key, ``batch`` rows per transaction.
    Safe to run again and alongside the application. Afterwards the old key can be
    removed from DATA_ENCRYPTION_OLD_KEYS."""
    after_id = 0
    checked = reencrypted = 0
    while True:

        async def work(uow: UnitOfWork, start: int = after_id) -> tuple[int, int, int]:
            rows = await uow.users.with_totp(after_id=start, limit=batch)
            changed = 0
            for user_id, sealed in rows:
                if box.is_current(sealed):
                    continue
                context = totp_context(user_id)
                fresh = box.encrypt(box.decrypt(sealed, context=context), context=context)
                await uow.users.set_totp_secret(user_id, fresh)
                changed += 1
            last = rows[-1][0] if rows else start
            return len(rows), changed, last

        count, changed, after_id = await tx(work)
        checked += count
        reencrypted += changed
        if count < batch:
            return ReencryptResult(checked, reencrypted)
