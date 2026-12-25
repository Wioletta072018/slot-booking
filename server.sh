#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
DIR="$ROOT/deploy/server"
ENV_FILE="$DIR/.env"
SECRETS="$DIR/secrets"
STATE="$DIR/state"
BACKUPS="$DIR/backups"
# Not "slot-booking": that is the local stand's project (docker-compose.yml in the
# root), with a volume slot-booking_pgdata and an image slot-booking-api.
PROJECT=slot-booking-server
IMAGE=slot-booking-server-api
BACKUP_IMAGE=slot-booking-server-backup:local
YES=0
DOMAIN=""

if [ -t 1 ]; then
    BOLD=$'\033[1m' GREEN=$'\033[32m' YELLOW=$'\033[33m' RED=$'\033[31m' DIM=$'\033[2m' RESET=$'\033[0m'
else
    BOLD="" GREEN="" YELLOW="" RED="" DIM="" RESET=""
fi

# --- output -------------------------------------------------------------------

step() { printf '\n%s== %s%s\n' "$BOLD" "$*" "$RESET"; }
ok() { printf '  %s✔%s %s\n' "$GREEN" "$RESET" "$*"; }
info() { printf '  %s\n' "$*"; }
warn() { printf '  %s!%s %s\n' "$YELLOW" "$RESET" "$*" >&2; }
die() {
    printf '\n%sОШИБКА:%s %s\n' "$RED" "$RESET" "$*" >&2
    exit 1
}

# --- settings and secrets -----------------------------------------------------

dc() { docker compose -p "$PROJECT" -f "$DIR/compose.yml" "$@"; }
tools() { dc --profile tools "$@"; }

# Last value of KEY in .env, without surrounding quotes.
env_get() {
    [ -f "$ENV_FILE" ] || return 0
    sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

env_set() {
    local key="$1" value="$2" tmp
    tmp="$(mktemp)"
    if grep -q "^$key=" "$ENV_FILE"; then
        awk -v k="$key" -v v="$value" 'index($0, k "=") == 1 { print k "=" v; next } { print }' \
            "$ENV_FILE" > "$tmp"
    else
        cat "$ENV_FILE" > "$tmp"
        printf '%s=%s\n' "$key" "$value" >> "$tmp"
    fi
    cat "$tmp" > "$ENV_FILE"
    rm -f "$tmp"
}

rand() {
    local n="${1:-48}" out
    out="$(LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom 2>/dev/null | head -c "$n" || true)"
    [ "${#out}" -eq "$n" ] || die "не удалось получить случайные данные из /dev/urandom"
    printf '%s' "$out"
}

rand_base32() {
    local out
    out="$(LC_ALL=C tr -dc 'A-Z2-7' < /dev/urandom 2>/dev/null | head -c 32 || true)"
    [ "${#out}" -eq 32 ] || die "не удалось получить случайные данные из /dev/urandom"
    printf '%s' "$out"
}

# Secrets are files: secrets/<group>/<name>. Containers run as other users, so the
# files are world-readable, inside secrets/ that only the owner can enter. The
# backup group (age private key, S3 keys) is read by root in the container only.
secret_path() { printf '%s/%s/%s' "$SECRETS" "$1" "$2"; }
secret_get() { cat "$(secret_path "$1" "$2")"; }
secret_exists() { [ -f "$(secret_path "$1" "$2")" ] && [ -s "$(secret_path "$1" "$2")" ]; }

secret_put() {
    local group="$1" name="$2" value="$3" mode=644 dir_mode=755 file
    if [ "$group" = backup ]; then
        mode=600 dir_mode=700
    fi
    mkdir -p "$SECRETS/$group"
    chmod 700 "$SECRETS"
    chmod "$dir_mode" "$SECRETS/$group"
    file="$(secret_path "$group" "$name")"
    if [ -d "$file" ]; then
        die "$file - папка вместо файла (её создал Docker, когда файла не было). Удалите: sudo rm -r '$file'"
    fi
    (umask 077 && printf '%s' "$value" > "$file.tmp")
    chmod "$mode" "$file.tmp"
    mv "$file.tmp" "$file"
}

REQUIRED_SECRETS="app/jwt_signing_key app/session_secret app/data_encryption_key
app/metrics_token app/redis_password app/first_admin_password app/first_admin_totp_secret
app/database_url app/migrations_database_url db/postgres_password db/owner_password
db/app_password monitoring/grafana_admin_password"

is_local_domain() {
    case "$DOMAIN" in
        localhost | *.localhost) return 0 ;;
        *) return 1 ;;
    esac
}

monitoring_on() { case "$(env_get COMPOSE_PROFILES)" in *monitoring*) return 0 ;; *) return 1 ;; esac; }

need_docker() {
    command -v docker > /dev/null 2>&1 || die "нет Docker. Установка: docs/SERVER.md, шаг 1"
    docker info > /dev/null 2>&1 || die "Docker не отвечает: запущен ли он? Есть ли у вас права (группа docker)?"
    local version major minor
    version="$(docker compose version --short 2> /dev/null || true)"
    [ -n "$version" ] || die "нет плагина docker compose (v2). Установка: docs/SERVER.md, шаг 1"
    version="${version#v}"
    major="${version%%.*}"
    minor="${version#*.}"
    minor="${minor%%.*}"
    if [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 20 ]; }; then
        die "docker compose $version слишком старый, нужен 2.20 или новее"
    fi
}

need_init() {
    [ -f "$ENV_FILE" ] || die "нет deploy/server/.env - сначала ./server.sh init"
    DOMAIN="$(env_get DOMAIN)"
    [ -n "$DOMAIN" ] || die "в deploy/server/.env не задан DOMAIN"
    local item missing=""
    for item in $REQUIRED_SECRETS; do
        if [ -d "$SECRETS/$item" ]; then
            die "$SECRETS/$item - папка вместо файла (её создал Docker). Удалите: sudo rm -r '$SECRETS/$item', затем ./server.sh init"
        fi
        [ -s "$SECRETS/$item" ] || missing="$missing $item"
    done
    [ -z "$missing" ] || die "нет секретов:$missing - запустите ./server.sh init"
    mkdir -p "$STATE/metrics" "$STATE/alertmanager" "$BACKUPS"
}

stack_running() { [ -n "$(dc ps --status running -q api-1 2> /dev/null)" ]; }
db_running() { [ -n "$(dc ps --status running -q db 2> /dev/null)" ]; }

ensure_db() {
    if ! db_running; then
        info "запускаю базу"
        dc up -d --wait --wait-timeout 120 db > /dev/null || die "база не запустилась: ./server.sh logs db"
    fi
}

confirm() {
    [ "$YES" = 1 ] && return 0
    [ -t 0 ] || die "нужно подтверждение: запустите в терминале или добавьте --yes"
    printf '%s' "$1 Введите домен ($DOMAIN), чтобы продолжить: "
    local answer
    read -r answer
    [ "$answer" = "$DOMAIN" ] || die "отменено"
}

ago() {
    local seconds=$(($(date -u +%s) - $1))
    if [ "$seconds" -lt 3600 ]; then
        printf '%d мин назад' $((seconds / 60))
    elif [ "$seconds" -lt 172800 ]; then
        printf '%d ч назад' $((seconds / 3600))
    else
        printf '%d дн назад' $((seconds / 86400))
    fi
}

mark_done() { date -u +%s > "$STATE/last_$1"; }

# Timestamps for node-exporter (textfile collector) -> alerts in alerts-server.yml.
write_metrics() {
    local file="$STATE/metrics/slot_booking.prom" name metric
    mkdir -p "$STATE/metrics"
    {
        for name in backup restore_check; do
            metric="slot_booking_${name}_last_success_timestamp_seconds"
            if [ -s "$STATE/last_$name" ]; then
                printf '# HELP %s Unix time of the last successful ./server.sh %s.\n' "$metric" "$name"
                printf '# TYPE %s gauge\n%s %s\n' "$metric" "$metric" "$(cat "$STATE/last_$name")"
            fi
        done
    } > "$file.tmp"
    chmod 644 "$file.tmp"
    mv "$file.tmp" "$file"
}

log_release() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$STATE/releases.log"; }

# --- images and releases --------------------------------------------------------

