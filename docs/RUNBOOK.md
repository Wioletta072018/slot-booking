# Runbook

Что делать при алертах и в плановых операциях. Каждый алерт из
`deploy/monitoring/alerts.yml` и `deploy/server/alerts-server.yml` ссылается сюда
(тесты `tests/test_monitoring.py` и `tests/test_server.py` проверяют, что раздел
есть). Запуск на своём сервере и действия при сбоях там — [SERVER.md](SERVER.md).

## Первые пять минут

На своём сервере пункты 1–3 собраны в `./server.sh status`, логи —
`./server.sh logs <сервис>`, Grafana — `./server.sh monitoring`.

1. **Масштаб.** Дашборд *Slot Booking API* (`deploy/monitoring/grafana-dashboard.json`):
   доля 5xx, p95, пул БД, Redis, e-mail. Публичная проверка:
   `curl -s $URL/health/ready` (200 и `ok` или `degraded`; 503 — экземпляр ещё ни
   разу не видел базу).
2. **Детали.** `curl -s -H "Authorization: Bearer $METRICS_TOKEN" $URL/health/ready`
   показывает базу, реплики и Redis по отдельности.
3. **Ошибки.** Sentry (если задан `SENTRY_DSN`): событие несёт тег `request_id`.
   В логах (JSON, stdout) ищите по `request_id`; у запросов после входа есть
   `user_id`. Клиент видит тот же `request_id` в ответе 500 и в заголовке
   `X-Request-ID`.
4. **Что менялось.** Последний деплой (GitHub → Actions → CD), миграции, переменные.
   Если проблема началась с деплоя — откат (раздел «Деплой и откат»), разбор потом.

Критичность: `critical` — пользователи не могут работать, реагировать сразу;
`warning` — деградация или риск, в рабочее время.

## Алерты

### SlotBookingApiDown

Экземпляр не отвечает на `/metrics` две минуты (`SlotBookingNoInstances` — ни один).

- Платформа: Render → Events/Logs; `fly status` и `fly logs`;
  `kubectl -n slot-booking get pods` и `kubectl describe pod`.
- Частые причины: процесс не стартует (ошибка конфигурации — в логе первой строкой
  `ValidationError` с именем переменной), OOM, нет связи с Prometheus
  (NetworkPolicy, `METRICS_TOKEN` в Prometheus не совпадает — тогда 401, а не down).
- Если упали все после деплоя — откат.

### SlotBookingHighErrorRate

Больше 2 % ответов 5xx пять минут.

- По маршрутам: `sum by (route, status) (rate(http_requests_total{status=~"5.."}[5m]))`.
- `503` с кодами в теле: `db_pool_exhausted`, `overloaded`, `request_timeout` —
  перегрузка (см. LoadShedding и DbPoolSaturated); `dependency_unavailable` —
  нет базы; `commit_outcome_unknown` — оборвалась связь во время COMMIT
  (клиент повторяет с тем же `Idempotency-Key`).
- `500 internal_error` — ошибка в коде: Sentry, по `request_id` в логах. Если
  появилась с деплоем — откат.

### SlotBookingHighLatency

p95 выше 500 мс десять минут при нагрузке от одного запроса в секунду. Вход и
регистрация не учитываются: они медленные намеренно (Argon2), за ними смотрит
`password_hashing_seconds`.

- `topk(5, histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket[5m]))))`
  — какой маршрут.
- `event_loop_lag_seconds` высокий — процессу не хватает CPU: масштабировать
  (больше экземпляров, `k8s/hpa.yaml`), проверить `password_hashing_seconds`
  (волна регистраций/входов).
- Пул БД занят — см. DbPoolSaturated. Медленные запросы в базе: в CNPG
  `log_min_duration_statement` = 500 мс, смотрите лог PostgreSQL.
- Redis недоступен — кэш выключен, все чтения идут в базу (см. RedisDown).

### SlotBookingLoadShedding

Экземпляры отклоняют запросы с 503 из-за `MAX_CONCURRENT_REQUESTS`.

- Временная волна — клиенты повторят по `Retry-After`, ничего не делать.
- Постоянно — добавить экземпляры. Ориентир из нагрузочного теста
  (`docs/LOAD_TEST.md`): 200–250 запросов/с на воркер с одним vCPU.
- Поднимать `MAX_CONCURRENT_REQUESTS` без новых CPU бесполезно: очередь вырастет,
  задержки тоже.

### SlotBookingDbPoolSaturated

Экземпляр держит занятыми больше 90 % соединений пула пять минут.

