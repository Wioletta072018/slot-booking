#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PORT="${API_PORT:-8000}"
export API_PORT="$PORT"
URL="http://localhost:$PORT"
ADMIN_EMAIL=admin@example.com
ADMIN_PASSWORD=admin-password-123
ADMIN_TOTP=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP
HA_METRICS_TOKEN=ha-stand-metrics-token-ha-stand-metrics-0123  # gitleaks:allow
PROMETHEUS=http://localhost:9090

LOCAL_SCENARIOS="up seed tour status version smoke smoke-full mail race load backup totp logs unseed down"
HA_SCENARIOS="ha-up ha-smoke chaos alerts ha-down"

if [ -t 1 ]; then
    B=$(printf '\033[1m'); D=$(printf '\033[2m'); G=$(printf '\033[32m')
    R=$(printf '\033[31m'); N=$(printf '\033[0m')
else
    B=""; D=""; G=""; R=""; N=""
fi

local_dc() { docker compose "$@"; }
ha_dc() { docker compose -f deploy/ha/compose.yml --profile monitoring "$@"; }

title() {
    case "$1" in
        up) echo "Запустить локальный стенд" ;;
        seed) echo "Загрузить реалистичные данные" ;;
        tour) echo "Ручной обход: что открыть и что нажать" ;;
        status) echo "Состояние стенда: контейнеры, готовность, метрики" ;;
        version) echo "Работает ли стенд на коде из этой папки" ;;
        smoke) echo "Smoke: 14 быстрых проверок живого стенда" ;;
        smoke-full) echo "Smoke вместе с проверками, меняющими состояние" ;;
        mail) echo "Почта: подтверждение e-mail и сброс пароля от начала до конца" ;;
        race) echo "Гонка: 50 человек бронируют последнее место одновременно" ;;
        load) echo "Нагрузочный тест на 60 секунд" ;;
        backup) echo "Бэкап, восстановление в отдельную базу и проверка" ;;
        totp) echo "Текущий код 2FA админа" ;;
        logs) echo "Лог API в реальном времени" ;;
        unseed) echo "Удалить демо-данные" ;;
        down) echo "Остановить локальный стенд и удалить его данные" ;;
        ha-up) echo "Запустить стенд отказоустойчивости с мониторингом" ;;
        ha-smoke) echo "Smoke через балансировщик стенда отказоустойчивости" ;;
        chaos) echo "Учения: отказы API, Redis, реплики и primary" ;;
        alerts) echo "Какие алерты сейчас горят" ;;
        ha-down) echo "Остановить стенд отказоустойчивости" ;;
        *) return 1 ;;
    esac
}

describe() {
    case "$1" in
        up) cat <<EOF
ЗАЧЕМ     Поднять сервис на своей машине из того же образа, что уходит в прод.
ЧТО       PostgreSQL, Redis и API в Docker. При старте применяются миграции и
          создаётся админ. Режим разработки: письма пишутся в лог, метрики открыты.
ИТОГ      Три контейнера Healthy и адреса ниже.
СМОТРЕТЬ  Сайт $URL/, админка $URL/admin, Swagger $URL/docs.
          Порт занят — API_PORT=9000 ./stand.sh up (и тот же API_PORT для остальных).
ДАЛЬШЕ    ./stand.sh seed — данные, ./stand.sh tour — что нажимать.
EOF
        ;;
        seed) cat <<EOF
ЗАЧЕМ     На пустом сервисе не видно, как он выглядит в работе: длинные списки,
          заполненные и пустые слоты, отмены, сводка в админке. Нагрузочному тесту
          тоже нужны ресурсы и слоты.
ЧТО       17 ресурсов: переговорные и телефонные будки коворкинга, приём четырёх
          врачей, корты, групповые занятия, мастер-класс по субботам. У каждого свои
          часы работы, длина слота и вместимость. Слоты на неделю назад и 14 дней
          вперёд; 150 человек (10% не подтвердили e-mail, пара заблокирована);
          около 2800 броней, из них ~11% отменены; популярные часы заполнены
          полностью, дальние даты заполнены меньше.
          Все демо-люди — на @demo.example.com, пароль demo-password-2026.