image_version() {
    docker image inspect -f '{{ index .Config.Labels "org.opencontainers.image.revision" }}' \
        "$IMAGE:$1" 2> /dev/null || true
}

# Names and contents of app/ and alembic/ under the directory in $0: the same files
# end up in the image (WORKDIR /srv), so equal digests mean the same code.
# shellcheck disable=SC2016  # expanded later by sh -c
CODE_DUMP='cd "$0" && files=$(find app alembic -type f ! -name "*.pyc" ! -name .DS_Store \
    ! -path "*/__pycache__/*" | LC_ALL=C sort) && printf "%s\n" "$files" && printf "%s\n" "$files" | xargs cat'

digest() {  # stdin -> first 12 hex digits of SHA-256
    if command -v sha256sum > /dev/null 2>&1; then sha256sum; else shasum -a 256; fi | cut -c1-12
}

# Is api-1 running the code that is in this folder now?
code_check() {
    local disk running
    disk="$(sh -c "$CODE_DUMP" "$ROOT" | digest)"
    if ! running="$(dc exec -T api-1 sh -c "$CODE_DUMP" /srv 2> /dev/null | digest)"; then
        warn "не удалось прочитать код из api-1"
        return 0
    fi
    if [ "$disk" = "$running" ]; then
        ok "работает код из этой папки ($disk)"
    else
        warn "код в папке ($disk) не тот, что работает ($running): ./server.sh update"
    fi
}

# Builds the API image from the code in this folder; prints the new tag.
build_image() {
    local commit tag attempt
    commit="$(git -C "$ROOT" rev-parse --short=12 HEAD 2> /dev/null || true)"
    if [ -n "$commit" ] && [ -n "$(git -C "$ROOT" status --porcelain --untracked-files=no 2> /dev/null)" ]; then
        commit="$commit-modified"
    fi
    tag="${commit:-manual}-$(date -u +%Y%m%d%H%M%S)"
    for attempt in 1 2 3; do
        if docker build --pull --build-arg GIT_COMMIT="$tag" -t "$IMAGE:$tag" "$ROOT" >&2; then
            printf '%s' "$tag"
            return 0
        fi
        # BuildKit on Docker Desktop sometimes drops its connection; a retry helps.
        [ "$attempt" -lt 3 ] && warn "сборка не удалась, попытка $((attempt + 1)) из 3" && sleep 3
    done
    return 1
}

promote() {
    if docker image inspect "$IMAGE:current" > /dev/null 2>&1; then
        docker tag "$IMAGE:current" "$IMAGE:previous"
    fi
    docker tag "$IMAGE:$1" "$IMAGE:current"
}

ensure_api_image() {
    if ! docker image inspect "$IMAGE:current" > /dev/null 2>&1; then
        step "Сборка образа API (первый раз несколько минут)"
        local tag
        tag="$(build_image)" || die "сборка не удалась - вывод выше"
        promote "$tag"
        ok "образ $IMAGE:$tag"
    fi
}

ensure_backup_image() {
    if ! docker image inspect "$BACKUP_IMAGE" > /dev/null 2>&1; then
        info "собираю образ для бэкапов"
        tools build backup > /dev/null 2>&1 || tools build backup >&2 || die "образ для бэкапов не собрался"
    fi
}

# Keeps the five newest builds besides current and previous.
prune_images() {
    docker image ls "$IMAGE" --format '{{.Tag}}' | grep -vE '^(current|previous|<none>)$' \
        | tail -n +6 | while read -r tag; do
            docker rmi "$IMAGE:$tag" > /dev/null 2>&1 || true
        done
    docker image prune -f > /dev/null 2>&1 || true
}

# Restarts the API containers one at a time: Caddy sends traffic to the other one.
roll_api() {
    local svc
    for svc in api-1 api-2; do
        info "перезапуск $svc"
        dc up -d --no-deps --force-recreate --wait --wait-timeout 180 "$svc" > /dev/null 2>&1 \
            || { warn "$svc не стал healthy"; dc logs --tail 40 "$svc" >&2 || true; return 1; }
    done
}

render_alertmanager() {
    local file="$STATE/alertmanager/alertmanager.yml" email chat host port user from security
    mkdir -p "$STATE/alertmanager"
    email="$(env_get ALERT_EMAIL)"
    chat="$(env_get TELEGRAM_CHAT_ID)"
    host="$(env_get SMTP_HOST)"
    port="$(env_get SMTP_PORT)"
    user="$(env_get SMTP_USERNAME)"
    from="$(env_get MAIL_FROM)"
    security="$(env_get SMTP_SECURITY)"
    if [ -n "$email" ] && [ -z "$host" ]; then
        warn "ALERT_EMAIL задан, но нет SMTP_HOST - алерты по почте не уйдут"
        email=""
    fi
    if [ -n "$chat" ] && ! printf '%s' "$chat" | grep -qE '^-?[0-9]+$'; then
        warn "TELEGRAM_CHAT_ID должен быть числом - Telegram пропущен"
        chat=""
    fi
    if [ -n "$chat" ] && ! secret_exists monitoring telegram_bot_token; then
        warn "нет токена бота: ./server.sh secret set telegram_bot_token - Telegram пропущен"
        chat=""
    fi
    q() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/''/g")"; }
    {
        echo "# Generated by ./server.sh from deploy/server/.env: edit .env, not this file."
        echo "global:"
        echo "  resolve_timeout: 5m"
        if [ -n "$email" ]; then
            port="${port:-587}"
            echo "  smtp_smarthost: $(q "$host:$port")"
            echo "  smtp_from: $(q "${from:-$email}")"
            if [ -n "$user" ]; then
                echo "  smtp_auth_username: $(q "$user")"
                if secret_exists monitoring smtp_password; then
                    echo "  smtp_auth_password_file: /etc/alertmanager/secrets/smtp_password"
                fi
            fi
            # Port 465 is TLS from the first byte; STARTTLS applies to the others.
            if [ "$port" = 465 ] || [ "$security" = none ]; then
                echo "  smtp_require_tls: false"
            else
                echo "  smtp_require_tls: true"
            fi
        fi
        cat << 'YAML'
route:
  receiver: default
  group_by: [alertname, severity]
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h
  routes:
    - matchers: ['severity="critical"']
      receiver: default
      group_wait: 10s
      repeat_interval: 1h
inhibit_rules:
  - source_matchers: ['alertname="SlotBookingNoInstances"']
    target_matchers: ['alertname=~"SlotBookingApiDown|SlotBookingHighErrorRate|SlotBookingHighLatency"']
  - source_matchers: ['alertname=~"SlotBookingRedisDown|SlotBookingDbPoolSaturated"']
    target_matchers: ['alertname="SlotBookingHighLatency"']
  - source_matchers: ['alertname="SlotBookingDiskSpaceCritical"']
    target_matchers: ['alertname="SlotBookingDiskSpaceLow"']
receivers:
  - name: default
YAML
        if [ -n "$email" ]; then
            echo "    email_configs:"
            echo "      - to: $(q "$email")"
            echo "        send_resolved: true"
        fi
        if [ -n "$chat" ]; then
            echo "    telegram_configs:"
            echo "      - bot_token_file: /etc/alertmanager/secrets/telegram_bot_token"
            echo "        chat_id: $chat"
            echo "        send_resolved: true"
        fi
    } > "$file.tmp"
    chmod 644 "$file.tmp"
    if cmp -s "$file.tmp" "$file"; then
        rm -f "$file.tmp"
    else
        mv "$file.tmp" "$file"
        ALERTMANAGER_CHANGED=1
    fi
    ALERT_TARGETS="${email:+почта $email}${email:+${chat:+, }}${chat:+Telegram $chat}"
}

# --- checks -------------------------------------------------------------------

https_port() {
    local port
    port="$(env_get HTTPS_PORT)"
    printf '%s' "${port:-443}"
}

# Value of a port setting, with the default compose.yml uses.
setting() {
    local value
    value="$(env_get "$1")"
    printf '%s' "${value:-$2}"
}

PORT_SETTINGS="HTTP_PORT:80 HTTPS_PORT:443 GRAFANA_PORT:3000 PROMETHEUS_PORT:9090 ALERTMANAGER_PORT:9093"

