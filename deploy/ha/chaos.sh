#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
dc() { docker compose -f compose.yml "$@"; }
URL=${URL:-http://localhost:8080}
TOKEN=${METRICS_TOKEN:-ha-stand-metrics-token-ha-stand-metrics-0123}

read_code() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$URL/api/v1/resources"
}
write_code() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 10 -H 'Content-Type: application/json' \
        -d "{\"email\":\"chaos-$RANDOM$RANDOM@example.com\",\"password\":\"chaos-password-123\"}" \
        "$URL/api/v1/auth/register"
}
replica_state() {  # prints 200 while the read replica serves reads
    curl -s --max-time 10 -H "Authorization: Bearer $TOKEN" "$URL/health/ready" \
        | grep -q '"available":true' && echo 200 || echo 503
}
pg_role() {  # pg_role <service>: primary, replica or down
    case "$(dc exec -T "$1" psql -U postgres -tAc 'select pg_is_in_recovery()' 2>/dev/null)" in
        f) echo primary ;;
        t) echo replica ;;
        *) echo down ;;
    esac
}
redis_master() {  # the Redis service that is master now (Sentinel may have swapped them)
    for service in redis-1 redis-2; do
        if dc exec -T "$service" redis-cli role 2>/dev/null | head -n 1 | grep -q '^master'; then
            echo "$service"
            return
        fi
    done
    echo "no Redis master found" >&2
    exit 1
}
quiet() {  # runs a command, shows its output only if it fails
    local out
    if ! out=$("$@" 2>&1); then
        echo "$out"
        echo "FAILED: $*"
        exit 1
    fi
}
reset_postgres() {
    # After a failover the old primary must not come back next to the promoted
    # replica: that would be two writable databases with different data. The stand
    # starts both from scratch instead (its data is discarded) and migrates again.
    quiet dc rm --stop --force --volumes pg-primary pg-replica
    quiet dc up --detach --wait pg-primary pg-replica
    quiet dc run --rm --no-deps -T migrate
    # New admin bootstrap and connection pools; --all also starts an API container
    # that an interrupted run left stopped. Plain docker restart: compose would check
    # the dependencies again.
    # shellcheck disable=SC2046
    quiet docker restart $(dc ps --all -q api-1 api-2)
}
expect() {  # expect <description> <expected code> <actual code>
    printf '  %-52s %s\n' "$1" "$3"
    if [ "$2" != "$3" ]; then
        echo "FAILED: expected $2"
        exit 1
    fi
}
wait_for() {  # wait_for <description> <command> <expected code>
    for _ in $(seq 1 60); do
        [ "$($2)" = "$3" ] && { expect "$1" "$3" "$3"; return; }
        sleep 1
    done
    expect "$1" "$3" "$($2)"
}

echo "== preparing the stand"
if [ "$(pg_role pg-replica)" = primary ]; then
    echo "  a previous run left the promoted replica as primary: recreating PostgreSQL"
    reset_postgres
fi
if ! out=$(dc up --detach --wait --no-recreate 2>&1); then
    echo "$out" | tail -n 15
    echo
    dc ps -a
    echo
    echo "FAILED: the stand does not start (see above); recreate it:"
    echo "  docker compose -f deploy/ha/compose.yml down -v && \\"
    echo "  docker compose -f deploy/ha/compose.yml up --build -d --wait"
    exit 1
fi

echo "== baseline"
wait_for "read" read_code 200
expect "write" 201 "$(write_code)"

echo "== one API process killed"
dc kill api-1 >/dev/null
for i in 1 2 3 4; do expect "read $i (served by api-2)" 200 "$(read_code)"; done
expect "write (served by api-2)" 201 "$(write_code)"
dc start api-1 >/dev/null

echo "== Redis master killed"
master=$(redis_master)
dc kill "$master" >/dev/null
expect "read right away (cache bypassed)" 200 "$(read_code)"
expect "write right away (rate limits in process memory)" 201 "$(write_code)"
sleep 10  # down-after-milliseconds 3 s plus the Sentinel election
expect "read after Sentinel promoted the other Redis" 200 "$(read_code)"
dc start "$master" >/dev/null

echo "== read replica killed"
wait_for "replica serving reads" replica_state 200
dc kill pg-replica >/dev/null
expect "read (falls back to the primary)" 200 "$(read_code)"
dc start pg-replica >/dev/null

echo "== primary killed, then the replica promoted"
wait_for "replica back and caught up" replica_state 200
dc kill pg-primary >/dev/null
expect "write during the outage (fast 503)" 503 "$(write_code)"
dc exec -T pg-replica pg_ctl promote -D /var/lib/postgresql/data >/dev/null
wait_for "write after promotion (multi-host DSN)" write_code 201

echo "== back to primary + replica for the next run (stand data discarded)"
reset_postgres
wait_for "read" read_code 200
expect "write" 201 "$(write_code)"
wait_for "replica serving reads" replica_state 200

echo "OK: all drills passed"
