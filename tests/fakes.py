from __future__ import annotations

from typing import Any

from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.mail import Email, MailError


class BrokenRedis:
    """Every command fails as if Redis were down. Counts calls that reached it."""

    def __init__(self) -> None:
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        if name in {"pipeline", "register_script"}:

            def sync_fail(*args: Any, **kwargs: Any) -> Any:
                self.calls += 1
                raise RedisConnectionError("redis is down")

            return sync_fail

        async def fail(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            raise RedisConnectionError("redis is down")

        return fail


class FlakyRedis(FakeAsyncRedis):
    """Namespace state works, data keys fail: exercises the get/set error paths."""

    async def get(self, name: Any) -> Any:
        raise RedisConnectionError("flaky")

    async def set(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisConnectionError("flaky")


class MemoryMailer:
    """Keeps sent e-mails. ``fail_with`` makes the next sends raise it."""

    def __init__(self) -> None:
        self.sent: list[Email] = []
        self.fail_with: Exception | None = None

    async def send(self, email: Email) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append(email)

    def last_to(self, address: str) -> Email:
        return next(e for e in reversed(self.sent) if e.to == address)

    def link_token(self, address: str) -> str:
        """The ``token`` parameter of the link in the last e-mail to ``address``."""
        body = self.last_to(address).body
        return body.split("token=", 1)[1].split()[0]


TRANSIENT = MailError("421 try later", permanent=False)
PERMANENT = MailError("550 no such user", permanent=True)
