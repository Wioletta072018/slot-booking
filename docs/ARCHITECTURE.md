# Архитектура и отказоустойчивость

## 1. Компоненты

```mermaid
flowchart LR
    client([Клиент])
    admin([Администратор])

    subgraph edge[Вход]
        lb[Прокси платформы<br/>Render, Fly, Gateway, nginx]
    end

    subgraph app[API: несколько процессов без состояния]
        mw[Middleware: адрес клиента, заголовки,<br/>request id, ограничение нагрузки, таймаут]
        api[FastAPI /api/v1]
        web[Сайт /]
        panel[SQLAdmin /admin]
        svc[Сервисы → Unit of Work → репозитории]
    end

    subgraph pg[PostgreSQL]
        pooler[PgBouncer]
        primary[(primary)]
        standby[(hot standby)]
        primary == streaming ==> standby
    end

    subgraph rd[Redis]
        master[(master)]
        replica[(replica)]
        sentinel{{Sentinel}}
        master --> replica
        sentinel -.-> master
    end

    client --> lb --> mw --> api --> svc
    mw --> web --> svc
    admin --> lb --> mw --> panel --> svc
    svc -->|записи, вход, свои данные| pooler --> primary
    svc -->|каталог| standby
    svc -.->|кэш, лимиты| sentinel
```

| Решение | Причина |
|---|---|
| PostgreSQL хранит данные, Redis только ускоряет | Без Redis сервис работает: кэш пропускается, лимиты считаются в процессе |
| Процессы API без состояния | Любой можно остановить или заменить |
| Правила продублированы ограничениями в БД | Ошибка в коде или ручная правка не ломает счётчики и пересечения |
| Каждое чтение идёт туда, где данные достаточно свежие | Реплики разгружают primary, но не там, где нужна своя только что сделанная запись (§5) |
| Сайт и админка работают через те же сервисы, что и API | Нет второго пути записи в обход правил, лимитов и аудита |

## 2. Слои кода

```
app/
  main.py, bootstrap/   сборка FastAPI: middleware, обработчики ошибок, жизненный цикл
  api/, admin/, web/    HTTP: маршруты API, панель, страницы сайта; без SQL и друг без друга
  container.py          создание и связывание долгоживущих объектов
  services/             сценарии: auth, catalog, bookings, admin, maintenance
  repositories/         SQL; UnitOfWork и TransactionRunner
  models/, db/          ORM-модели, движки, кластер primary и реплик, разбор ошибок БД
  core/                 без фреймворков: настройки, ошибки, токены, шифрование, кэш, лимиты
```

Направление зависимостей проверяет import-linter (`lint-imports`, контракты в
`pyproject.toml`): например, `api` не импортирует `repositories`, а `core.errors`,
`core.config`, `core.tokens` и `core.crypto` не зависят от FastAPI и SQLAlchemy.

Транзакциями управляет только `TransactionRunner`:

```python
async def book(
    self, *, user_id: int, slot_id: int, idempotency_key: str | None = None
) -> BookingResult:
    async def work(uow: UnitOfWork) -> BookingResult:
        ...  # бизнес-логика и вызовы репозиториев
        uow.after_commit(lambda: self._cache.invalidate(slots_ns(resource_id)))

    return await self._tx(work)
```

Раннер начинает транзакцию и фиксирует или откатывает её. Нарушение ограничения он
переводит в доменную ошибку по имени ограничения (`uq_bookings_active_slot_user` →
`409 already_booked`). Временные сбои (`40001`, `40P01`, `55P03`, `57P0x`, `25006`,
`08xxx`, обрыв соединения) он повторяет с паузой и случайным разбросом, но не дольше
дедлайна запроса. Хуки `after_commit` выполняются только после успешного коммита.

Запись, у которой соединение оборвалось во время COMMIT, раннер не повторяет: она
могла примениться. Клиент получает `503 commit_outcome_unknown` и может повторить
запрос с тем же `Idempotency-Key` (тест `test_runner_does_not_retry_an_interrupted_commit`).

## 3. Путь брони

