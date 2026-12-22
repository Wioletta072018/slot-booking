from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import random
import time
from collections.abc import Callable
from enum import StrEnum

from app.core.metrics import EVENT_LOOP_LAG

logger = logging.getLogger(__name__)


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Breaker for an optional dependency (Redis, a read replica): while it is open,
    callers skip the dependency instead of waiting for a socket timeout.

    Not thread-safe; one instance per event loop.
    """

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        reset_timeout: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_started_at: float | None = None

    @property
    def state(self) -> BreakerState:
        if self._opened_at is None:
            return BreakerState.CLOSED
        if self._clock() - self._opened_at >= self.reset_timeout:
            return BreakerState.HALF_OPEN
        return BreakerState.OPEN

    def allow(self) -> bool:
        state = self.state
        if state is BreakerState.CLOSED:
            return True
        if state is BreakerState.OPEN:
            return False
        now = self._clock()
        # A probe that never reported back (cancelled request, unexpected error)
        # must not keep the breaker half-open forever.
        if self._probe_started_at is None or now - self._probe_started_at >= self.reset_timeout:
            self._probe_started_at = now
            return True
        return False

    def record_success(self) -> None:
        if self._opened_at is not None:
            logger.info("circuit %s closed", self.name)
        self._failures = 0
        self._opened_at = None
        self._probe_started_at = None

    def record_failure(self) -> None:
        self._failures += 1
        self._probe_started_at = None
        if self._opened_at is None and self._failures >= self.failure_threshold:
            logger.warning("circuit %s opened after %d failures", self.name, self._failures)
            self._opened_at = self._clock()
        elif self._opened_at is not None:
            self._opened_at = self._clock()

    def trip(self) -> None:
        self._failures = self.failure_threshold
        self._opened_at = self._clock()
        self._probe_started_at = None


_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "request_deadline", default=None
)


def set_deadline(seconds_from_now: float) -> contextvars.Token[float | None]:
    return _deadline.set(time.monotonic() + seconds_from_now)


def reset_deadline(token: contextvars.Token[float | None]) -> None:
    _deadline.reset(token)


def remaining_time() -> float | None:
    deadline = _deadline.get()
    return None if deadline is None else deadline - time.monotonic()


class RetryPolicy:
    """Exponential backoff with full jitter, limited by attempts and by the time
    left until the request deadline."""

    def __init__(
        self,
        attempts: int,
        *,
        base_delay: float = 0.05,
        max_delay: float = 1.0,
        min_budget: float = 0.25,
    ) -> None:
        self.attempts = attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.min_budget = min_budget

    def next_delay(self, attempt: int) -> float | None:
        """Delay before attempt ``attempt + 1``, or None to give up."""
        if attempt >= self.attempts:
            return None
        delay = random.uniform(0, min(self.max_delay, self.base_delay * 2**attempt))  # noqa: S311
        budget = remaining_time()
        if budget is not None and budget - delay < self.min_budget:
            return None
        return delay


async def watch_event_loop(stop: asyncio.Event, interval: float = 0.25) -> None:
    """Measures event loop lag: requests wait that long before any code runs for
    them, which the request latency histogram does not show."""
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        expected = loop.time() + interval
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)
        EVENT_LOOP_LAG.observe(max(0.0, loop.time() - expected))
