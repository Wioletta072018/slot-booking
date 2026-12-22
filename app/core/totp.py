from __future__ import annotations

import hmac
import time
from datetime import UTC, datetime

import pyotp


def new_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, *, account: str, issuer: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=account, issuer_name=issuer)


def matching_step(
    secret: str, code: str, *, now: float | None = None, window: int = 1
) -> int | None:
    """Time step of ``code`` within ±``window`` steps of now, or None."""
    if not (code.isdigit() and len(code) == 6):
        return None
    totp = pyotp.TOTP(secret)
    moment = datetime.fromtimestamp(now if now is not None else time.time(), UTC)
    current = totp.timecode(moment)
    for step in sorted(
        range(current - window, current + window + 1), key=lambda s: abs(s - current)
    ):
        if hmac.compare_digest(totp.generate_otp(step), code):
            return step
    return None


def code_at(secret: str, when: float | None = None) -> str:
    moment = when if when is not None else time.time()
    return pyotp.TOTP(secret).at(datetime.fromtimestamp(moment, UTC))