ИТОГ      Строка со счётчиками. Повторно не загружается: сначала ./stand.sh unseed.
          Размер: DEMO_USERS=500 DEMO_DAYS=30 ./stand.sh seed.
СМОТРЕТЬ  Админка: Resources, Slots, Bookings, Users, Dashboard.
          Сайт: вход под любым демо-пользователем (адрес покажет tour).
EOF
        ;;
        tour) cat <<EOF
ЗАЧЕМ     Пройти сервис руками, как пользователь и как администратор.
ЧТО       Печатает пошаговый маршрут с текущим кодом 2FA и логином демо-пользователя.
ИТОГ      Список шагов; ничего не меняет.
EOF
        ;;
        status) cat <<EOF
ЗАЧЕМ     За секунду понять, жив ли стенд и все ли зависимости на месте.
ЧТО       Состояние контейнеров, /health/ready с деталями (база, реплики, Redis)
          и ключевые метрики: брони, пул соединений, очередь писем, Redis.
ИТОГ      "status": "ok". "degraded" — сервис работает, но что-то из зависимостей
          недоступно (например, Redis): видно в деталях.
EOF
        ;;
        version) cat <<EOF
ЗАЧЕМ     После патча, git pull или распаковки архива понять, работает ли уже новый
          код. Стенд работает на собранном образе: пока нет make up, он старый.
ЧТО       Считает отпечаток кода (имена и содержимое app/ и alembic/) в этой папке
          и в запущенном контейнере API и сравнивает. Ничего не меняет.
ИТОГ      «✔ стенд работает на коде из этой папки». «✖ … другой код» — make up.
EOF
        ;;
        smoke) cat <<EOF
ЗАЧЕМ     Убедиться за пару секунд, что основные пути работают — после запуска,
          изменения кода или деплоя. Те же проверки CI гоняет после каждого деплоя.
ЧТО       В контейнере с Python: живость и версия, готовность базы, публикация только
          открытых ключей (JWKS), заголовки безопасности, закрытые методы без входа,
          админка за логином, каталог, OpenAPI, страницы сайта, полный цикл брони,
          сводка админа с 2FA, профиль, обновление токенов и поимка повторного
          refresh, выход везде.
ИТОГ      14 passed, 2 skipped (пропущенные — в smoke-full). Проверки дольше
          секунды перечислены в конце: по ним видно, что тормозит.
          Код 2FA одноразовый: если его только что использовал другой запуск
          (smoke, race, вход в админку), проверка ждёт следующий — до 30 с.
EOF
        ;;
        smoke-full) cat <<EOF
ЗАЧЕМ     Проверить защиту от злоупотреблений, а не только основные пути.
ЧТО       Smoke плюс две проверки: подбор пароля упирается в лимит (429) и слишком
          большой запрос отклоняется (413).
ИТОГ      16 passed. После этого вход с вашего адреса минуту отвечает 429 — это
          сработавший лимит, а не поломка.
EOF
        ;;
        mail) cat <<EOF
ЗАЧЕМ     Письма — единственный способ вернуть доступ к аккаунту. Проверяем, что
          ссылки приходят, работают один раз и делают ровно то, что обещают.
ЧТО       Регистрирует нового человека → достаёт ссылку из письма (локально письма
          пишутся в лог API) → страница подтверждения открывается → подтверждение →
          в профиле email_verified=true → та же ссылка второй раз не работает.
          Затем «забыли пароль» → ссылка → новый пароль → старый пароль не подходит,
          новый подходит → ссылка сброса второй раз не работает.
ИТОГ      Все шаги с галочкой.
СМОТРЕТЬ  ./stand.sh logs — сами письма; админка → Audit log — события.
EOF
        ;;
        race) cat <<EOF
ЗАЧЕМ     Главное обещание сервиса: одно место не продаётся дважды, даже если
          много людей нажали «забронировать» в одну и ту же миллисекунду.
