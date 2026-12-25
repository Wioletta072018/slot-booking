#!/usr/bin/env bash
set -euo pipefail

: "${RESTORE_DATABASE_URL:?set RESTORE_DATABASE_URL}"
: "${AGE_IDENTITY_FILE:?set AGE_IDENTITY_FILE}"
here="$(cd "$(dirname "$0")" && pwd)"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

list() {
    if [ -n "${BACKUP_S3_URI:-}" ]; then
        aws s3 ls "${BACKUP_S3_URI%/}/" | awk '{print $4}'
    else
        ls -1 "${BACKUP_DIR:-./backups}"
    fi
}

fetch() {
    if [ -n "${BACKUP_S3_URI:-}" ]; then
        aws s3 cp --only-show-errors "${BACKUP_S3_URI%/}/$1" "$workdir/$1"
    else
        cp "${BACKUP_DIR:-./backups}/$1" "$workdir/$1"
    fi
}

name="${1:-$(list | grep -E '^slots-[0-9TZ]+\.dump\.age$' | sort | tail -n 1 || true)}"
if [ -z "$name" ]; then
    echo "no backup found" >&2
    exit 1
fi
echo "restoring $name"
fetch "$name"
fetch "$name.sha256"
(cd "$workdir" && sha256sum --check --quiet "$name.sha256")

tables="$(psql "$RESTORE_DATABASE_URL" -XAtc \
    "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")"
if [ "$tables" != "0" ]; then
    echo "the target database has $tables tables - restore into an empty one" >&2
    exit 1
fi

age --decrypt -i "$AGE_IDENTITY_FILE" "$workdir/$name" \
    | pg_restore --dbname="$RESTORE_DATABASE_URL" --exit-on-error --single-transaction \
        --no-owner --no-privileges

if [ "${RESTORE_SKIP_VERIFY:-0}" != "1" ]; then
    python "$here/verify_restore.py" "$RESTORE_DATABASE_URL"
fi
