from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import asyncpg
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parent.parent

COUNTS = ("users", "resources", "slots", "bookings", "audit_log", "user_sessions")

# Each query returns the number of violations.
INVARIANTS = {
    "slot counters match active bookings": """
        SELECT count(*) FROM slots s
         WHERE s.booked_count <> (SELECT count(*) FROM bookings b
                                   WHERE b.slot_id = s.id AND b.status = 'active')
    """,
    "no slot over capacity": "SELECT count(*) FROM slots WHERE booked_count > capacity",
    "no duplicate active booking": """
        SELECT count(*) FROM (SELECT 1 FROM bookings WHERE status = 'active'
                               GROUP BY slot_id, user_id HAVING count(*) > 1) d
    """,
    "no overlapping slots of a resource": """
        SELECT count(*) FROM slots a JOIN slots b
          ON a.resource_id = b.resource_id AND a.id < b.id
         AND tstzrange(a.starts_at, a.ends_at) && tstzrange(b.starts_at, b.ends_at)
    """,
    "bookings point at existing slots and users": """
        SELECT count(*) FROM bookings b
         WHERE NOT EXISTS (SELECT 1 FROM slots s WHERE s.id = b.slot_id)
            OR NOT EXISTS (SELECT 1 FROM users u WHERE u.id = b.user_id)
    """,
}

PROTECTIONS = {
    "audit log trigger enabled": """
        SELECT count(*) FROM pg_trigger
         WHERE tgname = 'audit_log_append_only' AND tgenabled = 'O'
    """,
    "overlap exclusion constraint": """
        SELECT count(*) FROM pg_constraint
         WHERE conrelid = 'slots'::regclass AND contype = 'x'
    """,
    "one active booking per user and slot": """
        SELECT count(*) FROM pg_indexes WHERE indexname = 'uq_bookings_active_slot_user'
    """,
}

SEQUENCES = """
    SELECT c.relname AS tbl, a.attname AS col, pg_get_serial_sequence(c.relname, a.attname) AS seq
      FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
     WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
       AND a.attnum > 0 AND NOT a.attisdropped
       AND pg_get_serial_sequence(c.relname, a.attname) IS NOT NULL
"""


def expected_head() -> str:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise RuntimeError("no Alembic head found")
    return head


async def verify(dsn: str) -> dict[str, object]:
    conn = await asyncpg.connect(dsn)
    failures: list[str] = []
    report: dict[str, object] = {}
    try:
        version = await conn.fetchval("SELECT version_num FROM alembic_version")
        head = expected_head()
        report["schema_version"] = version
        if version != head:
            failures.append(f"schema version {version}, this code expects {head}")

        report["rows"] = {t: await conn.fetchval(f"SELECT count(*) FROM {t}") for t in COUNTS}  # noqa: S608

        for name, query in INVARIANTS.items():
            if violations := await conn.fetchval(query):
                failures.append(f"{name}: {violations} violations")
        for name, query in PROTECTIONS.items():
            if not await conn.fetchval(query):
                failures.append(f"missing: {name}")

        for row in await conn.fetch(SEQUENCES):
            last = await conn.fetchval(f"SELECT last_value FROM {row['seq']}")  # noqa: S608
            top = await conn.fetchval(
                f'SELECT coalesce(max("{row["col"]}"), 0) FROM "{row["tbl"]}"'  # noqa: S608
            )
            if top > last:
                failures.append(f"sequence {row['seq']} at {last} is behind max id {top}")
    finally:
        await conn.close()
    report["failures"] = failures
    report["ok"] = not failures
    return report


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: verify_restore.py postgresql://user:pass@host/db")
    dsn = sys.argv[1].replace("postgresql+asyncpg://", "postgresql://")
    report = asyncio.run(verify(dsn))
    print(json.dumps(report, indent=2))
    sys.exit(0 if report["ok"] else 1)


if __name__ == "__main__":
    main()