# The .env setting that controls a published port.
port_setting() {
    local item
    for item in $PORT_SETTINGS; do
        if [ "$(setting "${item%%:*}" "${item#*:}")" = "$1" ]; then
            printf '%s' "${item%%:*}"
            return 0
        fi
    done
    return 1
}

# Who listens on a port: a container, else a process (ss on Linux, lsof on macOS).
port_holder() {
    local who
    who="$(docker ps --format '{{.Names}}\t{{.Ports}}' 2> /dev/null \
        | grep -E "[:.]$1->" | cut -f1 | head -n 1 || true)"
    if [ -n "$who" ]; then
        printf 'контейнер %s' "$who"
    elif command -v ss > /dev/null 2>&1; then
        ss -Hltnp "sport = :$1" 2> /dev/null | head -n 1 || true
    elif command -v lsof > /dev/null 2>&1; then
        lsof -nP -iTCP:"$1" -sTCP:LISTEN 2> /dev/null | awk 'NR == 2 {print "программа " $1 " (PID " $2 ")"}' || true
    fi
}

# First port from $1 up that nothing listens on and that is not in the list $2.
free_port() {
    local port="$1" tries=0
    while [ "$tries" -lt 200 ]; do
        case " $2 " in
            *" $port "*) ;;
            *) [ -z "$(port_holder "$port")" ] && { printf '%s' "$port"; return 0; } ;;
        esac
        port=$((port + 1)) tries=$((tries + 1))
    done
    return 1
}

ask() {
    local answer
    printf '%s' "$1"
    read -r answer
    case "$answer" in "" | y | Y | yes | д | Д | да) return 0 ;; *) return 1 ;; esac
}

# Before starting: every published port must be free or held by this stack.
# Taken monitoring ports (and 80/443 on a *.localhost rehearsal) get free ones,
# written to .env after asking. On a real server 80 and 443 must be freed:
# Let's Encrypt checks the domain through port 80.
check_ports() {
    local item var port holder base used="" fixes="" blocked="" fix next
    for item in $PORT_SETTINGS; do
        var="${item%%:*}"
        case "$var" in HTTP_PORT | HTTPS_PORT) ;; *) monitoring_on || continue ;; esac
        used="$used $(setting "$var" "${item#*:}")"
    done
    for item in $PORT_SETTINGS; do
        var="${item%%:*}"
        case "$var" in HTTP_PORT | HTTPS_PORT) ;; *) monitoring_on || continue ;; esac
        port="$(setting "$var" "${item#*:}")"
        holder="$(port_holder "$port")"
        case "$holder" in "" | "контейнер $PROJECT-"*) continue ;; esac
        warn "порт $port ($var) занят: $holder"
        case "$var" in
            HTTP_PORT) base=8080 ;;
            HTTPS_PORT) base=8443 ;;
            *) base=$((port + 1)) ;;
        esac
        if [ "${var#HTTP}" != "$var" ] && ! is_local_domain; then
            blocked="$blocked $port"
            continue
        fi
        next="$(free_port "$base" "$used")" || die "не нашёл свободный порт для $var"
        used="$used $next"
        fixes="$fixes $var=$next"
        [ "$var" = HTTPS_PORT ] && fixes="$fixes PUBLIC_URL=https://$DOMAIN:$next"
    done
    [ -z "$blocked" ] || die "порты$blocked нужны Caddy для HTTPS и получения сертификата. Освободите их (кем заняты - выше)"
    [ -n "$fixes" ] || return 0
    info "свободные:$fixes"
    if [ "$YES" = 1 ] || { [ -t 0 ] && ask "  Записать это в deploy/server/.env? [Y/n] "; }; then
        for fix in $fixes; do env_set "${fix%%=*}" "${fix#*=}"; done
        ok "записано в deploy/server/.env"
    else
        die "впишите в deploy/server/.env:$fixes - и снова ./server.sh up"
    fi
}

site_url() {
    local port
    port="$(https_port)"
    if [ "$port" = 443 ]; then printf 'https://%s' "$DOMAIN"; else printf 'https://%s:%s' "$DOMAIN" "$port"; fi
}

# curl through Caddy on this machine: checks the certificate, not the DNS.
site_get() {
    local port opts=()
    port="$(https_port)"
    if is_local_domain; then
        dc exec -T caddy cat /data/caddy/pki/authorities/local/root.crt > "$STATE/caddy-root.crt" 2> /dev/null \
            || return 1
        opts=(--cacert "$STATE/caddy-root.crt")
    fi
    curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 15 --resolve "$DOMAIN:$port:127.0.0.1" \
        ${opts[@]+"${opts[@]}"} "https://$DOMAIN:$port$1" 2> /dev/null
}

check_site() {
    local code=""
    for _ in $(seq 1 30); do
        code="$(site_get /health/live || true)"
        [ "$code" = 200 ] && break
        sleep 3
    done
    if [ "$code" = 200 ]; then
        ok "$(site_url) отвечает по HTTPS"
        return 0
    fi
    warn "$(site_url)/health/live не ответил 200 (последний ответ: ${code:-нет})"
    if ! is_local_domain; then
        info "Частые причины: DNS-запись A домена ещё не указывает на этот сервер;"
        info "порты 80 и 443 закрыты файрволом или у хостера; см. ./server.sh logs caddy"
    fi
    return 1
}

run_smoke() {
    local commit="${1:-}" bundle=""
    is_local_domain && bundle=/caddy/caddy/pki/authorities/local/root.crt
    SMOKE_EXPECTED_COMMIT="$commit" SMOKE_CA_BUNDLE="$bundle" tools run --rm --no-deps -T smoke
}

# --- commands: first start ------------------------------------------------------

