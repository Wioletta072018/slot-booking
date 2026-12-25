#!/usr/bin/env bash
set -euo pipefail

: "${BACKUP_DATABASE_URL:?set BACKUP_DATABASE_URL}"
: "${AGE_RECIPIENTS:?set AGE_RECIPIENTS (age public keys)}"

name="slots-$(date -u +%Y%m%dT%H%M%SZ).dump.age"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

recipients=()
for key in $AGE_RECIPIENTS; do
    recipients+=(-r "$key")
done

pg_dump --dbname="$BACKUP_DATABASE_URL" --format=custom --compress=6 \
    | age "${recipients[@]}" -o "$workdir/$name"
(cd "$workdir" && sha256sum "$name" > "$name.sha256")

size="$(wc -c < "$workdir/$name")"
if [ "$size" -lt 1024 ]; then
    echo "backup is only $size bytes - refusing to store it" >&2
    exit 1
fi

if [ -n "${BACKUP_S3_URI:-}" ]; then
    aws s3 cp --only-show-errors "$workdir/$name" "${BACKUP_S3_URI%/}/$name"
    aws s3 cp --only-show-errors "$workdir/$name.sha256" "${BACKUP_S3_URI%/}/$name.sha256"
else
    dir="${BACKUP_DIR:-./backups}"
    mkdir -p "$dir"
    mv "$workdir/$name" "$workdir/$name.sha256" "$dir/"
fi
echo "$name"