```mermaid
sequenceDiagram
    autonumber
    participant C as Клиент
    participant A as API
    participant P as PostgreSQL primary
    participant R as Redis

    C->>A: POST /bookings {slot_id}, Idempotency-Key: K
    A->>R: лимит (Lua, GCRA); без Redis — в памяти процесса
    A->>P: BEGIN
    A->>P: INSERT idempotency_keys (user, K) ON CONFLICT DO NOTHING RETURNING id
    alt ключ уже был
        A->>P: прочитать сохранённый ответ, ROLLBACK
        A-->>C: 201, Idempotent-Replayed: true
    else новый ключ
        A->>P: UPDATE slots SET booked_count+1<br/>WHERE id=? AND booked_count<capacity AND starts_at>now()
        Note over P: параллельные запросы ждут блокировку строки,<br/>затем условие проверяется заново
        alt обновлено 0 строк
            A->>P: ROLLBACK
            A-->>C: 409 slot_full или slot_in_past
        else обновлена 1 строка
            A->>P: INSERT bookings, сохранить ответ под ключом
            A->>P: COMMIT
            A->>R: увеличить версию кэша слотов
            A-->>C: 201
        end
    end
```

Бронь всегда выполняется на primary. Отмена блокирует слот, затем бронь — в том же
порядке, что и бронирование; массовые операции (бан, удаление пользователя) блокируют
слоты по возрастанию id. Поэтому эти операции не образуют взаимных блокировок.

## 4. Модель данных

```mermaid
erDiagram
    users ||--o{ bookings : ""
    users ||--o{ user_sessions : ""
    user_sessions ||--o{ session_tokens : ""
    users ||--o{ idempotency_keys : ""
    users ||--o{ action_tokens : ""
    resources ||--o{ slots : ""
    slots ||--o{ bookings : ""

    users {
        int id PK
        string email UK
        bool is_admin
        bool is_active
        string totp_secret_enc
        bigint totp_last_step
        timestamptz email_verified_at
    }
    action_tokens {
        string token_hash PK
        int user_id FK
        string purpose
        timestamptz expires_at
        timestamptz used_at
    }
    outbox_emails {
        bigint id PK
        string recipient
        text body
        int attempts
        timestamptz next_attempt_at
        timestamptz sent_at
    }
    user_sessions {
        string id PK
        int user_id FK
        string[] amr
        timestamptz expires_at
        timestamptz revoked_at
    }
    session_tokens {
        string token_hash PK
        string session_id FK
        timestamptz rotated_at
    }
    slots {
        int id PK
        int resource_id FK
        timestamptz starts_at
        timestamptz ends_at
        int capacity
        int booked_count
    }
    bookings {
        int id PK
        int slot_id FK
        int user_id FK
        string status
    }
    audit_log {
        bigint id PK
        int actor_id
        string action
        jsonb details
    }
```

- `audit_log`: изменения и удаления запрещает триггер, а миграция `0003` отзывает у всех
  ролей, кроме владельца, права `UPDATE`, `DELETE` и `TRUNCATE`. У `actor_id` нет
  внешнего ключа, чтобы записи переживали удаление пользователя.
- Refresh-токены и токены ссылок из писем — 256 случайных бит; в базе только SHA-256.
  Токен ссылки тратится атомарным `UPDATE ... WHERE used_at IS NULL AND expires_at > now()
  RETURNING`, поэтому два одновременных перехода по ссылке не сработают дважды.
- `outbox_emails` не связана с `users`: письмо об удалении аккаунта уходит уже после
  удаления.

## 5. Реплики и маршрутизация чтений

| Чтение | Куда | Причина |
|---|---|---|
| Каталог: ресурсы, слоты, свободные места | реплика, если доступна; первые секунды после записи в этот ресурс — primary | Отставание в секунды допустимо; бронь всё равно проверяется на primary, а только что изменённое видно сразу |
| Вход, сессии, `/users/me` | primary | Отозванная сессия не должна действовать из-за отставания реплики |
| Свои брони, админка, статистика | primary | Пользователь должен сразу видеть свою новую бронь |
| Все записи | primary | |

Реплика обслуживает чтения, только если одновременно:

