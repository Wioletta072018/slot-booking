from __future__ import annotations

import argparse
import asyncio
import secrets
import sys
import time

from app.core import totp
from app.core.crypto import b64url
from app.core.tokens import key_id, raw_public_key, signing_key_from_secret


def _describe(secret: str) -> str:
    public = signing_key_from_secret(secret).public_key()
    return f"kid={key_id(public)}\npublic_key={b64url(raw_public_key(public))}"


async def _reencrypt() -> int:
    from app.container import Container
    from app.core.config import get_settings
    from app.core.crypto import DecryptionError
    from app.services.rotation import reencrypt_totp_secrets

    container = Container.create(get_settings())
    try:
        result = await reencrypt_totp_secrets(container.writes, container.box)
    except DecryptionError as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return 1
    finally:
        await container.stop()
    print(f"checked={result.checked} reencrypted={result.reencrypted}")
    return 0


async def _unlock(email: str) -> int:
    from app.container import Container
    from app.core.config import get_settings
    from app.services.auth import normalize_email

    container = Container.create(get_settings())
    try:
        await container.redis.ping()  # the reset itself would ignore an outage
        await container.login_guard.reset(normalize_email(email))
    finally:
        await container.stop()
    print("unlocked")
    return 0


async def _seed_demo(users: int, days: int, remove: bool) -> int:
    from app.container import Container
    from app.core.cache import RESOURCES_NS, slots_ns
    from app.core.config import get_settings
    from app.services.demo import (
        DEMO_DOMAIN,
        DEMO_PASSWORD,
        DemoDataError,
        remove_demo,
        seed_demo,
    )

    settings = get_settings()
    if settings.is_production:
        print(
            "refused: demo data is for local and test stands, ENVIRONMENT=production",
            file=sys.stderr,
        )
        return 1
    container = Container.create(settings)
    sessions = container.db.primary.session_factory
    try:
        if remove:
            removed = await remove_demo(sessions)
            await container.cache.invalidate(RESOURCES_NS, *map(slots_ns, removed))
            print(f"removed: {len(removed)} demo resources and the @{DEMO_DOMAIN} users")
            return 0
        try:
            summary = await seed_demo(sessions, users=users, days=days)
        except DemoDataError as exc:
            print(f"stopped: {exc}", file=sys.stderr)
            return 1
        await container.cache.invalidate(RESOURCES_NS)
    finally:
        await container.stop()
    print(
        f"users={summary.users} resources={summary.resources} slots={summary.slots} "
        f"bookings={summary.bookings} (cancelled {summary.cancelled}) "
        f"full slots={summary.full_slots}"
    )
    print(f"any demo user can sign in: <name>@{DEMO_DOMAIN} / {DEMO_PASSWORD}")
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    parser.add_argument(
        "command",
        choices=[
            "keygen",
            "public-key",
            "totp-secret",
            "totp-now",
            "secret",
            "reencrypt",
            "unlock",
            "seed-demo",
        ],
    )
    parser.add_argument("--signing-key", help="for public-key: the JWT_SIGNING_KEY value")
    parser.add_argument("--email", help="for unlock: the account e-mail")
    parser.add_argument("--secret", help="for totp-now: a base32 TOTP secret")
    parser.add_argument("--users", type=int, default=150, help="for seed-demo")
    parser.add_argument("--days", type=int, default=14, help="for seed-demo: days ahead")
    parser.add_argument("--remove", action="store_true", help="for seed-demo: delete it")
    args = parser.parse_args(argv)

    if args.command == "seed-demo":
        if not 1 <= args.users <= 100_000 or not 1 <= args.days <= 365:
            parser.error("--users 1..100000, --days 1..365")
        sys.exit(asyncio.run(_seed_demo(args.users, args.days, args.remove)))
    if args.command == "totp-now":
        if not args.secret:
            parser.error("--secret is required")
        print(totp.code_at(args.secret, time.time()))
        return

    if args.command == "reencrypt":
        sys.exit(asyncio.run(_reencrypt()))
    if args.command == "unlock":
        if not args.email:
            parser.error("--email is required")
        sys.exit(asyncio.run(_unlock(args.email)))

    if args.command == "keygen":
        secret = secrets.token_urlsafe(48)
        print(f"JWT_SIGNING_KEY={secret}\n{_describe(secret)}")
    elif args.command == "public-key":
        if not args.signing_key:
            parser.error("--signing-key is required")
        print(_describe(args.signing_key))
    elif args.command == "totp-secret":
        print(totp.new_secret())
    else:
        print(secrets.token_urlsafe(48))


if __name__ == "__main__":
    main()
