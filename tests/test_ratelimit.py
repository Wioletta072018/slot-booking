from __future__ import annotations

import pytest
from fakeredis import FakeAsyncRedis

from app.core.cache import RedisGateway
from app.core.errors import AccountLockedError
from app.core.ratelimit import LocalGCRA, LoginGuard, Rate, RateLimiter
from app.core.resilience import CircuitBreaker
from tests.fakes import BrokenRedis


def limiter(redis: object) -> RateLimiter:
    return RateLimiter(RedisGateway(redis, CircuitBreaker("t")), prefix="t")  # type: ignore[arg-type]


async def test_gcra_allows_burst_then_spaces_requests() -> None:
    rl = limiter(FakeAsyncRedis())
    rate = Rate(5, 60)  # 5 per minute: burst of 5, then one per 12 s
    decisions = [await rl.decide("s", "ip", rate) for _ in range(6)]
    assert [d.allowed for d in decisions] == [True] * 5 + [False]
    assert 11 <= decisions[-1].retry_after_seconds <= 12


async def test_peek_does_not_consume() -> None:
    rl = limiter(FakeAsyncRedis())
    rate = Rate(1, 60)
    for _ in range(3):
        assert (await rl.decide("s", "ip", rate, hit=False)).allowed
    assert (await rl.decide("s", "ip", rate)).allowed
    assert not (await rl.decide("s", "ip", rate, hit=False)).allowed


async def test_fails_safe_not_open_when_redis_is_down() -> None:
    """A Redis outage must not open the door to unlimited password guessing."""
    rl = limiter(BrokenRedis())
    rate = Rate(3, 60)
    assert [(await rl.decide("login", "ip", rate)).allowed for _ in range(4)] == [True] * 3 + [
        False
    ]


def test_local_gcra_is_bounded() -> None:
    local = LocalGCRA(max_keys=100)
    for i in range(1_000):
        local.check(f"k{i}", Rate(1, 60), hit=True)
    assert len(local._tat) == 100  # attacker rotating keys can't exhaust memory


async def test_login_guard_locks_and_resets() -> None:
    guard = LoginGuard(limiter(FakeAsyncRedis()), max_failures=3, window_seconds=900)
    for _ in range(3):
        await guard.ensure_not_locked("Victim@Example.com")
        await guard.register_failure("victim@example.com ")
    with pytest.raises(AccountLockedError) as info:
        await guard.ensure_not_locked("victim@example.com")
    assert int(info.value.headers["Retry-After"]) > 0
    await guard.reset("victim@example.com")
    await guard.ensure_not_locked("victim@example.com")


async def test_disabled_limiter_allows_everything() -> None:
    rl = RateLimiter(RedisGateway(FakeAsyncRedis(), CircuitBreaker("t")), prefix="t", enabled=False)
    assert all([(await rl.decide("s", "ip", Rate(1, 60))).allowed for _ in range(5)])