- Причина обычно не в размере пула, а в долгих транзакциях: медленный запрос,
  блокировки (`SELECT * FROM pg_stat_activity WHERE state <> 'idle'`), недоступная
  реплика, CPU.
- Увеличивать `DB_POOL_SIZE`/`DB_MAX_OVERFLOW` только с запасом по
  `max_connections` базы: (экземпляры × (пул + overflow)) + миграции + бэкапы.
  За PgBouncer (`DB_PGBOUNCER=true`) ограничение — пул PgBouncer.

### SlotBookingDbRetries

Транзакции повторяются чаще раза в секунду десять минут.

- `sum by (reason) (rate(db_retries_total[5m]))`, причина — SQLSTATE или класс
  ошибки: `40001`/`40P01`/`55P03` — конкуренция за одни строки (всплеск броней на
  один слот — нормально, если коротко); `25006` (read-only) и ошибки соединения —
  переключение primary: убедитесь, что оно закончилось
  (`kubectl -n slot-booking get cluster slots-pg`, статус Render).

### SlotBookingReplicaOut

Реплика не обслуживает чтения пять минут. Чтения автоматически ушли на primary —
пользователи не страдают, растёт нагрузка на primary.

- Детали с токеном: `/health/ready` → `replicas`. Причины: отставание больше
  `REPLICA_MAX_LAG_SECONDS`, остановлен приём WAL, реплика стала primary после
  переключения (тогда она исключена правильно).
- У приложения нет прав `pg_read_all_stats` — в логе одно предупреждение при
  старте; выполните `deploy/sql/least_privilege.sql`.

### SlotBookingRedisDown

Цепь Redis разомкнута две минуты. Сервис работает: кэша нет, лимиты считаются в
каждом процессе отдельно (суммарно мягче), блокировка подбора пароля — тоже
локальная.

- Sentinel: `redis-cli -p 26379 SENTINEL get-master-addr-by-name <service>`;
  Render/Upstash — статус провайдера.
- После восстановления цепь закроется сама за `REDIS_BREAKER_RESET_SECONDS`.

### SlotBookingEmailBacklog

Самое старое неотправленное письмо ждёт больше 15 минут.

- `docker logs`/логи платформы: `e-mail N failed (...)` — что отвечает SMTP.
- `SELECT count(*), min(created_at), max(attempts) FROM outbox_emails
   WHERE sent_at IS NULL AND failed_at IS NULL;`
- Частые причины: неверный пароль SMTP (`535`), исчерпан лимит провайдера
  (`421`/`454`), исходящий порт закрыт (NetworkPolicy разрешает 587 и 465).
- Письма не теряются: после исправления воркер отправит их сам, с повторами до
  `OUTBOX_MAX_ATTEMPTS`. Ссылки в письмах действуют 30 минут (сброс пароля) и
  48 часов (подтверждение) — пользователь может запросить новую.

### SlotBookingEmailFailures

Письма, от которых воркер отказался: постоянная ошибка (адрес не существует,
`5xx` от SMTP) или исчерпаны попытки.

- `SELECT id, recipient, last_error, failed_at FROM outbox_emails
   WHERE failed_at > now() - interval '1 hour';`
- Единичные `550 no such user` — опечатка в адресе, действий не нужно.
- Массово — проблема с доменом отправителя (SPF/DKIM/DMARC) или блокировка у
  провайдера: проверить панель провайдера.
- Отправить заново эти письма нельзя: при отказе их текст стирается (в нём
  одноразовые ссылки). Пользователь запрашивает новую ссылку, когда причина
  устранена.

### SlotBookingLoginAbuse

Лимит входов срабатывает чаще раза в секунду десять минут — вероятно, перебор
паролей по украденным базам.

- Сервис защищён: лимит на IP, блокировка e-mail после 5 ошибок, Argon2.
- Посмотреть источники: в логах `429` на `/api/v1/auth/login` с адресами клиентов
  (если адреса одной сети — заблокировать на уровне WAF/Cloudflare).
- Проверить успешные входы с тех же адресов в журнале:
  `SELECT actor_id, ip, created_at FROM audit_log WHERE action = 'auth.login_succeeded'
   AND created_at > now() - interval '1 hour' ORDER BY created_at DESC;`
  При подозрении на взлом аккаунта — бан (`POST /api/v1/admin/users/{id}/ban`
  завершает все сессии) и сброс пароля пользователем.

### SlotBookingBackupStale

Только для своего сервера (`./server.sh`). Последний удачный бэкап старше 26 часов.
Тот же раздел для `SlotBookingBackupNeverRan` (удачного бэкапа не было ни разу с
запуска мониторинга) и `SlotBookingRestoreCheckStale` (неделю нет удачной проверки
восстановления).