1. закрыт её circuit breaker;
2. `pg_is_in_recovery()` истинно: повышенная до primary бывшая реплика исключается;
3. WAL receiver в состоянии `streaming`: оторванная от primary реплика может
   показывать нулевое отставание, оставаясь устаревшей;
4. отставание не больше `REPLICA_MAX_LAG_SECONDS` (2 с).

Статус WAL receiver PostgreSQL показывает только ролям с `pg_read_all_stats`. Без неё
реплика считается недоступной, а в лог пишется ошибка с подсказкой
(`test_replica_check_works_for_a_least_privilege_role`).

Состояние реплик проверяется каждые `REPLICA_CHECK_INTERVAL_SECONDS`. Если реплика
отказала посреди запроса, её breaker открывается, а чтение повторяется на primary.

**Кэш и реплики.** После записи версия кэша увеличивается. Читатель, пришедший сразу
после этого, мог бы прочитать с реплики старые данные: она ещё не применила запись,
хотя её отставание в пределах нормы. Поэтому инвалидация открывает окно (отставание +
интервал проверки, по умолчанию 4 с): в это окно список ресурсов и слоты этого
ресурса читаются с primary и не кэшируются. Кто только что забронировал или отменил,
сразу видит изменение (`test_writes_are_visible_at_once_while_the_replica_lags`:
воспроизведение WAL на реплике остановлено, а список всё равно свежий).

**Одновременные промахи** по одному ключу внутри процесса объединяются в одну загрузку.
Если запрос, выполнявший загрузку, отменён, ожидающие загружают сами
(`test_single_flight_survives_a_cancelled_leader`).

## 6. Поведение при отказах

| Отказ | Что видит клиент | Как обеспечено | Где проверено |
|---|---|---|---|
| Остановлен процесс API | Запросы обслуживают другие | Процессы без состояния, PDB, балансировщик | `tests/ha/test_stand.py`, `chaos.sh` |
| Упал Redis master | Работа без кэша, затем Sentinel повышает реплику, клиент переподключается | Sentinel, `master_for`, breaker | `test_stand.py`, `test_redis_sentinel.py`, `chaos.sh` |
| Redis недоступен совсем | Всё работает без кэша; лимиты в каждом процессе | Breaker; лимитер в памяти | `test_resilience.py`, `test_ratelimit.py`, e2e |
| Breaker в состоянии half-open, пробный запрос отменён | Новая проба после ещё одного интервала | Срок жизни пробы | `test_breaker_recovers_from_an_abandoned_probe` |
| Реплика упала или отстала | Чтения на primary | Проверки из §5, breaker, повтор на primary | `test_replication.py`, `test_stand.py` |
| Упал primary | Запись: `503` с `Retry-After`; после повышения реплики работает без рестарта | DSN с несколькими хостами (`target_session_attrs=read-write`) или Service `-rw` в CloudNativePG; сброс соединения после `25006` и `57P0x` | `test_failover.py`, `test_stand.py` |
| Обрыв соединения во время COMMIT | `503 commit_outcome_unknown` | Раннер не повторяет такую запись | `test_runner_does_not_retry_an_interrupted_commit` |
| Потеря подтверждённых данных при failover | В Kubernetes нет: коммит ждёт подтверждения от standby | `synchronous`, `dataDurability: required` в CloudNativePG | только конфигурация |
| PostgreSQL недоступен | `503` за доли секунды; `/health/live` 200 | Разбор ошибок; liveness не проверяет БД | `test_api_returns_503_when_database_is_down` |
| Долгая блокировка | `lock_timeout` 3 с, повтор, затем `503 service_busy` | Таймауты сессии и роли | `test_lock_contention_returns_503_instead_of_hanging` |
| Медленный запрос | `statement_timeout` 5 с, `503 query_timeout` | Таймауты | `test_statement_timeout_maps_to_503` |
| Пул соединений занят | `503 db_pool_exhausted` через 5 с | `pool_timeout` | `test_pool_exhaustion_maps_to_503` |
| Перегрузка процесса | `503 overloaded` сразу | Лимит одновременных запросов | `test_load_shedding_rejects_beyond_capacity` |
| Зависший запрос | `503 request_timeout`; повторы не выходят за дедлайн | Дедлайн запроса | `test_request_timeout_and_deadline` |
| Ответ потерялся, клиент повторил | Та же бронь | `Idempotency-Key` | `test_idempotency.py` |
| Несколько экземпляров мигрируют одновременно | Миграции применяются один раз | Advisory lock в `alembic/env.py` | ручная проверка |
| Сломанный релиз | Откат на прошлый коммит | `cd.yml`: деплой, смоук-тесты, откат | workflow |

