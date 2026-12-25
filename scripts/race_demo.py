from __future__ import annotations

import argparse
import asyncio
import random
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx
import pyotp


async def login(
    client: httpx.AsyncClient,
    email: str,
    password: str,
    extra: dict[str, str] | None = None,
    totp_secret: str | None = None,
) -> dict[str, str]:
    for attempt in range(3):
        resp = await client.post(
            "/api/v1/auth/login", data={"username": email, "password": password}, headers=extra
        )
        resp.raise_for_status()
        body = resp.json()
        if not body.get("mfa_required"):
            break
        if not totp_secret:  # admins have 2FA
            raise SystemExit("admin has 2FA: pass --admin-totp-secret")
        resp = await client.post(
            "/api/v1/auth/login/mfa",
            json={"mfa_token": body["mfa_token"], "code": pyotp.TOTP(totp_secret).now()},
            headers=extra,
        )
        if resp.status_code == 401 and resp.json().get("code") == "invalid_otp" and attempt < 2:
            # A code works once: if a login a moment ago used it, wait for the next one.
            wait = 30 - time.time() % 30 + 1
            print(f"the 2FA code of this 30 s window was already used, next one in {wait:.0f}s")
            await asyncio.sleep(wait)
            continue
        resp.raise_for_status()
        body = resp.json()
        break
    return {"Authorization": f"Bearer {body['access_token']}", **(extra or {})}


async def make_user(client: httpx.AsyncClient, run_id: str, i: int, spoof: bool) -> dict[str, str]:
    # Sign-up/login are rate limited per client IP. To emulate N distinct clients
    # against an env with TRUSTED_PROXY_HOPS=1 and no real proxy (docker-compose),
    # pretend each user came through the proxy from its own address.
    extra = (
        {"X-Forwarded-For": f"10.{i // 65536 % 256}.{i // 256 % 256}.{i % 256}"} if spoof else None
    )
    email, password = f"race-{run_id}-{i}@example.com", f"Race-{run_id}-password"
    await _with_retry(
        lambda: client.post(
            "/api/v1/auth/register", json={"email": email, "password": password}, headers=extra
        )
    )
    return await login(client, email, password, extra)


async def _with_retry(send: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
    """Sign-ups hash passwords, and the API queues that work: under a burst it answers
    503 with Retry-After. A real client waits and repeats; so does this one."""
    for _ in range(10):
        resp = await send()
        if resp.status_code != 503:
            resp.raise_for_status()
            return resp
        await asyncio.sleep(float(resp.headers.get("Retry-After", "1")))
    resp.raise_for_status()
    return resp


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--admin-email", required=True)
    parser.add_argument("--admin-password", required=True)
    parser.add_argument("--admin-totp-secret", help="base32 TOTP secret of the admin")
    parser.add_argument("-n", type=int, default=50, help="parallel booking requests")
    parser.add_argument("--capacity", type=int, default=1)
    parser.add_argument(
        "--spoof-client-ips",
        action="store_true",
        help="give each user its own X-Forwarded-For (only for envs with TRUSTED_PROXY_HOPS=1 "
        "and no real proxy, e.g. docker-compose)",
    )
    args = parser.parse_args()

    run_id = uuid.uuid4().hex[:8]
    limits = httpx.Limits(max_connections=args.n + 5)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=60, limits=limits) as client:
        admin_ip = {"X-Forwarded-For": "10.255.255.254"} if args.spoof_client_ips else None
        admin = await login(
            client, args.admin_email, args.admin_password, admin_ip, args.admin_totp_secret
        )
        resource = await client.post(
            "/api/v1/resources", json={"name": f"race-demo-{run_id}"}, headers=admin
        )
        resource.raise_for_status()
        start = datetime.now(UTC).replace(microsecond=0) + timedelta(
            days=7,
            minutes=random.randint(0, 10_000),  # noqa: S311
        )
        slot = await client.post(
            f"/api/v1/resources/{resource.json()['id']}/slots",
            json={
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat(),
                "capacity": args.capacity,
            },
            headers=admin,
        )
        slot.raise_for_status()
        slot_id = slot.json()["id"]

        print(f"registering {args.n} users...")
        signups = asyncio.Semaphore(4)  # the race is about bookings, not sign-ups

        async def user(i: int) -> dict[str, str]:
            async with signups:
                return await make_user(client, run_id, i, args.spoof_client_ips)

        users = await asyncio.gather(*(user(i) for i in range(args.n)))

        print(f"firing {args.n} parallel bookings for slot {slot_id} (capacity {args.capacity})")
        started = time.perf_counter()
        responses = await asyncio.gather(
            *(client.post("/api/v1/bookings", json={"slot_id": slot_id}, headers=h) for h in users)
        )
        elapsed = time.perf_counter() - started

        outcome = Counter(
            "201 created" if r.status_code == 201 else f"{r.status_code} {r.json().get('code')}"
            for r in responses
        )
        for label, count in sorted(outcome.items()):
            print(f"  {label:<20} x{count}")
        print(f"  took {elapsed:.2f}s")

        slots = await client.get(
            f"/api/v1/resources/{resource.json()['id']}/slots", params={"include_past": True}
        )
        state = slots.json()[0]
        print(f"slot state: booked_count={state['booked_count']} capacity={state['capacity']}")
        ok = outcome.get("201 created") == args.capacity == state["booked_count"]
        print("OK: no double booking" if ok else "FAIL: invariant broken")
        raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(main())
