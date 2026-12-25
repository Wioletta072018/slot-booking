#!/bin/sh
slots_init() (
    set -eu
    owner_password="$(cat /run/secrets/owner_password)"
    app_password="$(cat /run/secrets/app_password)"
    psql -X -v ON_ERROR_STOP=1 --username "${POSTGRES_USER:-postgres}" --dbname postgres \
        --set=owner_password="$owner_password" --set=app_password="$app_password" <<'SQL'
CREATE ROLE slots_owner LOGIN PASSWORD :'owner_password';
CREATE ROLE slots_app LOGIN PASSWORD :'app_password';
CREATE DATABASE slots OWNER slots_owner;
REVOKE ALL ON DATABASE slots FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE slots TO slots_owner, slots_app;
SQL
)
slots_init