- Включён ли таймер: `systemctl list-timers slot-booking-nightly.timer`; если нет —
  `./server.sh install-timers`.
- Почему ночная задача упала: `journalctl -u slot-booking-nightly --since -2d`.
- Запустить вручную и увидеть ошибку: `./server.sh backup`. Частые причины: база
  остановлена, кончился диск, в `.env` пуст `BACKUP_AGE_RECIPIENT`, неверные ключи
  S3 (`403`) или нет сети до S3.
- Проверка восстановления: `./server.sh restore-check`. Если не прошли проверки
  целостности (`failures` в выводе) — данные испорчены уже в рабочей базе: не ждите
  следующих бэкапов, разберитесь по выводу и, если нужно, восстановите более
  ранний (`./server.sh backups`). Локально хранятся 14 дней и три последних всегда.
- После исправления: `./server.sh backup` — алерт уйдёт в течение 15 минут.

### SlotBookingDiskSpaceLow

Только для своего сервера. На корневом разделе меньше 15% (`critical`: меньше 5%).
Когда диск заполнится, PostgreSQL остановит запись — это приоритет.

- Что занято: `df -h /`, `docker system df`,
  `du -sh /opt/slot-booking/deploy/server/backups`.
- Освободить безопасно: `docker builder prune -f`, `docker image prune -f`,
  `./server.sh drop-database` (прежние базы после restore). Не используйте
  `docker image prune -a`: он удалит предыдущую версию для `rollback`.
- Бэкапов много: уменьшить `BACKUP_KEEP_DAYS` в `.env`, если копии уходят в S3.
- База растёт: `./server.sh psql`, затем
  `SELECT relname, pg_size_pretty(pg_total_relation_size(oid)) FROM pg_class
   WHERE relkind = 'r' ORDER BY pg_total_relation_size(oid) DESC LIMIT 10;`.
  Журнал аудита чистится раз в месяц (`AUDIT_RETENTION_DAYS`), вручную —
  `./server.sh purge-audit`.
- Если места нет совсем — увеличить диск у хостера; данные Docker на том же разделе.

### SlotBookingMemoryLow

Только для своего сервера. Доступно меньше 10% памяти 10 минут. Тот же раздел для
`SlotBookingHostMetricsDown` (node-exporter не отвечает — алерты про диск и
бэкапы слепы).

- Кто занимает: `docker stats --no-stream`; в Grafana — дашборд API.
- Мониторинг занимает около 400 МБ: на сервере с 2 ГБ выключите его
  (`COMPOSE_PROFILES=` в `.env`, затем `./server.sh up`) или увеличьте память.
- Swap: `swapon --show`; если его нет — docs/SERVER.md, шаг 1.3.
- Рост памяти API со временем — утечка: `./server.sh restart api` (без простоя),
  затем разбор по Sentry и логам.
- node-exporter не отвечает: `./server.sh logs node-exporter`, `./server.sh up`.

## Деплой и откат

CD (`.github/workflows/cd.yml`) запоминает живой коммит, выкатывает новый, гоняет
smoke-тесты и при провале сам откатывает. Вручную:

| Платформа | Откат |
|---|---|
| Render | Dashboard → сервис → Events → предыдущий деплой → *Rollback* |
| Fly.io | `fly releases --app <app>`, затем `fly deploy --app <app> --image <образ прошлого релиза>` |
| Kubernetes | `kubectl -n slot-booking rollout undo deployment/slot-booking-api` |
| Свой сервер | `./server.sh rollback` (повторный — обратно); `./server.sh update` откатывает сам, если новая версия не прошла проверки |

Откат кода безопасен, пока миграции только добавляли объекты (так устроены все
миграции, кроме 0004; см. ниже). Прежний код при старте не падает на ревизии
схемы, которой не знает: `alembic upgrade` пишет предупреждение и оставляет схему
как есть.

## Миграции

Схема меняется в два шага (expand/contract): сначала миграция только добавляет
(старый код с ней работает), удаление старого — отдельной миграцией в следующем
релизе. Пример — 0003 и 0004.

- **Выкатить код, не применяя последнюю миграцию:** `MIGRATIONS_TARGET=0004`
  (entrypoint выполнит `alembic upgrade 0004`).