cmd_init() {
    local domain="" email="" acme=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --domain) domain="${2:-}"; shift 2 ;;
            --email) email="${2:-}"; shift 2 ;;
            --acme-email) acme="${2:-}"; shift 2 ;;
            --yes) YES=1; shift ;;
            *) die "неизвестный параметр: $1 (./server.sh help)" ;;
        esac
    done
    need_docker
    mkdir -p "$SECRETS" "$STATE/metrics" "$STATE/alertmanager" "$BACKUPS"
    chmod 700 "$SECRETS" "$BACKUPS"

    step "Настройки: deploy/server/.env"
    if [ -f "$ENV_FILE" ]; then
        ok ".env уже есть - не меняю"
    else
        if [ -z "$domain" ] && [ -t 0 ]; then
            printf '  Домен сайта (A-запись должна указывать на этот сервер; для репетиции на своём компьютере: slots.localhost): '
            read -r domain
        fi
        if [ -z "$email" ] && [ -t 0 ]; then
            printf '  E-mail администратора: '
            read -r email
        fi
        printf '%s' "$domain" | grep -qE '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$' \
            || die "домен '$domain' не подходит (пример: slots.example.com)"
        printf '%s' "$email" | grep -qE '^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$' \
            || die "e-mail '$email' не подходит"
        acme="${acme:-$email}"
        sed -e "s|^DOMAIN=.*|DOMAIN=$domain|" -e "s|^ACME_EMAIL=.*|ACME_EMAIL=$acme|" \
            -e "s|^FIRST_ADMIN_EMAIL=.*|FIRST_ADMIN_EMAIL=$email|" "$DIR/env.example" > "$ENV_FILE"
        chmod 600 "$ENV_FILE"
        ok "создан deploy/server/.env (домен $domain)"
    fi
    DOMAIN="$(env_get DOMAIN)"

    step "Секреты: deploy/server/secrets/"
    local fresh_db=1
    if docker volume inspect "${PROJECT}_pgdata" > /dev/null 2>&1; then
        fresh_db=0
    fi
    local created=0 item group name pw
    for item in db/postgres_password db/owner_password db/app_password; do
        group="${item%/*}" name="${item#*/}"
        if ! secret_exists "$group" "$name"; then
            [ "$fresh_db" = 1 ] || die "база сервера (том ${PROJECT}_pgdata) уже создана, а пароля $item нет. Верните secrets из копии: ./server.sh import-secrets; или удалите стек вместе с базой: ./server.sh destroy"
            secret_put "$group" "$name" "$(rand 40)"
            created=$((created + 1))
        fi
    done
    for name in jwt_signing_key session_secret data_encryption_key metrics_token redis_password; do
        if ! secret_exists app "$name"; then
            secret_put app "$name" "$(rand 48)"
            created=$((created + 1))
        fi
    done
    if ! secret_exists app first_admin_password; then
        secret_put app first_admin_password "$(rand 24)"
        created=$((created + 1))
    fi
    if ! secret_exists app first_admin_totp_secret; then
        secret_put app first_admin_totp_secret "$(rand_base32)"
        created=$((created + 1))
    fi
    pw="$(secret_get db app_password)"
    secret_put app database_url "postgresql://slots_app:$pw@db:5432/slots"
    pw="$(secret_get db owner_password)"
    secret_put app migrations_database_url "postgresql://slots_owner:$pw@db:5432/slots"
    if ! secret_exists monitoring grafana_admin_password; then
        secret_put monitoring grafana_admin_password "$(rand 24)"
        created=$((created + 1))
    fi
    if [ "$created" -gt 0 ]; then ok "создано секретов: $created"; else ok "все секреты уже есть"; fi

    step "Ключ шифрования бэкапов (age)"
    local recipient identity
    recipient="$(env_get BACKUP_AGE_RECIPIENT)"
    if [ -n "$recipient" ]; then
        ok "ключ уже задан: $recipient"
    else
        if secret_exists backup age_identity; then
            identity="$(secret_get backup age_identity)"
        elif command -v age-keygen > /dev/null 2>&1; then
            identity="$(age-keygen 2> /dev/null)"
        else
            ensure_backup_image
            identity="$(docker run --rm --entrypoint age-keygen "$BACKUP_IMAGE" 2> /dev/null)"
        fi
        recipient="$(printf '%s\n' "$identity" | sed -n 's/^# public key: //p')"
        [ -n "$recipient" ] || die "не удалось создать ключ age"
        secret_put backup age_identity "$identity"
        env_set BACKUP_AGE_RECIPIENT "$recipient"
        ok "создан ключ; публичный: $recipient"
    fi

    step "Готово"
    cat << EOF
  ${BOLD}Обязательно сохраните копию секретов вне сервера.${RESET} Без них бэкап не
  расшифровать, а 2FA администраторов не прочитать:
      ./server.sh export-secrets     зашифрованный архив под паролем
  и скачайте его к себе (scp), храните рядом с паролями.

  Дальше:
      nano deploy/server/.env        почта (SMTP), алерты, S3 - по желанию
      ./server.sh doctor             проверка сервера перед запуском
      ./server.sh up                 запуск
EOF
}

cmd_doctor() {
    need_docker
    step "Проверка сервера"
    ok "Docker $(docker version -f '{{.Server.Version}}' 2> /dev/null), compose $(docker compose version --short)"
    if [ -f "$ENV_FILE" ]; then
        DOMAIN="$(env_get DOMAIN)"
        ok "домен в настройках: $DOMAIN"
    else
        warn "нет deploy/server/.env - ./server.sh init"
    fi
    if command -v free > /dev/null 2>&1; then
        local mem
        mem="$(free -m | awk '/^Mem:/ {print $2}')"
        if [ "$mem" -lt 1800 ]; then
            warn "памяти ${mem} МБ: нужно от 2 ГБ (с мониторингом - от 3 ГБ, или COMPOSE_PROFILES= в .env)"
        else
            ok "память ${mem} МБ"
        fi
    fi
    local free_gb
    free_gb="$(df -Pk "$DIR" | awk 'NR == 2 {printf "%d", $4 / 1048576}')"
    if [ "$free_gb" -lt 10 ]; then warn "свободно ${free_gb} ГБ на диске: мало для базы, бэкапов и образов"; else ok "свободно на диске ${free_gb} ГБ"; fi
    if [ -n "$DOMAIN" ] && ! is_local_domain; then
        local resolved=""
        if command -v getent > /dev/null 2>&1; then
            resolved="$(getent ahostsv4 "$DOMAIN" 2> /dev/null | awk 'NR == 1 {print $1}')"
        fi
        if [ -n "$resolved" ]; then
            ok "$DOMAIN указывает на $resolved - должен быть адрес этого сервера"
        else
            warn "$DOMAIN не находится в DNS: добавьте A-запись на IP сервера (Let's Encrypt без неё не выдаст сертификат)"
        fi
    fi
    if [ -f "$ENV_FILE" ] && ! stack_running; then
        local item var port busy
        for item in $PORT_SETTINGS; do
            var="${item%%:*}"
            case "$var" in
                HTTP_PORT | HTTPS_PORT) ;;
                *) monitoring_on || continue ;;
            esac
            port="$(setting "$var" "${item#*:}")"
            busy="$(port_holder "$port")"
            if [ -n "$busy" ]; then
                warn "порт $port ($var) занят: $busy - поменяйте $var в deploy/server/.env"
            else
                ok "порт $port ($var) свободен"
            fi
        done
    fi
    if command -v ufw > /dev/null 2>&1; then
        local ufw
        ufw="$(ufw status 2> /dev/null | head -n 1 || true)"
        if [ -n "$ufw" ]; then info "файрвол: $ufw (нужны 22, 80, 443)"; fi
    fi
    if command -v systemctl > /dev/null 2>&1; then
        if systemctl is-enabled slot-booking-nightly.timer > /dev/null 2>&1; then
            ok "ночной таймер включён"
        else
            warn "ночной таймер не включён: ./server.sh install-timers"
        fi
    fi
}

cmd_up() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) YES=1 ;;
            *) die "неизвестный параметр: $1" ;;
        esac
        shift
    done
    need_docker
    need_init
    check_ports
    monitoring_on && render_alertmanager
    ensure_api_image
    step "Запуск ($DOMAIN)"
    local log
    log="$(mktemp)"
    if ! dc up -d --wait --wait-timeout 300 2>&1 | tee "$log"; then
        if grep -q 'port is already allocated\|address already in use' "$log"; then
            local port var who
            port="$(sed -n -e 's/.*Bind for [^ ]*:\([0-9][0-9]*\) failed.*/\1/p' \
                -e 's/.*:\([0-9][0-9]*\): bind: address already in use.*/\1/p' "$log" | head -n 1)"
            rm -f "$log"
            [ -n "$port" ] || die "занят один из портов (см. строку выше); кем - ./server.sh doctor"
            var="$(port_setting "$port" || true)"
            who="$(port_holder "$port")"
            printf '\n%sПорт %s занят%s%s.\n' "$RED" "$port" "$RESET" "${who:+: $who}" >&2
            case "$var" in
                GRAFANA_PORT | PROMETHEUS_PORT | ALERTMANAGER_PORT)
                    echo "  Дайте мониторингу другой порт и запустите снова:" >&2
                    echo "      echo $var=$(free_port $((port + 1)) "$port" || echo $((port + 1))) >> deploy/server/.env" >&2
                    echo "      ./server.sh up" >&2
                    ;;
                HTTP_PORT | HTTPS_PORT)
                    echo "  Освободите порт или, для репетиции на своём компьютере, задайте в" >&2
                    echo "  deploy/server/.env HTTP_PORT=8080, HTTPS_PORT=8443 и" >&2
                    echo "  PUBLIC_URL=https://$DOMAIN:8443, затем ./server.sh up" >&2
                    ;;
            esac
            exit 1
        fi
        rm -f "$log"
        dc ps -a >&2 || true
        dc logs --tail 40 migrate grants api-1 caddy >&2 || true
        die "стек не поднялся - вывод выше; подробнее: ./server.sh logs <сервис>"
    fi
    rm -f "$log"
    ok "все контейнеры работают"
    if [ "${ALERTMANAGER_CHANGED:-0}" = 1 ] && monitoring_on; then
        dc restart alertmanager > /dev/null && ok "Alertmanager перечитал настройки алертов"
    fi
    check_site || true
    write_metrics
    local url
    url="$(site_url)"
    cat << EOF

  Сайт:         $url/
  Swagger:      $url/docs
  Админка:      $url/admin      вход: ./server.sh admin
  Состояние:    ./server.sh status