ЧТО       Админ создаёт ресурс со слотом на одно место; 50 новых пользователей
          одновременно отправляют бронь (через два процесса API).
          Регистрация 50 человек идёт заранее и не спеша (это не часть гонки);
          если код 2FA админа только что использован, ждёт следующий — до 30 с.
ИТОГ      Ровно один ответ 201, остальные 409 slot_full; в базе одна бронь.
          Другие значения: RACE_REQUESTS=100 RACE_CAPACITY=3 ./stand.sh race.
EOF
        ;;
        load) cat <<EOF
ЗАЧЕМ     Увидеть, сколько выдерживает стенд на вашей машине и что происходит
          с задержками под нагрузкой.
ЧТО       Locust: 50 посетителей регистрируются, смотрят ресурсы и слоты, бронируют,
          отменяют, открывают профиль; 60 секунд. Нужны данные — сначала seed.
ИТОГ      Таблица по запросам: число, ошибки, медиана, p95, p99, запросов в секунду.
          409 (место занято) и 429 (лимит) — правильные ответы, ошибками не считаются.
          Параметры: LOAD_USERS=200 LOAD_TIME=3m ./stand.sh load.
          Цифры с выделенного сервера и выводы — docs/LOAD_TEST.md.
EOF
        ;;
        backup) cat <<EOF
ЗАЧЕМ     Бэкап, из которого ни разу не восстанавливались, не считается бэкапом.
ЧТО       pg_dump базы стенда → восстановление в отдельную базу slots_restore_check →
          проверка восстановленного: версия схемы равна текущей, счётчики мест равны
          активным броням, нет пересекающихся слотов и двойных броней, защита
          журнала аудита на месте, последовательности id не отстают. Затем временная
          база удаляется. Рабочие данные не трогаются.
ИТОГ      Отчёт с "ok": true и числом строк по таблицам.
СМОТРЕТЬ  Шифрование и S3 — scripts/backup.sh; восстановление в проде —
          docs/RUNBOOK.md, раздел «Бэкапы и восстановление».
EOF
        ;;
        totp) cat <<EOF
ЗАЧЕМ     Войти в админку без приложения-аутентификатора.
ЧТО       Печатает текущий 6-значный код (меняется каждые 30 с).
EOF
        ;;
        logs) cat <<EOF
ЗАЧЕМ     Видеть, что делает сервис, пока вы кликаете: запросы, ошибки, письма.
ЧТО       Лог API в JSON; у каждой строки request_id, после входа — user_id.
          Выход — Ctrl+C.
EOF
        ;;
        unseed) cat <<EOF
ЗАЧЕМ     Вернуть стенд к чистому состоянию, не трогая ваши данные.
ЧТО       Удаляет 17 демо-ресурсов (со слотами и бронями) и людей @demo.example.com.
          Админ и всё, что вы создали сами, остаются.
EOF
        ;;
        down) cat <<EOF
ЗАЧЕМ     Освободить память и порты.
ЧТО       Останавливает локальный стенд и удаляет его базу. Остановить без удаления
          данных: docker compose stop.
EOF
        ;;
        ha-up) cat <<EOF
ЗАЧЕМ     Проверить то, чего не видно на одном экземпляре: отказ процесса,
          базы, Redis — и что при этом видят пользователи и мониторинг.
ЧТО       Режим production: 2 API за nginx (http://localhost:8080), PostgreSQL primary
          и потоковая реплика, Redis master + replica + 3 Sentinel, Prometheus
          ($PROMETHEUS) с алертами проекта и Alertmanager (http://localhost:9093).
ИТОГ      Все контейнеры Healthy. Первый запуск дольше: скачиваются образы.
ДАЛЬШЕ    ./stand.sh ha-smoke, затем ./stand.sh chaos.
EOF
        ;;
        ha-smoke) cat <<EOF
ЗАЧЕМ     Убедиться, что через балансировщик всё работает, до того как ломать.
ЧТО       Те же 14 проверок, что smoke, через nginx на два процесса API.
ИТОГ      14 passed, 2 skipped.
EOF
        ;;
        chaos) cat <<EOF
