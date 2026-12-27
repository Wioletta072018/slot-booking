from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest
from httpx import AsyncClient

from app.models import Slot
from tests.conftest import ROOT, AuthUser, admin_dsn, recreate_database

TOOLS = ("pg_dump", "pg_restore", "psql", "age", "age-keygen")
pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in TOOLS), reason=f"needs {', '.join(TOOLS)}"
)


def plain(url: str, database: str | None = None) -> str:
    name = database or urlsplit(url).path.lstrip("/")
    return admin_dsn(url, name)


async def run(script: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    full_env = {
        **os.environ,
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        **env,
    }  # the scripts run `python` for the verifier: the one running the tests
    return await asyncio.to_thread(
        subprocess.run,
        ["bash", str(ROOT / "scripts" / script), *args],
        env=full_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def keygen(path: Path) -> str:
    """Writes an age identity to ``path`` and returns its public key."""
    tool = shutil.which("age-keygen")
    assert tool is not None
    subprocess.run([tool, "-o", str(path)], check=True, capture_output=True)  # noqa: S603
    result = subprocess.run(  # noqa: S603
        [tool, "-y", str(path)], check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


@pytest.fixture
def age_keys(tmp_path: Path) -> tuple[Path, str]:
    identity = tmp_path / "backup-key.txt"
    return identity, keygen(identity)


@pytest.fixture
async def restore_url(database_url: str) -> str:
    url = database_url.rsplit("/", 1)[0] + "/slots_restore_drill"
    await recreate_database(url)
    return plain(url)


async def test_backup_and_restore_drill(
    client: AsyncClient,
    alice: AuthUser,
    bob: AuthUser,
    make_slot: object,
    database_url: str,
    restore_url: str,
    age_keys: tuple[Path, str],
    tmp_path: Path,
) -> None:
    slot: Slot = await make_slot(capacity=2)  # type: ignore[operator]
    for user in (alice, bob):
        booked = await client.post(
            "/api/v1/bookings", json={"slot_id": slot.id}, headers=user.headers
        )
        assert booked.status_code == 201
    identity, public = age_keys
    backups = tmp_path / "backups"

    made = await run(
        "backup.sh",
        {
            "BACKUP_DATABASE_URL": plain(database_url),
            "AGE_RECIPIENTS": public,
            "BACKUP_DIR": str(backups),
        },
    )
    assert made.returncode == 0, made.stderr
    name = made.stdout.strip().splitlines()[-1]
    stored = backups / name
    assert stored.exists()
    assert (backups / f"{name}.sha256").exists()
    assert b"alice@example.com" not in stored.read_bytes()  # encrypted at rest

    restore_env = {
        "RESTORE_DATABASE_URL": restore_url,
        "AGE_IDENTITY_FILE": str(identity),
        "BACKUP_DIR": str(backups),
    }
    restored = await run("restore.sh", restore_env)
    assert restored.returncode == 0, restored.stdout + restored.stderr
    report = json.loads(restored.stdout[restored.stdout.index("{") :])
    assert report["ok"] is True
    assert report["rows"]["bookings"] == 2
    assert report["rows"]["users"] == 2

    conn = await asyncpg.connect(restore_url)
    try:
        assert await conn.fetchval("SELECT booked_count FROM slots WHERE id = $1", slot.id) == 2
        # the restored copy is a working database: sequences continue after the data
        await conn.execute("INSERT INTO resources (name) VALUES ('after restore')")
    finally:
        await conn.close()

    again = await run("restore.sh", restore_env)
    assert again.returncode == 1
    assert "restore into an empty one" in again.stderr


async def test_restore_refuses_tampered_or_foreign_backups(
    alice: AuthUser,
    database_url: str,
    restore_url: str,
    age_keys: tuple[Path, str],
    tmp_path: Path,
) -> None:
    identity, public = age_keys
    backups = tmp_path / "backups"
    made = await run(
        "backup.sh",
        {
            "BACKUP_DATABASE_URL": plain(database_url),
            "AGE_RECIPIENTS": public,
            "BACKUP_DIR": str(backups),
        },
    )
    assert made.returncode == 0, made.stderr
    name = made.stdout.strip().splitlines()[-1]
    env = {
        "RESTORE_DATABASE_URL": restore_url,
        "AGE_IDENTITY_FILE": str(identity),
        "BACKUP_DIR": str(backups),
    }

    other_identity = tmp_path / "other-key.txt"
    await asyncio.to_thread(keygen, other_identity)
    wrong_key = await run("restore.sh", {**env, "AGE_IDENTITY_FILE": str(other_identity)}, name)
    assert wrong_key.returncode != 0

    data = bytearray((backups / name).read_bytes())
    data[-10] ^= 0xFF
    (backups / name).write_bytes(bytes(data))
    tampered = await run("restore.sh", env, name)
    assert tampered.returncode != 0
    assert "FAILED" in tampered.stdout + tampered.stderr  # checksum mismatch

    missing = await run("restore.sh", {**env, "BACKUP_DIR": str(tmp_path / "empty")})
    assert missing.returncode != 0


async def test_verify_detects_broken_invariants(
    client: AsyncClient, alice: AuthUser, slot: Slot, database_url: str
) -> None:
    booked = await client.post("/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers)
    assert booked.status_code == 201
    dsn = plain(database_url)
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("UPDATE slots SET booked_count = 0")
    finally:
        await conn.close()
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, str(ROOT / "scripts/verify_restore.py"), dsn],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    report = json.loads(result.stdout)
    assert report["failures"] == ["slot counters match active bookings: 1 violations"]


FAKE_AWS = """#!/usr/bin/env bash
# Stands in for `aws s3 cp|ls` with a local folder; output format as the real CLI.
set -euo pipefail
root="$FAKE_S3_ROOT"
local_path() { echo "$root/${1#s3://}"; }
[ "$1" = s3 ] || exit 2
case "$2" in
  cp)
    src="$4"; dst="$5"
    if [[ "$src" == s3://* ]]; then cp "$(local_path "$src")" "$dst";
    else mkdir -p "$(dirname "$(local_path "$dst")")"; cp "$src" "$(local_path "$dst")"; fi ;;
  ls)
    dir="$(local_path "$3")"
    [ -d "$dir" ] || exit 1
    for f in "$dir"/*; do
      printf '2026-12-02 10:00:00 %10d %s\\n' "$(wc -c < "$f")" "$(basename "$f")"
    done ;;
  *) exit 2 ;;
esac
"""


async def test_backup_to_s3_and_restore_from_it(
    alice: AuthUser,
    database_url: str,
    restore_url: str,
    age_keys: tuple[Path, str],
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text(FAKE_AWS)
    aws.chmod(0o755)
    identity, public = age_keys
    s3 = {
        "BACKUP_S3_URI": "s3://backups/slot-booking/",
        "FAKE_S3_ROOT": str(tmp_path / "s3"),
        "PATH": f"{bin_dir}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}"
        + os.environ["PATH"],
    }
    made = await run(
        "backup.sh", {**s3, "BACKUP_DATABASE_URL": plain(database_url), "AGE_RECIPIENTS": public}
    )
    assert made.returncode == 0, made.stderr
    name = made.stdout.strip().splitlines()[-1]
    assert (tmp_path / "s3/backups/slot-booking" / name).exists()

    restored = await run(
        "restore.sh",
        {**s3, "RESTORE_DATABASE_URL": restore_url, "AGE_IDENTITY_FILE": str(identity)},
    )
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert f"restoring {name}" in restored.stdout
