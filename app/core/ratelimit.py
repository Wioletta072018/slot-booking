from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.commands.core import AsyncScript

from app.core.cache import RedisGateway
from app.core.errors import AccountLockedError, RateLimitedError
from app.core.metrics import RATE_LIMIT_FALLBACK, RATE_LIMITED

GCRA_SCRIPT = """
if redis.replicate_commands then redis.replicate_commands() end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local interval = tonumber(ARGV[1])
local tolerance = tonumber(ARGV[2])
local tat = tonumber(redis.call('GET', KEYS[1]) or now)
if tat < now then tat = now end
local allow_at = tat - tolerance
if now < allow_at then
  return {0, allow_at - now}
end
if ARGV[3] == 'hit' then
  local new_tat = tat + interval
  redis.call('SET', KEYS[1], new_tat, 'PX', new_tat - now)
end
return {1, 0}
"""


@dataclass(frozen=True, slots=True)
class Rate:
    """``limit`` requests per ``period_seconds``; bursts of up to ``limit``."""

    limit: int
    period_seconds: float

    @property
    def interval_ms(self) -> int:
        return max(1, round(self.period_seconds * 1000 / self.limit))

    @property
    def tolerance_ms(self) -> int:
        return self.interval_ms * (self.limit - 1)


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    retry_after_ms: int

    @property
    def retry_after_seconds(self) -> int:
        return max(1, -(-self.retry_after_ms // 1000))


class LocalGCRA:
    """In-process fallback. Bounded LRU so rotating keys can't grow it unboundedly."""

    def __init__(self, max_keys: int = 50_000) -> None:
        self._tat: OrderedDict[str, int] = OrderedDict()
        self._max_keys = max_keys

    def check(self, key: str, rate: Rate, *, hit: bool) -> Decision:
        now = int(time.monotonic() * 1000)
        tat = max(self._tat.get(key, now), now)
        allow_at = tat - rate.tolerance_ms
        if now < allow_at:
            return Decision(False, allow_at - now)
        if hit:
            self._tat[key] = tat + rate.interval_ms
            self._tat.move_to_end(key)
            while len(self._tat) > self._max_keys:
                self._tat.popitem(last=False)
        return Decision(True, 0)

    def reset(self, key: str) -> None:
        self._tat.pop(key, None)


class RateLimiter:
    def __init__(self, gateway: RedisGateway, *, prefix: str, enabled: bool = True) -> None:
        self._gw = gateway
        self._prefix = prefix
        self._local = LocalGCRA()
        self.enabled = enabled
        self._script: AsyncScript | None = None

    def _key(self, scope: str, identity: str) -> str:
        return f"{self._prefix}:rl:{scope}:{identity}"

    async def decide(self, scope: str, identity: str, rate: Rate, *, hit: bool = True) -> Decision:
        if not self.enabled:
            return Decision(True, 0)
        key = self._key(scope, identity)

        async def op(r: Redis) -> Decision:
            if self._script is None:
                self._script = r.register_script(GCRA_SCRIPT)
            allowed, retry_ms = await self._script(
                keys=[key], args=[rate.interval_ms, rate.tolerance_ms, "hit" if hit else "peek"]
            )
            return Decision(bool(allowed), int(retry_ms))

        decision = await self._gw.run(op, None, f"rate limit {scope}")
        if decision is None:
            RATE_LIMIT_FALLBACK.labels(scope).inc()
            decision = self._local.check(key, rate, hit=hit)
        return decision

    async def check(self, scope: str, identity: str, rate: Rate) -> None:
        decision = await self.decide(scope, identity, rate)
        if not decision.allowed:
            RATE_LIMITED.labels(scope).inc()
            raise RateLimitedError(retry_after=decision.retry_after_seconds)

    async def reset(self, scope: str, identity: str) -> None:
        key = self._key(scope, identity)
        self._local.reset(key)
        await self._gw.run(lambda r: r.delete(key), 0, f"rate limit reset {scope}")


class LoginGuard:
    """Limits failed logins per account key (an e-mail, existing or not).

    GCRA over failures: ``max_failures`` in a row, then one more attempt every
    ``window / max_failures`` seconds; a successful login resets the counter.
    """

    SCOPE = "login-failures"

    def __init__(self, limiter: RateLimiter, *, max_failures: int, window_seconds: int) -> None:
        self._limiter = limiter
        self._rate = Rate(max_failures, window_seconds)

    @staticmethod
    def _identity(account: str) -> str:
        return hashlib.sha256(account.strip().lower().encode()).hexdigest()[:32]

    async def ensure_not_locked(self, account: str) -> None:
        decision = await self._limiter.decide(
            self.SCOPE, self._identity(account), self._rate, hit=False
        )
        if not decision.allowed:
            raise AccountLockedError(retry_after=decision.retry_after_seconds)

    async def register_failure(self, account: str) -> None:
        await self._limiter.decide(self.SCOPE, self._identity(account), self._rate, hit=True)

    async def reset(self, account: str) -> None:
        await self._limiter.reset(self.SCOPE, self._identity(account))