EOF
    if is_local_domain; then
        echo "  Репетиция: сертификат выдал сам Caddy, браузер предупредит. Chrome и Firefox"
        echo "  открывают *.localhost сами; Safari - после строки '127.0.0.1 $DOMAIN' в /etc/hosts."
    fi
    if monitoring_on; then
        echo "  Мониторинг:   ./server.sh monitoring"
        [ -n "${ALERT_TARGETS:-}" ] || echo "  ${YELLOW}Алерты никуда не уходят:${RESET} задайте ALERT_EMAIL или TELEGRAM_CHAT_ID в .env"
    fi
}

# --- commands: every day ------------------------------------------------------

cmd_status() {
    need_docker
    need_init
    step "Контейнеры"
    dc ps -a --format 'table {{.Service}}\t{{.Status}}'
    step "Версия"
    info "работает:  $(image_version current)"
    local previous
    previous="$(image_version previous)"
    info "предыдущая: ${previous:-нет} ${DIM}(./server.sh rollback вернёт её)${RESET}"
    if stack_running; then code_check; fi
    step "Сайт"
    local code
    code="$(site_get /health/live || true)"
    if [ "$code" = 200 ]; then ok "$(site_url) - 200"; else warn "$(site_url) - ${code:-нет ответа}"; fi
    if ! is_local_domain && command -v openssl > /dev/null 2>&1; then
        local until
        until="$(echo | openssl s_client -servername "$DOMAIN" -connect "127.0.0.1:$(https_port)" 2> /dev/null \
            | openssl x509 -noout -enddate 2> /dev/null | sed 's/notAfter=//' || true)"
        [ -n "$until" ] && info "сертификат действует до: $until (Caddy продлевает сам)"
    fi
    if stack_running; then
        step "Готовность (база, реплики, Redis)"
        dc exec -T api-1 python - << 'PY' || warn "api-1 не ответил"
import json, urllib.error, urllib.request
token = open("/run/secrets/metrics_token").read().strip()
request = urllib.request.Request(
    "http://127.0.0.1:8000/health/ready", headers={"Authorization": "Bearer " + token}
)
try:
    body = urllib.request.urlopen(request, timeout=5).read()
except urllib.error.HTTPError as error:
    body = error.read()
print(json.dumps(json.loads(body), indent=2, ensure_ascii=False))
PY
    fi
    step "Бэкапы"
    if [ -s "$STATE/last_backup" ]; then
        ok "последний бэкап: $(ago "$(cat "$STATE/last_backup")")"
    else
        warn "бэкапов ещё не было: ./server.sh backup"
    fi
    if [ -s "$STATE/last_restore_check" ]; then
        ok "последняя проверка восстановления: $(ago "$(cat "$STATE/last_restore_check")")"
    else
        warn "восстановление ещё не проверялось: ./server.sh restore-check"
    fi
    if [ -n "$(env_get BACKUP_S3_URI)" ]; then
        ok "копии уходят в $(env_get BACKUP_S3_URI)"
    else
        warn "BACKUP_S3_URI не задан: копии только на этом диске"
    fi
    if command -v systemctl > /dev/null 2>&1 && ! systemctl is-enabled slot-booking-nightly.timer > /dev/null 2>&1; then
        warn "ночной таймер не включён: ./server.sh install-timers"
    fi
    step "Диск"
    df -h "$DIR" | awk 'NR == 2 {printf "  занято %s из %s (%s), свободно %s\n", $3, $2, $5, $4}'
    if monitoring_on && stack_running; then
        step "Алерты (Prometheus)"
        dc exec -T api-1 python - << 'PY' || warn "Prometheus не ответил"
import json, urllib.request
data = json.load(urllib.request.urlopen("http://prometheus:9090/api/v1/alerts", timeout=5))
alerts = data["data"]["alerts"]
if not alerts:
    print("  нет")
for a in alerts:
    labels = a["labels"]
    where = labels.get("instance", "")
    print(f"  {a['state']:8} {labels['alertname']} {where}  docs/RUNBOOK.md#{labels['alertname'].lower()}")
PY
    fi
}

# Follows the log in a terminal; piped (| grep ...) it prints and exits.
cmd_logs() {
    need_init
    local follow=""
    [ -t 1 ] && follow=-f
    if [ $# -gt 0 ]; then
        dc logs $follow --tail "${TAIL:-200}" "$@"
    else
        dc logs $follow --tail "${TAIL:-50}"
    fi
}

# psql as the owner role (local socket in the container); default database: slots.
cmd_psql() {
    need_docker
    need_init
    ensure_db
    dc exec db psql -U slots_owner -d "${1:-slots}"
}

cmd_admin() {
    need_init
    local email secret uri
    email="$(env_get FIRST_ADMIN_EMAIL)"
    secret="$(secret_get app first_admin_totp_secret)"
    uri="otpauth://totp/Slot%20Booking:$email?secret=$secret&issuer=Slot%20Booking"
    cat << EOF
  Админка:   $(site_url)/admin
  E-mail:    $email
  Пароль:    $(secret_get app first_admin_password)
  2FA:       добавьте секрет $secret в приложение-аутентификатор
             (Google Authenticator, Aegis, 1Password: «ввести ключ вручную», TOTP)
             или откройте ссылку на телефоне: $uri
EOF
    if command -v qrencode > /dev/null 2>&1; then
        qrencode -t ANSIUTF8 "$uri"
    fi
    if stack_running; then
        echo "  Код сейчас: $(dc exec -T api-1 python -m app.cli totp-now --secret "$secret")"
    fi
    echo
    echo "  Сменить пароль: ./server.sh secret rotate first_admin_password (или secret set)"
}

cmd_totp() {
    need_init
    stack_running || die "стек не запущен: ./server.sh up"
    dc exec -T api-1 python -m app.cli totp-now --secret "$(secret_get app first_admin_totp_secret)"
}

cmd_monitoring() {
    need_init
    monitoring_on || die "мониторинг выключен: COMPOSE_PROFILES=monitoring в deploy/server/.env, затем ./server.sh up"
    local g p a
    g="$(setting GRAFANA_PORT 3000)" p="$(setting PROMETHEUS_PORT 9090)" a="$(setting ALERTMANAGER_PORT 9093)"
    cat << EOF
  Мониторинг слушает только 127.0.0.1 сервера. С вашего компьютера:

      ssh -N -L $g:127.0.0.1:$g -L $p:127.0.0.1:$p -L $a:127.0.0.1:$a <пользователь>@<сервер>

  и откройте (пока ssh работает; на репетиции - сразу, без ssh):
      Grafana       http://localhost:$g   admin / $(secret_get monitoring grafana_admin_password)
                    дашборд: Dashboards -> Slot Booking -> Slot Booking API
      Prometheus    http://localhost:$p/alerts
      Alertmanager  http://localhost:$a
EOF
}

cmd_smoke() {
    need_docker
    need_init
    stack_running || die "стек не запущен: ./server.sh up"
    step "Смоук-тесты через HTTPS ($DOMAIN)"
    run_smoke "" || die "смоук-тесты не прошли - вывод выше"
    ok "смоук-тесты прошли"
}

cmd_restart() {
    need_docker
    need_init
    local svc="${1:-api}"
    step "Перезапуск: $svc"
    if [ "$svc" = api ]; then
        roll_api || die "API не поднялся - ./server.sh logs api-1"
    else
        dc restart "$svc"
    fi
    ok "готово"
}

# --- commands: releases -------------------------------------------------------

cmd_update() {
    local pull=0 backup=1 smoke=1
    while [ $# -gt 0 ]; do
        case "$1" in
            --pull) pull=1 ;;
            --no-backup) backup=0 ;;
            --no-smoke) smoke=0 ;;
            *) die "неизвестный параметр: $1 (./server.sh help)" ;;
        esac
        shift
    done
    need_docker
    need_init
    stack_running || die "стек не запущен - для первого запуска ./server.sh up"
    if [ "$pull" = 1 ]; then
        step "Код: git pull"
        [ -d "$ROOT/.git" ] || die "это не git-клон: обновите файлы вручную и запустите ./server.sh update"
        git -C "$ROOT" pull --ff-only || die "git pull не прошёл (локальные правки?)"
    fi

    step "1/5 Сборка образа"
    local tag before name=""
    tag="$(build_image)" || die "сборка не удалась - вывод выше; работающая версия не тронута"
    before="$(image_version current)"
    ok "новая версия $tag (работает $before)"

    if [ "$backup" = 1 ]; then
        step "2/5 Бэкап перед обновлением"
        name="$(run_backup)" || die "бэкап не удался - обновление остановлено, работающая версия не тронута"
        ok "$name"
    fi

    step "3/5 Миграции базы"
    promote "$tag"
    if ! dc run --rm --no-deps -T migrate; then
        docker tag "$IMAGE:previous" "$IMAGE:current"
        log_release "update $tag failed-migration"
        die "миграция не прошла (изменения базы отменены транзакцией); работает прежняя версия $before"
    fi
    dc run --rm --no-deps -T grants > /dev/null || die "не удалось выдать права роли API - ./server.sh logs grants"

    step "4/5 Перезапуск API по одному контейнеру"
    if ! roll_api; then
        update_failed "$tag" "$before" "$name" "новый контейнер не стал healthy"
    fi

    step "5/5 Проверка"
    if ! check_site; then
        update_failed "$tag" "$before" "$name" "сайт не отвечает"
    fi
    if [ "$smoke" = 1 ] && ! run_smoke "$tag"; then
        update_failed "$tag" "$before" "$name" "смоук-тесты не прошли"
    fi
    log_release "update $tag ok (was $before)"
    prune_images
    step "Обновлено: $tag"
    info "откат, если что-то не так: ./server.sh rollback"
}

