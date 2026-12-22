from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from pydantic import TypeAdapter, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.metrics import CACHE_REQUESTS
from app.core.resilience import CircuitBreaker

logger = logging.getLogger(__name__)

_UNAVAILABLE: Any = object()


class RedisGateway:
    def __init__(self, redis: Redis, breaker: CircuitBreaker) -> None:
        self.redis = redis
        self.breaker = breaker

    async def run[T](self, op: Callable[[Redis], Awaitable[T]], fallback: T, what: str) -> T:
        if not self.breaker.allow():
            return fallback
        try:
            result = await op(self.redis)
        except (RedisError, OSError):
            self.breaker.record_failure()
            logger.warning("redis %s failed, degrading", what, exc_info=True)
            return fallback
        except Exception:
            self.breaker.record_failure()
            raise
        self.breaker.record_success()
        return result

    async def ping(self) -> bool:
        return await self.run(lambda r: r.ping(), False, "ping")


class Cache:
    def __init__(
        self, gateway: RedisGateway, *, prefix: str, default_ttl: int, hold_ms: int = 0
    ) -> None:
        self._gw = gateway
        self._prefix = prefix
        self._ttl = default_ttl
        self._hold_ms = hold_ms
        self._inflight: dict[str, asyncio.Future[Any]] = {}

    def _version_key(self, namespace: str) -> str:
        return f"{self._prefix}:ver:{namespace}"

    def _hold_key(self, namespace: str) -> str:
        return f"{self._prefix}:hold:{namespace}"

    def build_key(self, namespace: str, version: int, params: Mapping[str, Any]) -> str:
        canonical = json.dumps(params, sort_keys=True, default=str, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()[:24]
        return f"{self._prefix}:{namespace}:v{version}:{digest}"

    async def invalidate(self, *namespaces: str) -> None:
        if not namespaces:
            return

        async def op(r: Redis) -> None:
            async with r.pipeline(transaction=False) as pipe:
                for ns in namespaces:
                    pipe.incr(self._version_key(ns))
                    if self._hold_ms:
                        pipe.set(self._hold_key(ns), 1, px=self._hold_ms)
                await pipe.execute()

        # On failure readers can see data up to one TTL old.
        await self._gw.run(op, None, f"invalidate {namespaces}")

    async def namespace_state(self, namespace: str) -> tuple[int, bool] | None:
        """``(version, held)``, or None when Redis is unavailable."""
        raw = await self._gw.run(
            lambda r: r.mget(self._version_key(namespace), self._hold_key(namespace)),
            _UNAVAILABLE,
            "version read",
        )
        if raw is _UNAVAILABLE:
            return None
        version, hold = raw
        return (int(version) if version is not None else 0), hold is not None

    async def get(self, key: str) -> bytes | None:
        value = await self._gw.run(lambda r: r.get(key), None, "get")
        return value.encode() if isinstance(value, str) else value

    async def set(self, key: str, value: bytes, ttl: int | None = None) -> None:
        await self._gw.run(lambda r: r.set(key, value, ex=ttl or self._ttl), None, "set")

    async def get_or_load[T](
        self,
        namespace: str,
        params: Mapping[str, Any],
        adapter: TypeAdapter[T],
        loader: Callable[[], Awaitable[T]],
        fresh_loader: Callable[[], Awaitable[T]] | None = None,
    ) -> tuple[T, bool]:
        """Return ``(value, hit)``. ``fresh_loader`` (a read from the primary) is used
        instead of ``loader`` while the namespace is held after a write."""
        state = await self.namespace_state(namespace)
        if state is None:
            CACHE_REQUESTS.labels("bypass").inc()
            key = self.build_key(namespace, -1, params)
            return await self._coalesce(key, loader), False

        version, held = state
        key = self.build_key(namespace, version, params)
        if not held:
            raw = await self.get(key)
            if raw is not None:
                try:
                    value = adapter.validate_json(raw)
                except ValidationError:  # written by a release with another schema
                    logger.info("cache: dropping undecodable entry %s", key)
                else:
                    CACHE_REQUESTS.labels("hit").inc()
                    return value, True

        CACHE_REQUESTS.labels("held" if held else "miss").inc()

        async def load_and_store() -> T:
            value = await (fresh_loader if held and fresh_loader else loader)()
            if not held:
                await self.set(key, adapter.dump_json(value))
            return value

        return await self._coalesce(key, load_and_store), False

    async def _coalesce[T](self, key: str, loader: Callable[[], Awaitable[T]]) -> T:
        """Single-flight: concurrent misses for one key share one load."""
        leader = self._inflight.get(key)
        if leader is not None:
            CACHE_REQUESTS.labels("coalesced").inc()
            try:
                result: T = await asyncio.shield(leader)
            except asyncio.CancelledError:
                if not leader.cancelled():
                    raise  # this request itself was cancelled
                return await loader()  # the leader's request was; load ourselves
            return result

        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._inflight[key] = future
        try:
            value = await loader()
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as exc:
            future.set_exception(exc)
            future.exception()  # retrieved here; followers re-raise it
            raise
        else:
            future.set_result(value)
            return value
        finally:
            del self._inflight[key]

    async def ping(self) -> bool:
        return await self._gw.ping()


RESOURCES_NS = "resources"


def slots_ns(resource_id: int) -> str:
    return f"slots:{resource_id}"