### Readiness

`/health/live` не проверяет зависимости: процесс жив, перезапуск не нужен.

`/health/ready` отвечает 503, пока процесс ни разу не достучался до primary, и 200
после этого. Новая версия с неверным адресом базы не получает трафик, и выкатка
останавливается. А при сбое базы позже экземпляры не выводятся из ротации все сразу и
не перезапускаются платформой: Render, например, перезапускает сервис после 60 секунд
неудачных проверок. Вместо этого запросы быстро получают 503 и восстанавливаются сами.
Текущее состояние — в поле `status` (`ok` или `degraded`), подробности — с
`METRICS_TOKEN`.

Обратная сторона: экземпляр, который потерял связь с базой только у себя (сетевой
раздел), остаётся в ротации. Его ответы 503 балансировщик может повторить на другом
экземпляре для идемпотентных запросов.

### Стенды

| Где | Что | Запуск |
|---|---|---|
| `tests/ha/` | Процессы без Docker: primary и standby (`initdb`, `pg_basebackup -R`), Redis master, реплика и Sentinel, два процесса API | `make test-ha`, джоба `ha` в CI |
| `deploy/ha/compose.yml` | nginx, 2 API, primary и реплика, Redis, реплика и 3 Sentinel | `make ha-up chaos`, джоба `ha-stand` в CI |
| `k8s/data/` | CloudNativePG (3 экземпляра, синхронная репликация, PgBouncer, бэкапы и PITR), Redis с Sentinel | `kubectl apply -k k8s/data`; проверены только схемы |
| `deploy/server/compose.yml` | Продакшен на одном сервере: Caddy (HTTPS), 2 API, PostgreSQL, Redis, бэкапы, мониторинг. Не отказоустойчив к гибели сервера: защита — бэкапы в S3 и восстановление на новом ([SERVER.md](SERVER.md#сервер-умер)) | `./server.sh`, джоба `server-stand` в CI |

### Миграции

Миграции, которые только добавляют объекты, совместимы с кодом предыдущего релиза.
При откате кода `alembic upgrade head` в прежней версии видит в базе незнакомую ей
ревизию и оставляет схему как есть (предупреждение в логе), а не падает при старте.
`0003` добавляет сессии, колонки TOTP и защиту аудита — версия 1.1 с ней работает.
`0004` удаляет хранилище токенов версии 1.1. Для обновления с 1.1 без ошибок у ещё
работающих старых экземпляров сначала мигрируйте до `0003` (`MIGRATIONS_TARGET=0003`),
а `0004` примените, когда экземпляров 1.1 не останется.

## 7. Обработка HTTP-запроса

Снаружи внутрь: `ProxyHeaders` (адрес клиента и схема) → `SecurityHeaders` →
`RequestContext` (request id, метрики, журнал, 500 без деталей) → `LoadShedding` →
`TrustedHost` → `CORS` → `BodySizeLimit` → `RequestTimeout` → FastAPI. Всё написано на
чистом ASGI, без `BaseHTTPMiddleware`.

## 8. Наблюдаемость

- Журнал в JSON; в каждой записи запроса — `request_id` и, после входа, `user_id`.
- Ошибки — в Sentry (`SENTRY_DSN`), с тегом `request_id`; персональные данные и
  секреты вырезаются до отправки (`app/core/observability.py`).
- Метрики (`/metrics`): `http_requests_total{method,route,status}`,
  `http_request_duration_seconds`, `http_requests_in_flight`, `http_requests_shed_total`,
  `bookings_total{outcome}`, `db_retries_total{reason}`, `db_reads_total{target}`,
  `db_replica_lag_seconds`, `db_replica_healthy`, `db_pool_connections_in_use`,
  `db_pool_connections_max`, `cache_requests_total{result}`, `rate_limited_total{scope}`,
  `rate_limit_fallback_total{scope}`, `redis_circuit_open`, `emails_total{outcome}`,
  `outbox_pending`, `outbox_oldest_pending_seconds`, `password_hashing_seconds`,
  `event_loop_lag_seconds`, `process_*`, `app_info{version,commit}`.
- Алерты — `deploy/monitoring/alerts.yml` (для Prometheus Operator —
  `k8s/monitoring/`), у каждого раздел в [RUNBOOK](RUNBOOK.md); unit-тесты правил —
  `alerts.test.yml`. Дашборд Grafana — `deploy/monitoring/grafana-dashboard.json`.
- Журнал аудита: кто, что, над чем, с какого IP; дашборд в `/admin`.

### Письма

```mermaid
sequenceDiagram
    participant API
    participant DB as PostgreSQL
    participant W as Outbox-воркер
    participant SMTP
    API->>DB: BEGIN; токен (SHA-256); строка outbox_emails; COMMIT
    API-->>W: wake (после коммита)
    W->>DB: UPDATE ... FOR UPDATE SKIP LOCKED (аренда 2 мин)
    W->>SMTP: письмо
    W->>DB: sent_at, текст стирается
```

Письмо записывается в той же транзакции, что и действие, поэтому не уходит при
откате и не теряется при сбое SMTP. Воркер есть в каждом процессе; `SKIP LOCKED`
делит строки между ними. Временные ошибки (`4xx`, обрыв) — повтор через 1, 2, 4 …
минут, до часа; постоянные (`5xx`, отказ получателю) — сразу отказ. Доставка «как
минимум один раз».

Пример целей:

| Показатель | Цель | Сигнал |
|---|---|---|
| Доля 5xx на `/api/v1/*` | < 0,5% за 30 дней | расход бюджета ошибок в 14 раз быстрее нормы за час |
| p95 `POST /bookings` | < 300 мс | > 500 мс 10 минут |
| `db_replica_healthy` | 1 | 0 дольше 2 минут |
| `db_replica_lag_seconds` | < 1 с | > 2 с 5 минут |
| `http_requests_shed_total` | около 0 | рост — нужно больше процессов |
| `redis_circuit_open`, `rate_limit_fallback_total` | 0 | > 0 дольше 5 минут |

## 9. CI/CD

```mermaid
flowchart LR
    pr[PR или push] --> lint["ruff, mypy,<br/>import-linter, lock-файлы"]
    pr --> man["actionlint, compose,<br/>kubeconform, shellcheck"]
    pr --> test["тесты 3.12 и 3.13"]
    pr --> ha["HA-тесты"]
    pr --> sec["pip-audit, gitleaks,<br/>CodeQL, Trivy"]
    lint & test --> e2e["e2e: образ, смоук,<br/>гонка, отказы"]
    lint & test --> stand["стенд compose:<br/>смоук и chaos.sh"]
    lint & test --> srv["стек сервера: HTTPS, бэкап,<br/>обновление, откат, восстановление"]
    e2e & ha & srv --> img["образ: Trivy,<br/>SBOM, provenance"]
    img --> cd{CD на main}
    cd --> deploy["деплой коммита"] --> smoke[смоук в проде]
    smoke -->|ошибка| rb[откат и проверка]
```

## 10. Масштабирование и ограничения

- Брони одного слота выполняются по очереди на блокировке его строки. Для тысяч броней в
  секунду на один слот понадобилось бы разделить места на несколько строк-счётчиков.
- За PgBouncer (`DB_PGBOUNCER=true`) таймауты задаются на роли базы данных.
- Синхронная репликация добавляет к коммиту задержку до ближайшего standby; с
  `dataDurability: required` при потере всех standby запись останавливается.
- Без Redis лимиты и блокировка входа действуют в каждом процессе отдельно.
- Single-flight работает внутри процесса, не между процессами.
- Ориентир по мощности из нагрузочного теста: 200–250 запросов/с на воркер с одним
  vCPU при p95 до 100 мс; регистрации ограничены Argon2 (порядка 5 в секунду на
  2 vCPU). Подробно — [LOAD_TEST.md](LOAD_TEST.md).
