#!/bin/sh
set -e

# Concurrent runs are safe (advisory lock in alembic/env.py). Set RUN_MIGRATIONS=0
# where a separate release step migrates (Fly release_command, k8s init container).
if [ "${RUN_MIGRATIONS:-1}" = "1" ]; then
    alembic upgrade "${MIGRATIONS_TARGET:-head}"
fi

# Proxy headers are handled by the app (TRUSTED_PROXY_HOPS / CLIENT_IP_HEADER).
# One worker per container keeps the per-process metrics and limits meaningful.
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port "${PORT:-8000}" \
    --workers "${WEB_CONCURRENCY:-1}" \
    --no-proxy-headers \
    --timeout-graceful-shutdown "${GRACEFUL_TIMEOUT:-20}" \
    --timeout-keep-alive 5 \
    --no-access-log \
    --no-server-header
