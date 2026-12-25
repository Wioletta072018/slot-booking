#!/usr/bin/env bash
set -euo pipefail

owner_url="$(cat /run/secrets/owner_url)"
for name in aws_access_key_id aws_secret_access_key; do
    file="/run/secrets/backup/$name"
    if [ -s "$file" ]; then
        export "$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')=$(cat "$file")"
    fi
done
# Empty values from .env would confuse the aws CLI.
for var in AWS_REGION AWS_ENDPOINT_URL BACKUP_S3_URI; do
    [ -n "${!var:-}" ] || unset "$var"
done

pattern='^slots-[0-9]{8}T[0-9]{6}Z\.dump\.age$'

case "${1:-}" in
    backup)
        : "${BACKUP_AGE_RECIPIENT:?BACKUP_AGE_RECIPIENT is empty in deploy/server/.env: run ./server.sh init}"
        name="$(BACKUP_DATABASE_URL="$owner_url" AGE_RECIPIENTS="$BACKUP_AGE_RECIPIENT" \
            BACKUP_DIR=/backups BACKUP_S3_URI='' bash /job/backup.sh)"
        if [ -n "${BACKUP_S3_URI:-}" ]; then
            for file in "$name" "$name.sha256"; do
                aws s3 cp --only-show-errors "/backups/$file" "${BACKUP_S3_URI%/}/$file"
            done
            echo "also copied to ${BACKUP_S3_URI%/}/" >&2
        fi
        echo "$name"
        ;;
    restore)
        name="${2:?backup name or latest}"
        target="${3:?target database}"
        if [ ! -s /run/secrets/backup/age_identity ]; then
            echo "no private age key in deploy/server/secrets/backup/age_identity" >&2
            echo "put it back from where you keep it (see docs/SERVER.md)" >&2
            exit 1
        fi
        if [ "${4:-}" != "--from-s3" ]; then
            unset BACKUP_S3_URI
        fi
        [ "$name" = latest ] && name=""
        RESTORE_DATABASE_URL="${owner_url%/*}/$target" \
            AGE_IDENTITY_FILE=/run/secrets/backup/age_identity \
            RESTORE_SKIP_VERIFY=1 BACKUP_DIR=/backups \
            bash /job/restore.sh ${name:+"$name"}
        ;;
    prune)
        keep="${BACKUP_KEEP_DAYS:-14}"
        find /backups -maxdepth 1 -type f -name 'slots-*.dump.age' -printf '%f\n' \
            | grep -E "$pattern" | sort -r | tail -n +4 | while read -r file; do
                if [ -n "$(find "/backups/$file" -mtime "+$keep")" ]; then
                    rm -f "/backups/$file" "/backups/$file.sha256"
                    echo "deleted $file"
                fi
            done
        ;;
    list)
        if [ "${2:-}" = "--from-s3" ]; then
            : "${BACKUP_S3_URI:?BACKUP_S3_URI is not set in deploy/server/.env}"
            aws s3 ls "${BACKUP_S3_URI%/}/" | awk '{print $4}' | grep -E "$pattern" | sort -r
        else
            find /backups -maxdepth 1 -type f -name 'slots-*.dump.age' -printf '%f %s\n' \
                | grep -E '^slots-[0-9]{8}T[0-9]{6}Z\.dump\.age ' | sort -r \
                | awk '{printf "%s  %.1f MB\n", $1, $2 / 1048576}'
        fi
        ;;
    *)
        echo "usage: backup-job.sh backup|restore|prune|list" >&2
        exit 2
        ;;
esac