ЗАЧЕМ     Проверить, что отказы переживаются так, как описано в документации.
ЧТО       1. Убит один процесс API — запросы обслуживает второй.
          2. Убит Redis master — сервис работает без кэша, лимиты в памяти процесса;
             Sentinel поднимает реплику.
          3. Убита реплика БД — чтения уходят на primary.
          4. Убит primary — запись сразу получает 503 (не висит); реплика повышается,
             запись снова проходит по тому же адресу.
          5. Стенд возвращается к схеме primary + replica для следующего запуска
             (данные стенда при этом удаляются).
ИТОГ      OK: all drills passed.
СМОТРЕТЬ  Во время учений: ./stand.sh alerts или $PROMETHEUS/alerts.
EOF
        ;;
        alerts) cat <<EOF
ЗАЧЕМ     Убедиться, что мониторинг замечает отказы, и потренироваться реагировать.
ЧТО       Список алертов Prometheus в состоянии pending (условие выполняется, ждём
          срок) и firing (сработал). У каждого есть раздел в docs/RUNBOOK.md.
ИТОГ      В спокойном состоянии список пуст. Учения короткие, а алерту нужно,
          чтобы условие держалось 2–10 минут, поэтому во время chaos они обычно в
          pending: SlotBookingApiDown, SlotBookingRedisDown, SlotBookingReplicaOut.
          Увидеть firing: остановить реплику дольше срока алерта —
            docker compose -f deploy/ha/compose.yml kill pg-replica
          подождать 5–6 минут, ./stand.sh alerts, затем вернуть:
            docker compose -f deploy/ha/compose.yml start pg-replica
СМОТРЕТЬ  $PROMETHEUS/alerts — то же в браузере, с выражениями.
EOF
        ;;
        ha-down) cat <<EOF
ЗАЧЕМ     Освободить память и порты 8080, 9090, 9093.
ЧТО       Останавливает стенд отказоустойчивости и удаляет его данные.
EOF
        ;;
        *) return 1 ;;
    esac
}

need_local() {
    if [ -z "$(local_dc ps --status running -q api 2>/dev/null)" ]; then
        echo "${R}локальный стенд не запущен:${N} ./stand.sh up" >&2
        exit 1
    fi
}

need_ha() {
    if [ -z "$(ha_dc ps --status running -q lb 2>/dev/null)" ]; then
        echo "${R}стенд отказоустойчивости не запущен:${N} ./stand.sh ha-up" >&2
        exit 1
    fi
}

build_with_retry() {  # build_with_retry <local_dc|ha_dc>
    if "$1" build; then
        return 0
    fi
    echo "${R}сборка образа не удалась${N} — у сборщика Docker Desktop это бывает разово; повторяю"
    sleep 3
    "$1" build
}

check() {  # check <описание> <ожидаемо> <получено>
    if [ "$2" = "$3" ]; then
        printf '  %s✔ %-5s%s %s\n' "$G" "$3" "$N" "$1"
    else
        printf '  %s✘ %-5s%s %s (ожидалось %s)\n' "$R" "$3" "$N" "$1" "$2"
        exit 1
    fi
}

run_up() {
    build_with_retry local_dc
    if ! local_dc up -d --wait; then
        echo
        echo "${R}API не прошёл проверку здоровья.${N} Последние проверки (код 0 — успех):"
        docker inspect --format \
            '{{range .State.Health.Log}}{{.End}}  код {{.ExitCode}}  {{.Output}}{{println}}{{end}}' \
            "$(local_dc ps -q api)" 2>/dev/null | grep -v '^$' | tail -n 5
        echo
        echo "${B}лог API${N}"
        local_dc logs --tail 40 api
        echo
        echo "Ответ API с вашей машины: $(curl -s --max-time 3 "$URL/health/live" || echo 'нет ответа')"
        echo "Пересоздать стенд: ./stand.sh down && ./stand.sh up"
        exit 1
    fi
    echo
    echo "Сайт      $URL/"
    echo "Админка   $URL/admin   ($ADMIN_EMAIL / $ADMIN_PASSWORD, код: ./stand.sh totp)"
    echo "Swagger   $URL/docs"
}

