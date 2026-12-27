from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.core.crypto import SecretBox
from app.core.resilience import RetryPolicy
from app.db.cluster import DatabaseCluster
from app.db.engine import Database
from app.models import User
from app.repositories.unit_of_work import TransactionRunner
from app.services.rotation import reencrypt_totp_secrets
from tests.conftest import UserFactory

NEW_KEY = "rotated-data-key-" + "n" * 40


async def stored_secrets(db: Database) -> dict[int, str]:
    async with db.session_factory() as s:
        rows = await s.execute(
            select(User.id, User.totp_secret_enc).where(User.totp_secret_enc.is_not(None))
        )
        return {row[0]: row[1] for row in rows}


async def test_reencrypt_moves_secrets_to_the_new_key(
    db: Database, settings: Settings, make_user: UserFactory
) -> None:
    users = [await make_user(mfa=True) for _ in range(5)]
    await make_user(mfa=False)
    old_key = settings.data_encryption_key.get_secret_value()
    box = SecretBox(NEW_KEY, [old_key])
    tx = TransactionRunner(DatabaseCluster(db), RetryPolicy(1))

    result = await reencrypt_totp_secrets(tx, box, batch=2)
    assert (result.checked, result.reencrypted) == (5, 5)

    stored = await stored_secrets(db)
    assert all(box.is_current(v) for v in stored.values())
    new_only = SecretBox(NEW_KEY)
    for user in users:
        plain = new_only.decrypt(stored[user.user.id], context=f"user:{user.user.id}:totp")
        assert plain == user.totp_secret

    again = await reencrypt_totp_secrets(tx, box, batch=2)
    assert (again.checked, again.reencrypted) == (5, 0)


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, settings: Settings, secret_values: Any) -> None:
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.setenv("JWT_SIGNING_KEY", secret_values["jwt"])
    monkeypatch.setenv("SESSION_SECRET", secret_values["session"])
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("cli_env")
async def test_cli_reencrypt(
    db: Database,
    settings: Settings,
    make_user: UserFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import asyncio

    from app.cli import main

    await make_user(mfa=True)
    old_key = settings.data_encryption_key.get_secret_value()

    def run() -> int:
        with pytest.raises(SystemExit) as exited:
            main(["reencrypt"])
        return int(exited.value.code or 0)

    # The new key without the old one: refuses instead of corrupting anything.
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", NEW_KEY)
    get_settings.cache_clear()
    assert await asyncio.to_thread(run) == 1
    assert "DATA_ENCRYPTION_OLD_KEYS" in capsys.readouterr().err

    monkeypatch.setenv("DATA_ENCRYPTION_OLD_KEYS", json.dumps([old_key]))
    get_settings.cache_clear()
    assert await asyncio.to_thread(run) == 0
    assert "checked=1 reencrypted=1" in capsys.readouterr().out
    assert all(SecretBox(NEW_KEY).is_current(v) for v in (await stored_secrets(db)).values())


@pytest.mark.usefixtures("cli_env")
def test_cli_unlock_needs_redis(capsys: pytest.CaptureFixture[str]) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    from app.cli import main

    with pytest.raises(RedisConnectionError):
        main(["unlock", "--email", "a@example.com"])
    with pytest.raises(SystemExit):
        main(["unlock"])