- **Откатить схему:** только после отката кода, который её использует.
  ```bash
  MIGRATIONS_DATABASE_URL=... alembic downgrade -1   # на одну ревизию
  alembic current
  ```
  `downgrade` 0005 удаляет `outbox_emails`, `action_tokens` и
  `users.email_verified_at`: неотправленные письма и отметки о подтверждении
  пропадут. Перед `downgrade` — бэкап (`scripts/backup.sh`).
- Миграции берут advisory lock: параллельный запуск двух экземпляров безопасен.
- База уже мигрирована более новым релизом (откат кода): `alembic upgrade head`
  ничего не делает и пишет `the database is at revision ..., which this code does
  not know`. Это ожидаемо; схему не трогать.
- Миграция упала посередине: PostgreSQL выполняет её в транзакции, схема осталась
  прежней; исправить и запустить снова.

## Ротация секретов

Генерация: `python -m app.cli secret`. Где хранятся: Render — Environment,
Fly — `fly secrets set`, Kubernetes — Secret `slot-booking-secrets` (файлы в
`/run/secrets`), свой сервер — файлы в `deploy/server/secrets/`. После изменения
экземпляры перезапускаются. На своём сервере каждая строка таблицы ниже — одна
команда `./server.sh secret rotate <имя>` ([SERVER.md](SERVER.md#утёк-секрет)).

| Секрет | Как сменить | Что почувствуют пользователи |
|---|---|---|
| `JWT_SIGNING_KEY` | 1) `python -m app.cli public-key --signing-key=<старый>` (с `=`: ключ может начинаться с `-`); 2) новый ключ в `JWT_SIGNING_KEY`, старый публичный — в `JWT_ADDITIONAL_PUBLIC_KEYS`; 3) через `ACCESS_TOKEN_TTL_MINUTES` (15 мин) убрать старый публичный ключ | Ничего: выданные токены доживают свой срок |
| `DATA_ENCRYPTION_KEY` | 1) новый ключ в `DATA_ENCRYPTION_KEY`, старый — в `DATA_ENCRYPTION_OLD_KEYS` (JSON-список); 2) `python -m app.cli reencrypt` (печатает `checked`/`reencrypted`, можно повторять); 3) убрать старый ключ | Ничего. Без старого ключа 2FA перестанет работать: `reencrypt` в этом случае останавливается и ничего не портит |
| `SESSION_SECRET` | Заменить | Админы заново входят в панель `/admin` |
| `METRICS_TOKEN` | Заменить в приложении и в Prometheus (секрет для ServiceMonitor, `credentials_file`) | Ничего; на время рассинхрона — алерт ApiDown от 401 |
| Пароли БД | `ALTER ROLE slots_app PASSWORD '...'` (в CNPG — секрет `slots-pg-app-user`, оператор применит сам), затем обновить `DATABASE_URL` | Ничего при перезапуске по одному экземпляру |
| `SMTP_PASSWORD`, `SENTRY_DSN` | Выпустить новый у провайдера, заменить, отозвать старый | Ничего; письма ждут в outbox |
| `FIRST_ADMIN_PASSWORD` | Применяется при каждом старте. Открытые сессии админа остаются: завершить — `POST /api/v1/auth/logout-all` | Ничего |

Утечка секрета: сменить немедленно. Для `JWT_SIGNING_KEY` — без шага 2: старые
access-токены сразу перестанут приниматься, а refresh-токены (хранятся в базе как
хеши и от ключа подписи не зависят) продолжат работать.

## Бэкапы и восстановление

