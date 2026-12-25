#!/bin/sh
set -eu
PGPASSWORD="$(cat /run/secrets/postgres_password)"
export PGPASSWORD
export PGOPTIONS="-c client_min_messages=warning"  # no NOTICE about existing grants
app_password="$(cat /run/secrets/app_password)"
exec psql -X -q -v ON_ERROR_STOP=1 -v app_password="'$app_password'" -f /least_privilege.sql
