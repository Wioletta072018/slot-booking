from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import TypeAdapter
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import SessionTransaction
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.api.middleware import (
    BodySizeLimitMiddleware,
    LoadSheddingMiddleware,
    RequestTimeoutMiddleware,
)
from app.bootstrap.app import create_app
from app.container import build_redis
from app.core.cache import Cache, RedisGateway
from app.core.config import Settings
from app.core.errors import (
    CommitOutcomeUnknownError,
    DependencyUnavailableError,
    PoolExhaustedError,
    QueryTimeoutError,
    ResourceNameTakenError,
    ServiceUnavailableError,
)
from app.core.resilience import (
    BreakerState,
    CircuitBreaker,
    RetryPolicy,
    remaining_time,
    reset_deadline,
    set_deadline,
)
from app.db.cluster import DatabaseCluster
from app.db.engine import Database
from app.db.errors import is_transient
from app.models import Slot
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork
from tests.conftest import AuthUser
from tests.fakes import BrokenRedis


def client_for(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_breaker_opens_half_opens_and_closes() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker("x", failure_threshold=3, reset_timeout=10, clock=clock)
    for _ in range(2):
        assert breaker.allow()
        breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN
    assert not breaker.allow()

    clock.now = 10
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.allow()
    assert not breaker.allow()
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN  # failed probe restarts the cool-down
    clock.now = 20
    assert breaker.allow()
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED
    breaker.trip()
    assert breaker.state is BreakerState.OPEN


async def test_open_breaker_stops_calling_redis(
    settings: Settings, db: Database, slot: Slot
) -> None:
    broken = BrokenRedis()
    app = create_app(settings, database=db, redis=broken)  # type: ignore[arg-type]
    async with LifespanManager(app), client_for(app) as client:
        url = f"/api/v1/resources/{slot.resource_id}/slots"
        for _ in range(settings.redis_breaker_failures):
            assert (await client.get(url)).status_code == 200
        calls_when_opened = broken.calls
        for _ in range(20):
            assert (await client.get(url)).status_code == 200
        assert broken.calls == calls_when_opened  # Redis not touched any more
        assert (await client.get("/health/ready")).json()["redis_circuit"] == "open"
        assert "redis_circuit_open 1.0" in (await client.get("/metrics")).text


def test_redis_client_fails_fast(settings: Settings) -> None:
    """The breaker, not redis-py's default 10x backoff loop, handles outages."""
    retry = build_redis(settings).get_retry()
    assert retry is not None
    assert retry._retries == 1


def test_retry_policy_respects_attempts_and_deadline() -> None:
    policy = RetryPolicy(3, base_delay=0.01)
    assert policy.next_delay(1) is not None
    assert policy.next_delay(3) is None  # out of attempts
    token = set_deadline(0.1)  # less than min_budget left
    try:
        assert remaining_time() is not None
        assert policy.next_delay(1) is None  # a retry couldn't finish in time
    finally:
        reset_deadline(token)
    assert remaining_time() is None


class FakeOrig(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def db_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("UPDATE slots ...", {}, FakeOrig(sqlstate))


@pytest.fixture
def runner(db: Database) -> TransactionRunner:
    return TransactionRunner(DatabaseCluster(db), RetryPolicy(3, base_delay=0.001))


async def test_runner_retries_transient_errors(runner: TransactionRunner) -> None:
    attempts = 0
    hooks = 0

    async def hook() -> None:
        nonlocal hooks
        hooks += 1

    async def work(uow: UnitOfWork) -> str:
        nonlocal attempts
        attempts += 1
        uow.after_commit(hook)
        if attempts < 3:
            raise db_error("40P01")  # deadlock
        return "ok"

    assert await runner(work) == "ok"
    assert attempts == 3
    assert hooks == 1  # hooks of failed attempts never run


@pytest.mark.parametrize(
    ("sqlstate", "error"),
    [("55P03", ServiceUnavailableError), ("08006", DependencyUnavailableError)],
)
async def test_runner_gives_up_with_503(
    runner: TransactionRunner, sqlstate: str, error: type[Exception]
) -> None:
    async def work(uow: UnitOfWork) -> None:
        raise db_error(sqlstate)

    with pytest.raises(error) as info:
        await runner(work)
    assert info.value.headers["Retry-After"]  # type: ignore[attr-defined]


async def test_runner_does_not_retry_bugs(runner: TransactionRunner) -> None:
    calls = 0

    async def work(uow: UnitOfWork) -> None:
        nonlocal calls
        calls += 1
        raise db_error("42P01")  # undefined_table: a bug, not a blip

    with pytest.raises(DBAPIError):
        await runner(work)
    assert calls == 1
    assert not is_transient(ValueError())


async def test_runner_translates_constraint_violations(
    runner: TransactionRunner, resource: Any
) -> None:
    with pytest.raises(ResourceNameTakenError):
        await runner(lambda uow: uow.resources.add(resource.name, None))


async def test_runner_rolls_back_on_domain_error(runner: TransactionRunner, db: Database) -> None:
    async def work(uow: UnitOfWork) -> None:
        await uow.resources.add("temp", None)
        raise ResourceNameTakenError()

    with pytest.raises(ResourceNameTakenError):
        await runner(work)
    assert await runner(lambda uow: uow.resources.page(limit=10, offset=0)) == []


async def test_statement_timeout_maps_to_503(database_url: str) -> None:
    slow = Database(database_url, statement_timeout_ms=50)
    runner = TransactionRunner(DatabaseCluster(slow), RetryPolicy(3))
    with pytest.raises(QueryTimeoutError):
        await runner(lambda uow: uow.session.execute(text("SELECT pg_sleep(1)")))
    await slow.dispose()


async def test_pool_exhaustion_maps_to_503(database_url: str) -> None:
    tiny = Database(database_url, pool_size=1, max_overflow=0, pool_timeout=0.2)
    runner = TransactionRunner(DatabaseCluster(tiny), RetryPolicy(3))
    held = await tiny.engine.connect()
    try:
        with pytest.raises(PoolExhaustedError):
            await runner(lambda uow: uow.session.execute(text("SELECT 1")))
    finally:
        await held.close()
        await tiny.dispose()


async def test_lock_contention_returns_503_instead_of_hanging(
    settings: Settings, database_url: str, redis: Any, slot: Slot, alice: AuthUser
) -> None:
    fast = Database(database_url, lock_timeout_ms=100, statement_timeout_ms=2_000)
    app = create_app(
        settings.model_copy(update={"db_retry_attempts": 2}), database=fast, redis=redis
    )
    blocker = await fast.engine.connect()
    tx = await blocker.begin()
    await blocker.execute(text("SELECT id FROM slots WHERE id = :id FOR UPDATE"), {"id": slot.id})
    try:
        async with LifespanManager(app), client_for(app) as client:
            resp = await client.post(
                "/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers
            )
        assert resp.status_code == 503
        assert resp.json()["code"] == "service_busy"
        assert resp.headers["retry-after"] == "1"
    finally:
        await tx.rollback()
        await blocker.close()
        await fast.dispose()


async def test_booking_succeeds_after_lock_is_released(
    settings: Settings, database_url: str, redis: Any, slot: Slot, alice: AuthUser
) -> None:
    fast = Database(database_url, lock_timeout_ms=150)
    app = create_app(
        settings.model_copy(update={"db_retry_attempts": 6}), database=fast, redis=redis
    )
    blocker = await fast.engine.connect()
    tx = await blocker.begin()
    await blocker.execute(text("SELECT id FROM slots WHERE id = :id FOR UPDATE"), {"id": slot.id})

    async def release_soon() -> None:
        await asyncio.sleep(0.2)
        await tx.rollback()

    try:
        async with LifespanManager(app), client_for(app) as client:
            resp, _ = await asyncio.gather(
                client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers),
                release_soon(),
            )
        assert resp.status_code == 201, resp.text
    finally:
        await blocker.close()
        await fast.dispose()


async def test_api_returns_503_when_database_is_down(settings: Settings, redis: Any) -> None:
    dead = Database("postgresql+asyncpg://postgres:postgres@127.0.0.1:1/none")
    app = create_app(
        settings.model_copy(update={"db_retry_attempts": 2}), database=dead, redis=redis
    )
    async with LifespanManager(app), client_for(app) as client:
        started = time.perf_counter()
        resp = await client.get("/api/v1/resources/1")
        elapsed = time.perf_counter() - started
        live = await client.get("/health/live")
    await dead.dispose()
    assert resp.status_code == 503
    assert resp.json()["code"] == "dependency_unavailable"
    assert elapsed < 2  # fast failure, not a hang
    assert live.status_code == 200  # liveness doesn't depend on the DB


async def test_unhandled_error_is_generic_500_with_request_id(
    client: AsyncClient, app: Any
) -> None:
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    app.add_api_route("/test/boom", boom)
    resp = await client.get("/test/boom", headers={"X-Request-ID": "req-42"})
    assert resp.status_code == 500
    assert resp.json() == {
        "detail": "Internal server error",
        "code": "internal_error",
        "request_id": "req-42",
    }
    assert "secret" not in resp.text
    assert resp.headers["x-content-type-options"] == "nosniff"


gate = asyncio.Event()


async def _slow(request: Request) -> PlainTextResponse:
    await asyncio.sleep(1)
    return PlainTextResponse("late")  # pragma: no cover


async def _wait(request: Request) -> PlainTextResponse:
    await gate.wait()
    return PlainTextResponse("ok")


async def _echo(request: Request) -> PlainTextResponse:
    return PlainTextResponse(str(len(await request.body())))


async def _deadline(request: Request) -> PlainTextResponse:
    return PlainTextResponse(f"{remaining_time():.1f}")


async def _live(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


tiny_app = Starlette(
    routes=[
        Route("/slow", _slow),
        Route("/wait", _wait),
        Route("/deadline", _deadline),
        Route("/health/live", _live),
        Route("/echo", _echo, methods=["POST"]),
    ]
)


async def test_request_timeout_and_deadline() -> None:
    app = RequestTimeoutMiddleware(tiny_app, timeout=0.05)
    async with client_for(app) as client:
        resp = await client.get("/slow")
        assert resp.status_code == 503
        assert resp.json()["code"] == "request_timeout"
    async with client_for(RequestTimeoutMiddleware(tiny_app, timeout=7)) as client:
        assert (await client.get("/deadline")).text == "7.0"  # visible to the app


async def test_load_shedding_rejects_beyond_capacity() -> None:
    app = LoadSheddingMiddleware(tiny_app, limit=3)
    gate.clear()
    async with client_for(app) as client:
        waiting = [asyncio.create_task(client.get("/wait")) for _ in range(3)]
        await asyncio.sleep(0.05)
        shed = await client.get("/wait")
        assert shed.status_code == 503
        assert shed.json()["code"] == "overloaded"
        assert (await client.get("/health/live")).status_code == 200  # probes exempt
        gate.set()
        assert [r.status_code for r in await asyncio.gather(*waiting)] == [200] * 3
        assert (await client.get("/wait")).status_code == 200  # capacity is back


async def test_body_size_limit() -> None:
    app = BodySizeLimitMiddleware(tiny_app, max_bytes=1024)
    async with client_for(app) as client:
        ok = await client.post("/echo", content=b"x" * 1000)
        assert ok.status_code == 200
        assert ok.text == "1000"
        assert (await client.post("/echo", content=b"x" * 2000)).status_code == 413

        async def chunks() -> Any:  # no Content-Length: counted while streaming
            for _ in range(3):
                yield b"x" * 600

        assert (await client.post("/echo", content=chunks())).status_code == 413


async def test_api_rejects_oversized_body(client: AsyncClient, alice: AuthUser) -> None:
    resp = await client.post(
        "/api/v1/bookings",
        content=b'{"slot_id": 1, "pad": "' + b"x" * 1_100_000 + b'"}',
        headers={**alice.headers, "Content-Type": "application/json"},
    )
    assert resp.status_code == 413


def test_breaker_recovers_from_an_abandoned_probe() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker("x", failure_threshold=1, reset_timeout=10, clock=clock)
    breaker.record_failure()
    clock.now = 10
    assert breaker.allow()  # the probe's request is cancelled and never reports back
    assert not breaker.allow()
    clock.now = 20
    assert breaker.allow()
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED


async def test_single_flight_survives_a_cancelled_leader(redis: Any) -> None:
    cache = Cache(RedisGateway(redis, CircuitBreaker("r")), prefix="t", default_ttl=30)
    adapter = TypeAdapter(list[int])
    started, release = asyncio.Event(), asyncio.Event()
    loads = 0

    async def loader() -> list[int]:
        nonlocal loads
        loads += 1
        started.set()
        await release.wait()
        return [loads]

    leader = asyncio.create_task(cache.get_or_load("ns", {}, adapter, loader))
    await started.wait()
    follower = asyncio.create_task(cache.get_or_load("ns", {}, adapter, loader))
    await asyncio.sleep(0.05)
    assert not follower.done()
    leader.cancel()
    await asyncio.sleep(0.05)
    release.set()
    assert await follower == ([2], False)
    with pytest.raises(asyncio.CancelledError):
        await leader


async def test_runner_does_not_retry_an_interrupted_commit(
    runner: TransactionRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lost_connection(self: Any) -> None:
        raise DBAPIError("COMMIT", {}, ConnectionResetError("reset"), connection_invalidated=True)

    monkeypatch.setattr(SessionTransaction, "commit", lost_connection)
    calls = 0

    async def work(uow: UnitOfWork) -> None:
        nonlocal calls
        calls += 1

    with pytest.raises(CommitOutcomeUnknownError):
        await runner(work)
    assert calls == 1


async def test_readiness_stays_up_once_the_database_was_reached(
    settings: Settings, db: Database, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(settings, database=db, redis=redis)
    async with LifespanManager(app), client_for(app) as client:
        assert (await client.get("/health/ready")).status_code == 200

        async def down(deadline_seconds: float = 2.0) -> bool:
            return False

        monkeypatch.setattr(app.state.container.db.primary, "ping", down)
        resp = await client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json()["status"] == "degraded"
    assert resp.json()["database"] == "down"


async def test_readiness_is_503_until_the_database_was_reached(
    settings: Settings, redis: Any
) -> None:
    dead = Database("postgresql+asyncpg://postgres:postgres@127.0.0.1:1/none")
    app = create_app(settings, database=dead, redis=redis)
    async with LifespanManager(app), client_for(app) as client:
        resp = await client.get("/health/ready")
    await dead.dispose()
    assert resp.status_code == 503
    assert resp.json()["status"] == "unavailable"


async def test_unknown_http_methods_share_one_metric_label(client: AsyncClient) -> None:
    await client.request("FOOBAR", "/api/v1/resources")
    metrics = (await client.get("/metrics")).text
    assert 'method="OTHER"' in metrics
    assert "FOOBAR" not in metrics