| Где работает | Основной механизм | Дополнительно |
|---|---|---|
| Render (платный план) | PITR: 3 дня (Hobby) или 7 дней (Pro и выше), не ближе 10 минут к текущему моменту, в новую базу; экспорт по кнопке *Create export* хранится 7 дней | `backup.yml`, если база доступна извне (IP allow list) |
| Render (free) | Нет: ни PITR, ни экспортов, база удаляется через 30 дней | Только `backup.yml` при внешнем доступе |
| Kubernetes (CNPG) | Barman Cloud: WAL непрерывно + ночной base backup, хранение 30 дней | `k8s/data/restore-drill.yaml` |
| Свой сервер | `./server.sh`: каждую ночь pg_dump → age → диск сервера и S3, перед каждым `update` — тоже | Раз в неделю восстановление в отдельную базу с проверкой; `./server.sh restore` подменяет базу только после проверки ([SERVER.md](SERVER.md#удалили-данные-по-ошибке-база-повреждена)) |
| Любая | `scripts/backup.sh` (pg_dump → age → S3) | `.github/workflows/backup.yml`: ежедневно + учебное восстановление по воскресеньям |

Цели: потеря данных (RPO) — минуты для PITR/CNPG, до суток для логических
бэкапов; время восстановления (RTO) — до часа на базу до нескольких ГБ.

Ключи шифрования бэкапов: `age-keygen -o backup-key.txt`; публичный ключ —
в `BACKUP_AGE_RECIPIENTS`, приватный хранится офлайн (менеджер паролей, сейф) и
в секрете `BACKUP_AGE_IDENTITY` только для учебного восстановления. Потеря
приватного ключа = потеря логических бэкапов.

Восстановление в прод (свой сервер — одной командой `./server.sh restore`):

1. Остановить запись: масштабировать API в 0 (или Render → Suspend).
2. Восстановить в **новую** базу:
   - Render: база → Recovery → Point-in-Time Recovery → *Restore database*
     (создаёт новую базу с тем же IP allow list);
   - CNPG: `restore-drill.yaml` с другим именем и `recoveryTarget.targetTime`;
   - логический бэкап: пустая база, роли (`deploy/sql/least_privilege.sql`), затем
     `RESTORE_DATABASE_URL=<владелец> AGE_IDENTITY_FILE=key.txt scripts/restore.sh [имя]`.
3. `python scripts/verify_restore.py <url>` — версия схемы, счётчики мест, защита
   журнала, последовательности.
4. Переключить `DATABASE_URL` (и `MIGRATIONS_DATABASE_URL`) на новую базу,
   вернуть API.
5. Учесть потерянный интервал: письма из `outbox_emails` после восстановления
   отправятся повторно, если были отправлены после момента восстановления.

Учебное восстановление: `backup.yml` по воскресеньям восстанавливает последний
бэкап во временную базу и проверяет его; провал виден в Actions и приходит
уведомлением. CNPG — раз в месяц, команды — [DEPLOY.md](DEPLOY.md#учебное-восстановление-cnpg).

## Пользователи и данные

- **Заблокирован вход после ошибок пароля.** Снимается само через 15 минут или
  сбросом пароля по ссылке. Вручную: `python -m app.cli unlock --email <e-mail>`
  (свой сервер: `./server.sh cli unlock --email <e-mail>`)
  (нужен доступ к Redis; если Redis недоступен, блокировка в памяти процесса
  снимется перезапуском).
- **Потерян телефон с 2FA.** Проверить личность вне системы (не по письму с того
  же адреса), затем `POST /api/v1/admin/users/{id}/reset-mfa`: 2FA выключается,
  все сессии завершаются. Админ не может сбросить сам себе — это делает другой
  админ; единственный админ — через `FIRST_ADMIN_TOTP_SECRET` и перезапуск.
- **Не приходит письмо.** Есть ли строка в `outbox_emails` для адреса и что в
  `last_error`; не в спаме ли (SPF/DKIM домена отправителя). Подтвердить адрес
  вручную: `POST /api/v1/admin/users/{id}/verify-email`.
- **Запрос по GDPR.** Пользователь делает сам: `GET /api/v1/users/me/export`
  (все данные в JSON), `DELETE /api/v1/users/me` (с паролем). Запрос по почте:
  проверить личность, выгрузить/удалить через админку. Срок ответа — месяц.
  Подробнее — `docs/PRIVACY.md`.
- **Срок хранения журнала.** На своём сервере — само раз в месяц (ночной таймер).
  Иначе раз в месяц:
  `psql "$MIGRATIONS_DATABASE_URL" -v ON_ERROR_STOP=1 -v retention_days=180 -f deploy/sql/purge_audit_log.sql`
  (повторять, пока удаляет строки).

## Логи

Приложение пишет JSON в stdout (`LOG_JSON=true`): `ts`, `level`, `logger`, `msg`,
`request_id`, `user_id`, у access-лога — `status`, `duration_ms`. Пароли, токены
и тексты писем в лог не попадают; адреса в логах e-mail маскируются.

Куда отправлять:

- **Render:** Dashboard → Log Streams (syslog в Better Stack, Datadog, Papertrail и т.п.).
- **Fly.io:** `fly logs`; долговременно — Fly Log Shipper в выбранное хранилище.
- **Kubernetes:** агент на узлах, читающий stdout контейнеров (Grafana Alloy в
  Loki, Vector, Fluent Bit) — приложению ничего настраивать не нужно.
- **Свой сервер:** `./server.sh logs <сервис>`; Docker хранит по 5 файлов × 10 МБ на
  контейнер. Хранить дольше — агент (Vector, Grafana Alloy), читающий логи Docker.

Срок хранения логов задаётся в хранилище; разумно 30 дней (в них IP-адреса —
персональные данные).