update_failed() {
    local tag="$1" before="$2" backup="$3" reason="$4"
    warn "$reason - возвращаю прежнюю версию $before"
    docker tag "$IMAGE:previous" "$IMAGE:current"
    roll_api || warn "прежняя версия тоже не поднялась - ./server.sh logs api-1"
    log_release "update $tag rolled-back: $reason"
    warn "миграции новой версии остались в базе. Обычно это безопасно (они только добавляют);"
    warn "если прежняя версия работает с ошибками - восстановите бэкап${backup:+ $backup}: ./server.sh restore ${backup:-latest}"
    die "обновление отменено: $reason"
}

cmd_rollback() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) YES=1 ;;
            *) die "неизвестный параметр: $1" ;;
        esac
        shift
    done
    need_docker
    need_init
    docker image inspect "$IMAGE:previous" > /dev/null 2>&1 || die "предыдущей версии нет"
    local current previous
    current="$(image_version current)"
    previous="$(image_version previous)"
    [ "$current" != "$previous" ] || die "предыдущая версия совпадает с текущей ($current)"
    step "Откат: $current -> $previous"
    info "Схема базы не откатывается: миграции только добавляют, прежний код с ней работает."
    confirm "Переключить API на $previous?"
    docker tag "$IMAGE:current" "$IMAGE:rollback-swap"
    docker tag "$IMAGE:previous" "$IMAGE:current"
    docker tag "$IMAGE:rollback-swap" "$IMAGE:previous"
    docker rmi "$IMAGE:rollback-swap" > /dev/null
    roll_api || die "API не поднялся - ./server.sh logs api-1"
    check_site || true
    log_release "rollback to $previous (was $current)"
    ok "работает $previous; вернуть $current: ./server.sh rollback"
}

# --- commands: backups --------------------------------------------------------

# Prints the backup name on stdout; progress goes to stderr.
run_backup() {
    ensure_db >&2
    ensure_backup_image >&2
    local out name
    out="$(tools run --rm --no-deps -T backup backup)" || return 1
    name="$(printf '%s\n' "$out" | tail -n 1)"
    [ -n "$name" ] || return 1
    mark_done backup
    write_metrics
    printf '%s' "$name"
}

cmd_backup() {
    need_docker
    need_init
    step "Бэкап базы"
    local name
    name="$(run_backup)" || die "бэкап не удался - вывод выше"
    ok "$name -> deploy/server/backups/"
    [ -n "$(env_get BACKUP_S3_URI)" ] && ok "копия в $(env_get BACKUP_S3_URI)"
    return 0
}

cmd_backups() {
    need_docker
    need_init
    ensure_backup_image
    tools run --rm --no-deps -T backup list "$@"
}

psql_admin() {
    dc exec -T -e PGOPTIONS="-c client_min_messages=warning" db \
        psql -X -q -v ON_ERROR_STOP=1 -U postgres -d postgres "$@"
}

recreate_db() {
    psql_admin -c "DROP DATABASE IF EXISTS $1" \
        -c "CREATE DATABASE $1 OWNER slots_owner" \
        -c "REVOKE ALL ON DATABASE $1 FROM PUBLIC" \
        -c "GRANT CONNECT, TEMPORARY ON DATABASE $1 TO slots_owner, slots_app"
}

# Restores a backup into database $2, migrates it to this code's schema and checks it.
restore_into() {
    local name="$1" db="$2" source="$3" owner
    recreate_db "$db" || return 1
    tools run --rm --no-deps -T backup restore "$name" "$db" ${source:+"$source"} || return 1
    owner="$(secret_get app migrations_database_url)"
    dc run --rm --no-deps -T -e "MIGRATIONS_DATABASE_URL=${owner%/*}/$db" migrate > /dev/null || return 1
    tools run --rm --no-deps -T verify "$db"
}

cmd_restore_check() {
    local name=latest source=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --from-s3) source=--from-s3 ;;
            -*) die "неизвестный параметр: $1" ;;
            *) name="$1" ;;
        esac
        shift
    done
    need_docker
    need_init
    ensure_db
    ensure_backup_image
    step "Проверка восстановления: $name -> отдельная база slots_restore_check"
    info "рабочая база не затрагивается"
    if restore_into "$name" slots_restore_check "$source"; then
        psql_admin -c "DROP DATABASE slots_restore_check"
        mark_done restore_check
        write_metrics
        ok "бэкап восстанавливается и проходит проверки"
    else
        psql_admin -c "DROP DATABASE IF EXISTS slots_restore_check" || true
        die "проверка восстановления не прошла - вывод выше"
    fi
}

cmd_restore() {
    local name="" source="" safety=1
    while [ $# -gt 0 ]; do
        case "$1" in
            --from-s3) source=--from-s3 ;;
            --yes) YES=1 ;;
            --no-safety-backup) safety=0 ;;
            -*) die "неизвестный параметр: $1" ;;
            *) name="$1" ;;
        esac
        shift
    done
    [ -n "$name" ] || die "укажите бэкап: ./server.sh restore latest или имя из ./server.sh backups"
    need_docker
    need_init
    ensure_db
    ensure_backup_image
    step "Восстановление базы из бэкапа: $name"
    cat << EOF
  1. страховочный бэкап текущей базы
  2. бэкап -> отдельная база slots_restore, миграции, проверки
  3. остановка API (сайт недоступен 1-2 минуты), замена базы
     (текущая сохраняется как slots_before_restore_<время>)
  4. права, очистка кеша, запуск API, проверка сайта
  Данные, записанные после момента бэкапа, в восстановленной базе не будет.
EOF
    confirm "Восстановить?"
    if [ "$safety" = 1 ]; then
        step "1/4 Страховочный бэкап текущей базы"
        local safe
        safe="$(run_backup)" || die "страховочный бэкап не удался. Если база повреждена - повторите с --no-safety-backup"
        ok "$safe"
    fi
    step "2/4 Восстановление в slots_restore и проверка"
    restore_into "$name" slots_restore "$source" || {
        psql_admin -c "DROP DATABASE IF EXISTS slots_restore" || true
        die "бэкап не восстановился или не прошёл проверки - рабочая база не тронута"
    }
    step "3/4 Замена базы"
    local old
    old="slots_before_restore_$(date -u +%Y%m%d%H%M%S)"
    dc stop api-1 api-2 > /dev/null 2>&1 || true
    psql_admin -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'slots' AND pid <> pg_backend_pid()" > /dev/null
    psql_admin -c "ALTER DATABASE slots RENAME TO $old" -c "ALTER DATABASE slots_restore RENAME TO slots" \
        || { dc up -d --no-deps api-1 api-2 > /dev/null 2>&1 || true; die "не удалось заменить базу; API запущен на прежней"; }
    ok "прежняя база сохранена как $old"
    step "4/4 Запуск"
    dc run --rm --no-deps -T grants > /dev/null || die "не удалось выдать права роли API"
    # shellcheck disable=SC2016  # expanded inside the container
    dc exec -T redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_password)" redis-cli FLUSHALL' > /dev/null \
        || warn "кеш Redis не очищен - устаревшие данные пропадут сами за 30 секунд"
    dc up -d --no-deps --wait --wait-timeout 180 api-1 api-2 > /dev/null || die "API не поднялся - ./server.sh logs api-1"
    check_site || true
    log_release "restore $name (old database kept as $old)"
    step "База восстановлена из $name"
    info "Когда убедитесь, что всё в порядке, удалите прежнюю базу:"
    info "    ./server.sh drop-database $old"
}

