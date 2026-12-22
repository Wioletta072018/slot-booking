from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import Callable

from pwdlib import PasswordHash

from app.core.errors import OverloadedError
from app.core.metrics import PASSWORD_HASHING

_hasher = PasswordHash.recommended()

# Unknown e-mails are checked against this hash so that they take as long as a
# wrong password.
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing")

_concurrency = 2
_max_wait = 5.0
_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def configure(*, concurrency: int, max_wait_seconds: float) -> None:
    global _concurrency, _max_wait
    _concurrency, _max_wait = concurrency, max_wait_seconds
    _semaphores.clear()


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _semaphores.get(loop)
    if semaphore is None:
        semaphore = _semaphores[loop] = asyncio.Semaphore(_concurrency)
    return semaphore


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, hashed: str | None) -> bool:
    if hashed is None:
        _hasher.verify(password, _DUMMY_HASH)
        return False
    return _hasher.verify(password, hashed)


async def _limited[T](operation: str, func: Callable[..., T], *args: object) -> T:
    started = time.perf_counter()
    semaphore = _semaphore()
    try:
        async with asyncio.timeout(_max_wait):
            await semaphore.acquire()
    except TimeoutError:
        PASSWORD_HASHING.labels(operation, "shed").observe(time.perf_counter() - started)
        raise OverloadedError(retry_after=2) from None
    try:
        result = await asyncio.to_thread(func, *args)
    finally:
        semaphore.release()
    PASSWORD_HASHING.labels(operation, "done").observe(time.perf_counter() - started)
    return result


async def hash_password_async(password: str) -> str:
    return await _limited("hash", hash_password, password)


async def verify_password_async(password: str, hashed: str | None) -> bool:
    return await _limited("verify", verify_password, password, hashed)


MIN_LENGTH = 10
MAX_LENGTH = 128  # caps hashing cost

# A short deny-list; it does not replace a breached-password check.
COMMON_PASSWORDS = frozenset(
    {
        "1234567890",
        "12345678910",
        "123456789a",
        "password123",
        "password12",
        "qwertyuiop",
        "1q2w3e4r5t",
        "qwerty1234",
        "iloveyou12",
        "administrator",
        "adminadmin",
        "letmein123",
        "welcome123",
        "passw0rd12",
        "abc1234567",
    }
)


def password_problem(password: str, email: str) -> str | None:
    """Why ``password`` is unacceptable for the account ``email``, or None."""
    lowered = password.lower()
    if not MIN_LENGTH <= len(password) <= MAX_LENGTH:
        return f"password must be {MIN_LENGTH} to {MAX_LENGTH} characters long"
    if lowered in COMMON_PASSWORDS:
        return "password is too common"
    if len(set(password)) < 4:
        return "password is too simple"
    local_part = email.split("@", 1)[0].lower()
    if len(local_part) >= 4 and local_part in lowered:
        return "password must not contain the e-mail"
    return None