run_seed() {
    need_local
    local_dc exec -T api python -m app.cli seed-demo \
        --users "${DEMO_USERS:-150}" --days "${DEMO_DAYS:-14}"
}

run_unseed() {
    need_local
    local_dc exec -T api python -m app.cli seed-demo --remove
}

totp_code() {
    local_dc exec -T api python -m app.cli totp-now --secret "$ADMIN_TOTP"
}

run_totp() {
    need_local
    echo "код: $(totp_code)   (действует до $(( 30 - $(date +%s) % 30 )) с)"
}

run_tour() {
    need_local
    local demo
    demo=$(local_dc exec -T db psql -U postgres slots -Atc \
        "SELECT email FROM users WHERE email LIKE '%@demo.example.com' AND is_active ORDER BY id LIMIT 1")
    cat <<EOF
${B}Как администратор${N}
  1. $URL/admin — $ADMIN_EMAIL / $ADMIN_PASSWORD, код сейчас: $(totp_code)
  2. Dashboard — сводка; Resources — ресурсы; Slots — расписание с заполненностью;
     Bookings — брони и отмены; Users — люди (бан завершает все сессии);
     Audit log — кто, что и когда сделал.
  3. Создайте ресурс и слот к нему: так их потом увидит пользователь.

${B}Как пользователь${N} (сайт $URL/)
EOF
    if [ -n "$demo" ]; then
        echo "  1. $URL/signin — $demo, пароль demo-password-2026"
    else
        echo "  1. $URL/signup — e-mail и пароль от 10 символов без части e-mail."
        echo "     Демо-данных нет: ./stand.sh seed"
    fi
    cat <<EOF
  2. Главная — места и ближайшее свободное время. Откройте любое: дни на две
     недели, у слотов точки — места (зелёные свободны, серые заняты).
  3. Book → бронь в My bookings, её точка в расписании жёлтая. Cancel booking —
     место снова свободно.
  4. Account: смена пароля, Turn on two-factor authentication (QR-код для
     приложения), выгрузка своих данных, Sign out everywhere, Delete my account.

${B}Как разработчик${N} (Swagger $URL/docs)
  GET /api/v1/resources → GET /api/v1/resources/{id}/slots → POST /api/v1/bookings;
  Authorize — e-mail в поле username и пароль. Повтор брони — 409 already_booked.

${B}Почта${N}
  Sign in → Forgot your password?, затем ссылку из лога откройте в браузере:
  docker compose logs api | grep -o '$URL/account/[^ "\\\\]*' | tail -n 3
  Всё это автоматически: ./stand.sh mail
EOF
}

run_status() {
    need_local
    local_dc ps
    echo
    echo "${B}/health/ready${N}"
    curl -s "$URL/health/ready"
    echo
    echo
    echo "${B}метрики${N}"
    curl -s "$URL/metrics" | grep -E \
        '^(bookings_total|db_pool_connections_(in_use|max)|outbox_pending|redis_circuit_open|app_info)' \
        || echo "  метрики недоступны"
}

# Names and contents of app/ and alembic/ under the directory in $0: the same files
# end up in the image (WORKDIR /srv), so equal digests mean the same code.
# shellcheck disable=SC2016  # expanded later by sh -c
CODE_DUMP='cd "$0" && files=$(find app alembic -type f ! -name "*.pyc" ! -name .DS_Store \
    ! -path "*/__pycache__/*" | LC_ALL=C sort) && printf "%s\n" "$files" && printf "%s\n" "$files" | xargs cat'

digest() {  # stdin -> first 12 hex digits of SHA-256
    if command -v sha256sum > /dev/null 2>&1; then sha256sum; else shasum -a 256; fi | cut -c1-12
}

