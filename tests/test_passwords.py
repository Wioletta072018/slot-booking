from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator

import pytest

from app.core import passwords
from app.core.errors import OverloadedError
from app.core.passwords import password_problem


@pytest.fixture
def slow_hash(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, int]]:
    state = {"running": 0, "peak": 0}
    lock = threading.Lock()

    def fake_hash(password: str) -> str:
        with lock:
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
        time.sleep(0.2)
        with lock:
            state["running"] -= 1
        return "hashed:" + password

    monkeypatch.setattr(passwords, "hash_password", fake_hash)
    yield state
    passwords.configure(concurrency=2, max_wait_seconds=5)


async def test_hashing_runs_at_most_n_at_once(slow_hash: dict[str, int]) -> None:
    passwords.configure(concurrency=2, max_wait_seconds=5)
    results = await asyncio.gather(*(passwords.hash_password_async(f"p{i}") for i in range(6)))
    assert results == [f"hashed:p{i}" for i in range(6)]
    assert slow_hash["peak"] == 2


async def test_waiting_too_long_is_refused_fast(slow_hash: dict[str, int]) -> None:
    passwords.configure(concurrency=1, max_wait_seconds=0.05)
    first = asyncio.create_task(passwords.hash_password_async("first"))
    await asyncio.sleep(0.01)
    started = time.perf_counter()
    with pytest.raises(OverloadedError) as refused:
        await passwords.hash_password_async("second")
    assert time.perf_counter() - started < 0.15
    assert refused.value.headers["Retry-After"] == "2"
    assert await first == "hashed:first"  # the slot is released after the refusal


@pytest.mark.parametrize(
    ("password", "problem"),
    [
        ("short", "10 to 128 characters"),
        ("password123", "too common"),
        ("alice@example.com-x", "e-mail"),
        ("aaaaaaaaaaaaaa", "too simple"),
        ("a-perfectly-fine-passphrase", None),
    ],
)
def test_password_policy(password: str, problem: str | None) -> None:
    found = password_problem(password, "alice@example.com")
    if problem is None:
        assert found is None
    else:
        assert found is not None
        assert problem in found.lower()