cmd_drop_database() {
    local db="${1:-}"
    need_docker
    need_init
    case "$db" in
        slots_before_restore_*) ;;
        "")
            step "Сохранённые прежние базы"
            psql_admin -At -c "SELECT datname FROM pg_database WHERE datname LIKE 'slots_before_restore_%' ORDER BY 1"
            return 0
            ;;
        *) die "удалять можно только базы slots_before_restore_*" ;;
    esac
    confirm "Удалить базу $db навсегда?"
    psql_admin -c "DROP DATABASE $db"
    ok "удалена $db"
}

cmd_purge_audit() {
    need_docker
    need_init
    ensure_db
    local days out
    days="$(env_get AUDIT_RETENTION_DAYS)"
    days="${days:-180}"
    step "Удаление записей аудита старше $days дней"
    while :; do
        out="$(dc exec -T db psql -X -v ON_ERROR_STOP=1 -U slots_owner -d slots \
            -v retention_days="$days" < "$ROOT/deploy/sql/purge_audit_log.sql")" || die "очистка не удалась"
        out="$(printf '%s\n' "$out" | sed -n 's/^DELETE //p' | tail -n 1)"
        info "удалено: ${out:-0}"
        [ "${out:-0}" -gt 0 ] || break
    done
    mark_done purge_audit
}

# Daily, from the systemd timer (./server.sh install-timers).
cmd_nightly() {
    need_docker
    need_init
    local failed=0 last now
    now="$(date -u +%s)"
    # Subshells: a failed step (die -> exit) must not skip the others.
    (cmd_backup) || failed=1
    (tools run --rm --no-deps -T backup prune) || failed=1
    last="$(cat "$STATE/last_restore_check" 2> /dev/null || echo 0)"
    if [ $((now - last)) -gt $((6 * 86400)) ]; then
        (cmd_restore_check latest) || failed=1
    fi
    last="$(cat "$STATE/last_purge_audit" 2> /dev/null || echo 0)"
    if [ $((now - last)) -gt $((28 * 86400)) ]; then
        (cmd_purge_audit) || failed=1
    fi
    docker image prune -f > /dev/null 2>&1 || true
    write_metrics
    [ "$failed" = 0 ] || die "ночные задачи завершились с ошибкой - вывод выше"
    ok "ночные задачи выполнены"
}

cmd_install_timers() {
    command -v systemctl > /dev/null 2>&1 \
        || die "нет systemd (macOS?). На репетиции запускайте ./server.sh nightly вручную"
    local user sudo=""
    user="$(id -un)"
    [ "$(id -u)" = 0 ] || sudo=sudo
    $sudo tee /etc/systemd/system/slot-booking-nightly.service > /dev/null << EOF
[Unit]
Description=Slot Booking: backup, weekly restore check, monthly audit log purge
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
User=$user
WorkingDirectory=$ROOT
ExecStart=$ROOT/server.sh nightly
TimeoutStartSec=2h
EOF
    $sudo tee /etc/systemd/system/slot-booking-nightly.timer > /dev/null << 'EOF'
[Unit]
Description=Slot Booking nightly tasks

[Timer]
OnCalendar=*-*-* 03:17:00
RandomizedDelaySec=20m
Persistent=true

[Install]
WantedBy=timers.target
EOF
    $sudo systemctl daemon-reload
    $sudo systemctl enable --now slot-booking-nightly.timer
    ok "таймер включён: каждую ночь около 03:17 (время сервера)"
    info "проверить: systemctl list-timers slot-booking-nightly.timer"
    info "журнал:    journalctl -u slot-booking-nightly --since today"
    info "запустить сейчас: sudo systemctl start slot-booking-nightly"
}

# --- commands: secrets --------------------------------------------------------

# name -> groups it is stored in
secret_groups() {
    case "$1" in
        smtp_password) echo "app monitoring" ;;
        sentry_dsn | first_admin_password | jwt_signing_key | session_secret | metrics_token) echo app ;;
        telegram_bot_token) echo monitoring ;;
        aws_access_key_id | aws_secret_access_key) echo backup ;;
        *) return 1 ;;
    esac
}