run_version() {
    need_local
    local disk running version live
    version=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -n 1)
    disk=$(sh -c "$CODE_DUMP" "$PWD" | digest)
    if ! running=$(local_dc exec -T api sh -c "$CODE_DUMP" /srv | digest); then
        echo "${R}не удалось прочитать код из контейнера api${N}: ./stand.sh logs" >&2
        exit 1
    fi
    echo "версия в папке      $version"
    live=$(curl -s "$URL/metrics" | sed -n 's/^app_info{.*version="\([^"]*\)".*/\1/p' | head -n 1)
    echo "работает            ${live:-нет ответа от $URL}"
    echo "отпечаток в папке   $disk"
    echo "отпечаток в api     $running"
    echo
    if [ "$disk" = "$running" ]; then
        echo "${G}✔ стенд работает на коде из этой папки${N}"
    else
        echo "${R}✖ в контейнере другой код${N} (патч или git pull без пересборки): make up"
        exit 1
    fi
}

run_smoke() {
    need_local
    local_dc --profile tools run --rm smoke
}

run_smoke_full() {
    need_local
    SMOKE_DESTRUCTIVE=1 local_dc --profile tools run --rm smoke
}

mail_token() {  # mail_token <адрес> <verify-email|reset-password>
    local token=""
    for _ in $(seq 1 30); do
        token=$(local_dc logs --no-log-prefix api 2>/dev/null | grep -F "$1" \
            | grep -o "/account/$2?token=[A-Za-z0-9_-]*" | tail -n 1 | cut -d= -f2)
        [ -n "$token" ] && break
        sleep 0.5
    done
    echo "$token"
}