cmd_secret() {
    local action="${1:-}" name="${2:-}"
    need_init
    case "$action" in
        list)
            step "Секреты (значения не показываются)"
            local f
            for f in "$SECRETS"/*/*; do
                [ -f "$f" ] && info "${f#"$SECRETS"/}"
            done
            ;;
        set)
            local groups value group
            groups="$(secret_groups "$name")" \
                || die "set умеет: smtp_password sentry_dsn telegram_bot_token aws_access_key_id aws_secret_access_key first_admin_password jwt_signing_key session_secret metrics_token"
            if [ -t 0 ]; then
                printf '  Значение %s (не отображается): ' "$name"
                read -rs value
                echo
            else
                value="$(cat)"
            fi
            [ -n "$value" ] || die "пустое значение"
            if [ "$name" = first_admin_password ] && [ "${#value}" -lt 14 ]; then
                die "пароль администратора - не короче 14 символов"
            fi
            for group in $groups; do secret_put "$group" "$name" "$value"; done
            ok "$name сохранён"
            apply_hint "$name"
            ;;
        rotate) rotate_secret "$name" ;;
        *) die "./server.sh secret list | set <имя> | rotate <имя>" ;;
    esac
}

apply_hint() {
    case "$1" in
        smtp_password) info "применить: ./server.sh restart api && ./server.sh up (алерты по почте)" ;;
        telegram_bot_token) info "применить: ./server.sh up" ;;
        aws_*) info "применится при следующем бэкапе" ;;
        *) info "применить: ./server.sh restart api" ;;
    esac
}

rotate_secret() {
    local name="$1" pw
    need_docker
    case "$name" in
        jwt_signing_key | session_secret | metrics_token)
            secret_put app "$name" "$(rand 48)"
            ;;
        first_admin_password)
            pw="$(rand 24)"
            secret_put app first_admin_password "$pw"
            ;;
        first_admin_totp_secret)
            secret_put app first_admin_totp_secret "$(rand_base32)"
            ;;
        redis_password)
            secret_put app redis_password "$(rand 48)"
            dc up -d --no-deps --force-recreate --wait redis > /dev/null
            ;;
        db_passwords)
            stack_running || die "стек не запущен"
            local app owner admin
            app="$(rand 40)" owner="$(rand 40)" admin="$(rand 40)"
            psql_admin -c "ALTER ROLE slots_app PASSWORD '$app'" \
                -c "ALTER ROLE slots_owner PASSWORD '$owner'" \
                -c "ALTER ROLE postgres PASSWORD '$admin'" > /dev/null || die "не удалось сменить пароли"
            secret_put db app_password "$app"
            secret_put db owner_password "$owner"
            secret_put db postgres_password "$admin"
            secret_put app database_url "postgresql://slots_app:$app@db:5432/slots"
            secret_put app migrations_database_url "postgresql://slots_owner:$owner@db:5432/slots"
            ;;
        data_encryption_key)
            stack_running || die "стек не запущен"
            step "Новый ключ шифрования данных"
            secret_put app data_encryption_old_keys "[\"$(secret_get app data_encryption_key)\"]"
            secret_put app data_encryption_key "$(rand 48)"
            roll_api || die "API не поднялся с новым ключом - ./server.sh logs api-1"
            info "перешифровка 2FA-секретов"
            dc exec -T api-1 python -m app.cli reencrypt || die "reencrypt не прошёл; старый ключ оставлен в data_encryption_old_keys"
            rm -f "$(secret_path app data_encryption_old_keys)"
            ;;
        *)
            die "rotate умеет: jwt_signing_key session_secret metrics_token first_admin_password first_admin_totp_secret redis_password db_passwords data_encryption_key"
            ;;
    esac
    if stack_running; then
        roll_api || die "API не поднялся - ./server.sh logs api-1"
    fi
    ok "$name заменён"
    [ "$name" = first_admin_password ] && info "новый пароль администратора: $pw"
    [ "$name" = session_secret ] && info "администраторам нужно заново войти в /admin"
    [ "$name" = first_admin_totp_secret ] && info "новый 2FA-секрет: ./server.sh admin - добавьте его в приложение заново"
    return 0
}

cmd_export_secrets() {
    need_init
    local out
    out="$ROOT/slot-booking-secrets-$(date -u +%Y%m%d).tar.age"
    step "Зашифрованная копия .env и secrets/"
    info "Придумайте пароль и сохраните его в менеджере паролей - без него архив не открыть."
    if command -v age > /dev/null 2>&1; then
        tar -C "$DIR" -cf - .env secrets | age -p -o "$out"
    else
        need_docker
        ensure_backup_image
        docker run --rm -it -v "$DIR:/src:ro" -v "$ROOT:/out" --entrypoint sh "$BACKUP_IMAGE" \
            -c "tar -C /src -cf - .env secrets | age -p -o '/out/$(basename "$out")'"
    fi
    chmod 600 "$out" 2> /dev/null || true
    ok "$out"
    info "скачайте к себе и удалите с сервера:"
    info "    scp <сервер>:$out . && ssh <сервер> rm '$out'"
}

cmd_import_secrets() {
    local file="${1:-}"
    [ -f "$file" ] || die "укажите архив: ./server.sh import-secrets slot-booking-secrets-....tar.age"
    if [ -f "$ENV_FILE" ] || [ -d "$SECRETS/app" ]; then
        die "здесь уже есть .env или secrets/ - уберите их, если хотите заменить"
    fi
    file="$(cd "$(dirname "$file")" && pwd)/$(basename "$file")"
    mkdir -p "$DIR"
    if command -v age > /dev/null 2>&1; then
        age -d "$file" | tar -C "$DIR" -xf -
    else
        need_docker
        ensure_backup_image
        docker run --rm -it -v "$file:/in.age:ro" -v "$DIR:/dst" --entrypoint sh "$BACKUP_IMAGE" \
            -c "age -d /in.age | tar -C /dst -xf - && chown -R $(id -u):$(id -g) /dst/.env /dst/secrets"
    fi
    ok "секреты восстановлены в deploy/server/"
    info "дальше: ./server.sh up, затем ./server.sh restore latest --from-s3"
}

# --- commands: maintenance ----------------------------------------------------

# python -m app.cli in the running API: unlock --email E, reencrypt, ...
cmd_cli() {
    need_docker
    need_init
    stack_running || die "стек не запущен: ./server.sh up"
    dc exec -T api-1 python -m app.cli "$@"
}

# Security updates of PostgreSQL, Redis, Caddy and the monitoring images (minor
# versions only: the tags in compose.yml stay). The API image gets its base image
# fresh on every ./server.sh update.
cmd_pull() {
    need_docker
    need_init
    local services="db grants redis caddy"
    monitoring_on && services="$services prometheus alertmanager node-exporter grafana"
    step "Свежие образы: $services"
    # shellcheck disable=SC2086  # a list of service names
    dc pull $services
    tools pull smoke > /dev/null 2>&1 || true
    tools build --pull backup > /dev/null 2>&1 || warn "образ для бэкапов не пересобрался"
    step "Перезапуск изменившихся контейнеров (база и Caddy - на несколько секунд)"
    dc up -d --wait --wait-timeout 300 || die "стек не поднялся - ./server.sh status"
    check_site || true
    docker image prune -f > /dev/null 2>&1 || true
    ok "готово"
}

# --- commands: stop -----------------------------------------------------------

cmd_stop() {
    need_init
    step "Остановка (данные остаются)"
    dc stop
    ok "остановлено; запустить: ./server.sh up"
}

cmd_destroy() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) YES=1 ;;
            *) die "неизвестный параметр: $1" ;;
        esac
        shift
    done
    need_docker
    need_init
    step "Удаление стека ВМЕСТЕ С БАЗОЙ"
    info "Удаляются контейнеры и тома: база, сертификаты, история мониторинга."
    info "Остаются: deploy/server/.env, secrets/, backups/."
    confirm "Удалить всё?"
    dc --profile tools --profile monitoring down -v --remove-orphans
    rm -f "$STATE"/last_* "$STATE/metrics/slot_booking.prom"
    ok "удалено"
}

cmd_help() {
    cat << EOF
${BOLD}./server.sh${RESET} - сервер в продакшене (подробно: docs/SERVER.md)

${BOLD}Первый запуск${RESET}
  init [--domain D --email E]  настройки (.env) и секреты; повторный запуск ничего не ломает
  doctor                       проверка сервера: Docker, память, диск, DNS, порты, таймер
  up [--yes]                   запуск; после правки .env - применить изменения;
                               занятые порты заменит на свободные (спросит)
  admin                        вход в админку: e-mail, пароль, 2FA
  install-timers               ночной бэкап, еженедельная проверка восстановления (systemd)
  export-secrets               зашифрованная копия секретов - скачать и хранить у себя

${BOLD}Каждый день${RESET}
  status                       контейнеры, версия и тот ли код работает, сайт, база, бэкапы, диск, алерты
  logs [сервис]                логи (api-1, api-2, caddy, db, redis, ...); TAIL=500 - больше строк
  psql [база]                  консоль базы от роли-владельца
  monitoring                   как открыть Grafana, Prometheus, Alertmanager
  totp                         текущий 2FA-код администратора
  smoke                        смоук-тесты через HTTPS (создают и удаляют тестовые данные)

${BOLD}Обновление${RESET}
  update [--pull]              сборка, бэкап, миграции, перезапуск по одному, проверка;
                               при ошибке сам возвращает прежнюю версию
  rollback                     вернуть предыдущую версию (повторный rollback - обратно)
  restart [api|сервис]         перезапуск (api - по одному, без простоя)
  pull                         обновления безопасности PostgreSQL, Redis, Caddy, мониторинга

${BOLD}Бэкапы${RESET}
  backup                       зашифрованный бэкап сейчас
  backups [--from-s3]          список бэкапов
  restore-check [имя]          восстановить в отдельную базу и проверить (рабочую не трогает)
  restore <имя|latest> [--from-s3]   заменить рабочую базу бэкапом (с подтверждением)
  drop-database [имя]          список / удаление прежних баз после restore
  nightly                      то, что делает ночной таймер
  purge-audit                  удалить записи аудита старше AUDIT_RETENTION_DAYS (таймер - раз в месяц)

${BOLD}Секреты${RESET}
  secret list                  какие секреты есть
  secret set <имя>             задать: smtp_password, sentry_dsn, telegram_bot_token, aws_...
  secret rotate <имя>          заменить на новый случайный и применить
  import-secrets <архив>       на новом сервере: вернуть .env и секреты из export-secrets
  cli <команда>                python -m app.cli в API: unlock --email E, reencrypt, ...

${BOLD}Остановка${RESET}
  stop                         остановить, данные остаются
  destroy                      удалить контейнеры И БАЗУ (бэкапы и секреты остаются)
EOF
}

main() {
    local command="${1:-help}"
    [ $# -gt 0 ] && shift
    case "$command" in
        -h | --help | help) cmd_help ;;
        init | doctor | up | status | logs | psql | admin | totp | monitoring | smoke | restart | update | \
            rollback | backup | backups | restore | restore-check | drop-database | purge-audit | \
            nightly | install-timers | secret | export-secrets | import-secrets | cli | pull | \
            stop | destroy)
            "cmd_$(printf '%s' "$command" | tr - _)" "$@"
            ;;
        *) die "неизвестная команда: $command (./server.sh help)" ;;
    esac
}

# Sourcing the file (tests) defines the functions without running a command.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