run_mail() {
    need_local
    local stamp email password new_password ip code token body access
    stamp=$(date +%s)
    email="mail-check-$stamp@example.com"
    password="Spring-river-$RANDOM-42"
    new_password="Autumn-lake-$RANDOM-17"
    ip="10.77.$((RANDOM % 250)).$((RANDOM % 250 + 1))"  # своё «адрес клиента»: лимиты не мешают
    api() { curl -s -H "X-Forwarded-For: $ip" "$@"; }
    login_code() {
        api -o /dev/null -w '%{http_code}' --data-urlencode "username=$email" \
            --data-urlencode "password=$1" "$URL/api/v1/auth/login"
    }

    echo "${B}подтверждение e-mail${N} ($email)"
    code=$(api -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
        -d "{\"email\":\"$email\",\"password\":\"$password\"}" "$URL/api/v1/auth/register")
    check "регистрация" 201 "$code"
    token=$(mail_token "$email" verify-email)
    check "письмо со ссылкой подтверждения в логе" yes "$([ -n "$token" ] && echo yes || echo no)"
    code=$(curl -s -o /dev/null -w '%{http_code}' "$URL/account/verify-email?token=$token")
    check "страница по ссылке открывается (токен ещё не потрачен)" 200 "$code"
    code=$(api -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
        -d "{\"token\":\"$token\"}" "$URL/api/v1/auth/email/verify")
    check "подтверждение" 204 "$code"
    code=$(api -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
        -d "{\"token\":\"$token\"}" "$URL/api/v1/auth/email/verify")
    check "та же ссылка второй раз" 400 "$code"
    body=$(api --data-urlencode "username=$email" --data-urlencode "password=$password" \
        "$URL/api/v1/auth/login")
    access=$(printf '%s' "$body" | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')
    body=$(api -H "Authorization: Bearer $access" "$URL/api/v1/users/me")
    check "в профиле email_verified" true \
        "$(printf '%s' "$body" | grep -o '"email_verified":[a-z]*' | cut -d: -f2)"

    echo "${B}сброс пароля${N}"
    code=$(api -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
        -d "{\"email\":\"$email\"}" "$URL/api/v1/auth/password/forgot")
    check "«забыли пароль»" 202 "$code"
    token=$(mail_token "$email" reset-password)
    check "письмо со ссылкой сброса в логе" yes "$([ -n "$token" ] && echo yes || echo no)"
    code=$(api -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
        -d "{\"token\":\"$token\",\"new_password\":\"$new_password\"}" \
        "$URL/api/v1/auth/password/reset")
    check "новый пароль по ссылке" 204 "$code"
    check "вход со старым паролем" 401 "$(login_code "$password")"
    check "вход с новым паролем" 200 "$(login_code "$new_password")"
    code=$(api -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
        -d "{\"token\":\"$token\",\"new_password\":\"Another-pass-$RANDOM-9\"}" \
        "$URL/api/v1/auth/password/reset")
    check "ссылка сброса второй раз" 400 "$code"
    code=$(api -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
        -d "{\"email\":\"nobody-$stamp@example.com\"}" "$URL/api/v1/auth/password/forgot")
    check "«забыли пароль» для несуществующего адреса — тот же ответ" 202 "$code"
}

run_race() {
    need_local
    local_dc --profile tools run --rm race
}

run_load() {
    need_local
    if [ "$(curl -s "$URL/api/v1/resources?limit=1")" = "[]" ]; then
        echo "${R}нет ресурсов и слотов:${N} сначала ./stand.sh seed" >&2
        exit 1
    fi
    local_dc --profile tools run --rm load
}

run_backup() {
    need_local
    local tmp started size
    tmp=$(mktemp -d)
    # shellcheck disable=SC2064 # the path is fixed now: the variable is gone at exit
    trap "rm -rf '$tmp'" EXIT
    started=$(date +%s)
    local_dc exec -T db pg_dump -U postgres -Fc slots > "$tmp/slots.dump"
    size=$(du -h "$tmp/slots.dump" | cut -f1)
    echo "  дамп: $size"
    local_dc exec -T db psql -U postgres -q -c "SET client_min_messages = warning" \
        -c "DROP DATABASE IF EXISTS slots_restore_check" -c "CREATE DATABASE slots_restore_check"
    local_dc exec -T db pg_restore -U postgres -d slots_restore_check --no-owner \
        --no-privileges --exit-on-error --single-transaction < "$tmp/slots.dump"
    echo "  восстановлено за $(( $(date +%s) - started )) с, проверяю"
    local status=0
    local_dc run --rm --no-deps -T \
        -v "$PWD/scripts/verify_restore.py:/srv/scripts/verify_restore.py:ro" \
        api python scripts/verify_restore.py \
        postgresql://postgres:postgres@db:5432/slots_restore_check || status=$?
    local_dc exec -T db psql -U postgres -q -c "DROP DATABASE slots_restore_check"
    return "$status"
}

run_logs() {
    need_local
    local_dc logs -f --tail 50 api
}

run_down() {
    local_dc --profile tools down -v
}

run_ha_up() {
    build_with_retry ha_dc
    if ! ha_dc up -d --wait; then
        echo
        echo "${R}стенд не поднялся.${N} Контейнеры:"
        ha_dc ps -a
        echo
        echo "${B}лог API и миграций${N}"
        ha_dc logs --tail 30 migrate api-1 api-2
        echo
        echo "Пересоздать стенд: ./stand.sh ha-down && ./stand.sh ha-up"
        exit 1
    fi
    echo
    echo "API         http://localhost:8080/docs"
    echo "Prometheus  $PROMETHEUS/alerts"
    echo "Alertmanager http://localhost:9093"
}

run_ha_smoke() {
    need_ha
    local network
    network=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' \
        "$(ha_dc ps -q lb)" | awk '{print $1}')
    docker run --rm --network "$network" \
        -v "$PWD/smoke:/src/smoke:ro" -v "$PWD/pyproject.toml:/src/pyproject.toml:ro" -w /src \
        -e SMOKE_BASE_URL=http://lb:8080 -e SMOKE_ADMIN_EMAIL="$ADMIN_EMAIL" \
        -e SMOKE_ADMIN_PASSWORD="$ADMIN_PASSWORD" -e SMOKE_ADMIN_TOTP_SECRET="$ADMIN_TOTP" \
        -e SMOKE_METRICS_TOKEN="$HA_METRICS_TOKEN" -e PYTHONDONTWRITEBYTECODE=1 \
        -e PIP_ROOT_USER_ACTION=ignore -e PIP_DISABLE_PIP_VERSION_CHECK=1 \
        python:3.12-slim sh -c "pip install -q httpx==0.29.0 pytest==9.2.0 \
pytest-asyncio==1.5.0 pyotp==2.12.2 && pytest smoke -v -p no:cacheprovider -o filterwarnings= --durations=5 --durations-min=1"
}

run_chaos() {
    need_ha
    ./deploy/ha/chaos.sh
}

run_alerts() {
    need_ha
    local raw found
    if ! raw=$(curl -sf --max-time 5 "$PROMETHEUS/api/v1/alerts"); then
        echo "${R}Prometheus не отвечает на $PROMETHEUS${N}: стенд запущен через ./stand.sh ha-up?" >&2
        exit 1
    fi
    found=$(printf '%s' "$raw" | grep -o '"alertname":"[^"]*"\|"state":"[a-z]*"' \
        | cut -d'"' -f4 | paste - - || true)
    if [ -z "$found" ]; then
        echo "  сейчас ничего не горит"
    else
        printf '%s\n' "$found" | while read -r name state; do
            printf '  %-32s %-8s docs/RUNBOOK.md#%s\n' "$name" "$state" \
                "$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]')"
        done
    fi
    echo "  подробно: $PROMETHEUS/alerts"
}

run_ha_down() {
    ha_dc down -v
}

dispatch() {  # smoke-full -> run_smoke_full
    "run_$(printf '%s' "$1" | tr - _)"
}

run() {  # run <сценарий>: описание, затем запуск
    echo
    echo "${B}== $1: $(title "$1")${N}"
    describe "$1"
    echo
    dispatch "$1"
}

list() {
    local n=0 name
    echo "${B}Локальный стенд${N} ${D}($URL)${N}"
    for name in $LOCAL_SCENARIOS; do
        n=$((n + 1))
        printf '  %2d) %-11s %s\n' "$n" "$name" "$(title "$name")"
    done
    echo "${B}Стенд отказоустойчивости${N} ${D}(http://localhost:8080)${N}"
    for name in $HA_SCENARIOS; do
        n=$((n + 1))
        printf '  %2d) %-11s %s\n' "$n" "$name" "$(title "$name")"
    done
}

by_number() {
    local n=0 name
    for name in $LOCAL_SCENARIOS $HA_SCENARIOS; do
        n=$((n + 1))
        if [ "$n" = "$1" ]; then
            echo "$name"
            return
        fi
    done
}

menu() {
    local choice name
    while true; do
        echo
        list
        echo
        printf 'Номер или имя сценария (q — выход): '
        read -r choice || exit 0
        case "$choice" in
            q | Q | й | Й | exit | выход | "") exit 0 ;;  # й — та же клавиша в русской раскладке
        esac
        name=$(by_number "$choice")
        [ -n "$name" ] || name="$choice"
        if ! title "$name" >/dev/null; then
            echo "${R}нет такого сценария:${N} $choice — введите номер из списка"
            continue
        fi
        echo
        echo "${B}== $name: $(title "$name")${N}"
        describe "$name"
        printf '\nEnter — запустить, любой другой ввод — назад: '
        read -r choice || exit 0
        [ -z "$choice" ] || continue
        ( dispatch "$name" ) || echo "${R}сценарий завершился с ошибкой${N}"
        printf '\nEnter — к меню: '
        read -r _ || exit 0
    done
}

case "${1:-}" in
    "") menu ;;
    list | -l) list ;;
    help | -h | --help)
        if [ -n "${2:-}" ] && title "$2" >/dev/null; then
            echo "${B}== $2: $(title "$2")${N}"
            describe "$2"
        else
            sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
            echo
            list
        fi
        ;;
    *)
        if title "$1" >/dev/null; then
            run "$1"
        else
            echo "${R}нет такого сценария:${N} $1" >&2
            list >&2
            exit 1
        fi
        ;;
esac
