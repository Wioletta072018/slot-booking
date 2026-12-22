# Slot Booking API

[![CI](https://github.com/Wioletta072018/slot-booking/actions/workflows/ci.yml/badge.svg)](https://github.com/Wioletta072018/slot-booking/actions/workflows/ci.yml)
[![Security](https://github.com/Wioletta072018/slot-booking/actions/workflows/security.yml/badge.svg)](https://github.com/Wioletta072018/slot-booking/actions/workflows/security.yml)

Бронирование временных слотов с ограниченным числом мест (переговорки, корты,
приём у врача): сайт для клиентов, админка и API. FastAPI, SQLAlchemy 2 (async) и
Alembic, PostgreSQL, Redis.

**Сайт:** `https://<app>.onrender.com/` · **Админка:** `https://<app>.onrender.com/admin` ·
**Swagger:** `https://<app>.onrender.com/docs` (подставьте адрес после деплоя)

**Как запустить.** Локально — `./stand.sh` (меню проверок с описаниями) или
`make up`, см. [локальный запуск](#локальный-запуск). На своём сервере с HTTPS,
бэкапами и мониторингом — `./server.sh`, пошагово в [docs/SERVER.md](docs/SERVER.md).
С чего начать и что когда делать — [docs/START.md](docs/START.md). Пришёл патч или
новая версия — [обновление](#обновление).

**Если что-то не так:** локальный стенд — [таблица симптомов](#если-что-то-не-так);
ответ API с ошибкой — [коды ошибок](#коды-ошибок); сервер —
[docs/SERVER.md](docs/SERVER.md#если-что-то-пошло-не-так); пришёл алерт —
[docs/RUNBOOK.md](docs/RUNBOOK.md#алерты).

| Документ | Содержание |
|---|---|
| [docs/START.md](docs/START.md) | Режимы запуска, одни и те же действия локально и на сервере, что когда делать |
| [docs/SERVER.md](docs/SERVER.md) | Свой сервер: подготовка, домен, запуск, бэкапы, алерты, регламент, что делать при сбоях |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Слои, путь брони, реплики, поведение при отказах, стенды, CI/CD |
| [docs/DEPLOY.md](docs/DEPLOY.md) | Платформы и автоматизация: Fly.io, Kubernetes, переменные и секреты для CD, бэкапов и смоук-тестов |
| [SECURITY.md](SECURITY.md) | Модель угроз, сессии и ключи, 2FA, роли БД, цепочка поставки, ограничения |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Действия по алертам, откат, миграции, ротация секретов, бэкапы, пользователи |
| [docs/LOAD_TEST.md](docs/LOAD_TEST.md) | Нагрузочный тест: пропускная способность, узкие места, что изменено |
| [docs/PRIVACY.md](docs/PRIVACY.md) | Персональные данные по GDPR: что хранится, сроки, права, что сделать владельцу |
| [CHANGELOG.md](CHANGELOG.md) | Изменения по версиям |

## Что проверяется

- Параллельные брони: на 3 места из 60 одновременных запросов проходят ровно 3. Это
  проверяют тесты на реальном PostgreSQL и скрипт `scripts/race_demo.py` против
  запущенного сервиса.
- Отказы: тест `tests/ha/test_stand.py` на настоящих процессах поочерёдно убивает
  процесс API, Redis master, read-реплику и primary с повышением реплики. После этого
  он проверяет, что подтверждённые брони не потеряны и места не посчитаны дважды.
- Безопасность: 2FA для админов, отзываемые сессии, журнал аудита, который роль
  приложения не может изменить. Подробно в [SECURITY.md](SECURITY.md).
- Почта: подтверждение e-mail, сброс и смена пароля через outbox в той же
  транзакции; тесты с настоящим SMTP-сервером и прогон на стенде в режиме production.
- Эксплуатация: алерты с unit-тестами promtool и ссылками на runbook, дашборд
  Grafana, Sentry без персональных данных, зашифрованные бэкапы с еженедельным
  учебным восстановлением, нагрузочный тест.

## Стек

| | |
|---|---|
| API | FastAPI, Pydantic v2; access-токены JWT (EdDSA) с JWKS, refresh-токены случайные, TOTP |
| БД | PostgreSQL 16, streaming-реплики для чтения каталога; SQLAlchemy 2 (async), Alembic |
| Код | Unit of Work и репозитории; зависимости между слоями проверяет import-linter |
| Redis | Кэш и rate limit; Sentinel; при недоступности приложение работает без него |
| Сайт | Страницы на сервере (Jinja2) без внешних ресурсов; сессия в подписанной cookie, CSRF-токен, строгий CSP |
| Админка | SQLAdmin: вход с TOTP, сессии в БД, аудит изменений |
| Почта | Outbox в PostgreSQL, воркер с повторами, SMTP (любой провайдер) |
| Наблюдаемость | Prometheus (алерты, дашборд), JSON-логи с `request_id` и `user_id`, Sentry |
| Тесты | 325 тестов (9 из них на реплицированных кластерах), покрытие 96% |
| CI/CD | GitHub Actions: проверки, тесты, e2e на образе, стенд отказов, боевой стек сервера, деплой с откатом |
| Деплой | Свой сервер (`./server.sh`: Caddy с HTTPS, два API, бэкапы, мониторинг), Render, Fly.io, Kubernetes (CloudNativePG, Redis Sentinel, Gateway API) |

## Защита от двойной брони

Последовательность «прочитать свободные места, проверить, записать» на READ COMMITTED
пропускает параллельные транзакции; тест `test_naive_read_check_write_overbooks` это
воспроизводит. Здесь проверка и запись — одно условное выражение на primary:

```sql
UPDATE slots SET booked_count = booked_count + 1
 WHERE id = :slot_id AND booked_count < capacity AND starts_at > now()
RETURNING resource_id;
-- в той же транзакции: INSERT INTO bookings (...)
```

Параллельные транзакции ждут блокировку строки, после коммита первой PostgreSQL заново
проверяет условие на новой версии строки. Если места нет, обновлено 0 строк и клиент
получает `409 slot_full`. Те же правила продублированы ограничениями в БД:

| Ограничение | Что гарантирует |
|---|---|
| `CHECK (booked_count BETWEEN 0 AND capacity)` | Счётчик не выходит за вместимость |
| `UNIQUE (slot_id, user_id) WHERE status = 'active'` | Одна активная бронь пользователя на слот |
| `EXCLUDE USING gist (resource_id WITH =, tstzrange(...) WITH &&)` | Слоты одного ресурса не пересекаются |

## Отказы

| Что случилось | Что видит клиент |
|---|---|
| Упал один процесс API | Балансировщик отправляет запросы на другие |
| Упал Redis master | Без кэша, пока Sentinel не повысит реплику; лимиты считаются в памяти процесса |
| Read-реплика упала или отстала больше чем на 2 с | Чтения каталога идут на primary |
| Упал primary | Запись отвечает `503` с `Retry-After`; после повышения реплики работает без рестарта API |
| Соединение оборвалось во время COMMIT | `503 commit_outcome_unknown`: повторить с тем же `Idempotency-Key` |
| Перегрузка процесса | `503 overloaded` сразу, без очереди |
| Блокировка, долгий запрос, пул занят | Таймауты, повтор в пределах дедлайна запроса, затем `503` |

Каталог читается с реплик; вход, свои брони и админка — с primary, чтобы видеть
собственные записи сразу. Подробности и ссылки на тесты — в
[ARCHITECTURE.md](docs/ARCHITECTURE.md#5-реплики-и-маршрутизация-чтений).

```bash
make test-ha       # репликация, failover и Sentinel на локальных процессах (без Docker)
make ha-up chaos   # compose: nginx, 2 API, primary + реплика, Redis + 3 Sentinel
```

## Сайт для клиентов

`/` — обычные страницы для тех, кто бронирует: без Swagger, без установки и без
внешних скриптов, шрифтов и счётчиков. Интерфейс на английском, работает на телефоне.

![Расписание ресурса: дни, слоты и места точками](docs/web-booking.png)

| Страница | Что там |
|---|---|
| `/` | Все ресурсы и ближайшее свободное время у каждого |
| `/resources/{id}` | Дни на 2 недели вперёд со счётчиком свободных слотов; слоты дня: точки — места (зелёные свободны, серые заняты, жёлтая — ваша), кнопка **Book** |
| `/bookings` | Предстоящие брони с кнопкой **Cancel booking** и история |
| `/signup`, `/signin` | Регистрация; вход, при включённой 2FA — второй шаг с кодом |
| `/forgot-password` | Ссылка на сброс пароля по e-mail |
| `/account` | Подтверждение e-mail (повторная отправка), смена пароля, 2FA с QR-кодом, выгрузка своих данных, выход на всех устройствах, удаление аккаунта |
| `/account/verify-email`, `/account/reset-password` | Страницы из писем |

Время показывается в часовом поясе браузера, без JavaScript — в `WEB_TIMEZONE`.
Сайт работает через те же сервисы, что и API: те же правила брони, лимиты,
блокировки и журнал аудита. Админ видит ссылку на админку, но на сайте действует
как обычный пользователь. Настройки: `WEB_TITLE` — название в шапке,
`WEB_TIMEZONE`, `WEB_ENABLED=false` — только API (страницы из писем останутся).
Как защищены сессии и формы — [SECURITY.md](SECURITY.md#сайт).

## Админка

`/admin`: e-mail, пароль и код из приложения-аутентификатора.

![Дашборд админки](docs/admin-dashboard.png)

- **Dashboard**: пользователи, загрузка слотов, брони за сутки, неудачные входы,
  состояние БД, реплик и Redis, последние события аудита.
- **Users**: поиск, бан и разбан (сессии завершаются), удаление с освобождением мест.
- **Resources, Slots**: редактирование; `booked_count` только для чтения.
- **Bookings**: просмотр и отмена через тот же сервис, что и в API.
- **Audit log**: только чтение и экспорт.

## API

| Метод | Путь | Доступ | |
|---|---|---|---|
| POST | `/api/v1/auth/register` | все | лимит 20 в час на IP |
| POST | `/api/v1/auth/login` | все | форма OAuth2; при 2FA вместо токенов `mfa_token` |
| POST | `/api/v1/auth/login/mfa` | все | `mfa_token` и код → токены |
| POST | `/api/v1/auth/mfa/setup`, `/mfa/enable` | пользователь | подключение TOTP |
| POST | `/api/v1/auth/refresh` | все | новая пара токенов |
| POST | `/api/v1/auth/logout`, `/logout-all` | все / пользователь | |
| GET | `/api/v1/users/me` | пользователь | |
| GET, DELETE | `/api/v1/users/me/export`, `/users/me` | пользователь | выгрузка всех данных; удаление аккаунта с паролем |
| POST | `/api/v1/auth/password/forgot`, `/password/reset` | все | ссылка на сброс по e-mail; ответ одинаковый для любого адреса |
| POST | `/api/v1/auth/password/change` | пользователь | завершает остальные сессии |
| POST | `/api/v1/auth/email/verify`, `/email/resend` | все / пользователь | подтверждение e-mail |
| GET, POST | `/account/verify-email`, `/account/reset-password` | все | страницы из писем (есть и при `WEB_ENABLED=false`): GET показывает форму, токен тратит только POST |
| GET | `/api/v1/resources`, `/resources/{id}/slots` | все | реплика и кэш (`X-Cache`) |
| POST, DELETE | `/api/v1/resources`, `/resources/{id}/slots`, `/slots/{id}` | админ с 2FA | |
| POST | `/api/v1/bookings` | пользователь | `Idempotency-Key`; `409 slot_full / slot_in_past / already_booked` |
| GET | `/api/v1/bookings/me` | пользователь | |
| POST | `/api/v1/bookings/{id}/cancel` | владелец или админ | |
| | `/api/v1/admin/*` | админ с 2FA | статистика, пользователи, аудит, подтверждение e-mail, сброс 2FA |
| GET | `/health/live`, `/health/ready` | все | детали — с `METRICS_TOKEN` |
| GET | `/.well-known/jwks.json` | все | публичные ключи |
| GET | `/metrics` | `METRICS_TOKEN` | Prometheus |

Ошибки: `{"detail": "...", "code": "slot_full"}`; клиенту стоит ориентироваться на `code`.
Ошибки валидации (`422 validation_error`) не возвращают присланные значения.

### Коды ошибок

| Код | HTTP | Что значит | Что делать |
|---|---|---|---|
| `invalid_credentials` | 401 | Неверный e-mail или пароль | Проверить; забыли пароль — `POST /api/v1/auth/password/forgot` |
| `invalid_token` | 401 | Токен не принят: истёк (access живёт 15 минут), отозван (выход везде, бан, смена пароля) или чужой | `POST /api/v1/auth/refresh`; не помогло — войти заново (в Swagger — Authorize ещё раз) |
| `invalid_otp` | 401 | Код 2FA неверный или уже использован | Дождаться следующего кода (меняется раз в 30 с); проверить, что время на телефоне точное |
| `too_many_failed_logins` | 429 | Вход заблокирован на 15 минут после неудачных попыток | Подождать или сбросить пароль по почте; админ: `python -m app.cli unlock --email <e-mail>` (на сервере `./server.sh cli unlock --email ...`, локально `docker compose exec api python -m app.cli unlock --email ...`) |
| `rate_limited` | 429 | Слишком много запросов | Повторить через `Retry-After` секунд |
| `account_disabled` | 403 | Аккаунт заблокирован администратором | Разбан: админка → Users |
| `permission_denied` | 403 | Нужна роль администратора | — |
| `mfa_required` | 403 | Действие администратора требует входа с кодом 2FA | Админка, или через API: `/auth/login` → `/auth/login/mfa` |
| `mfa_enrollment_required` | 403 | У администратора не включена 2FA | `POST /api/v1/auth/mfa/setup`, затем `/mfa/enable` |
| `email_not_verified` | 403 | Бронировать можно после подтверждения e-mail | Ссылка из письма; новое письмо — `POST /api/v1/auth/email/resend` |
| `invalid_or_expired_token` | 400 | Ссылка из письма неверная, истекла или уже использована | Запросить новое письмо |
| `weak_password` | 422 | Пароль короче 10 символов, содержит часть e-mail или из списка частых | Другой пароль |
| `email_taken` | 409 | E-mail уже зарегистрирован | Войти или сбросить пароль |
| `email_already_verified`, `mfa_already_enabled` | 409 | Уже сделано | Ничего |
| `slot_full` | 409 | В слоте не осталось мест | Другой слот: `GET /resources/{id}/slots?only_available=true` |
| `already_booked` | 409 | У вас уже есть бронь на этот слот | `GET /api/v1/bookings/me` |
| `slot_in_past` | 409 | Слот уже начался: бронировать и отменять поздно | — |
| `booking_already_cancelled` | 409 | Бронь уже отменена | Ничего |
| `not_found`, `resource_not_found`, `slot_not_found`, `booking_not_found`, `user_not_found` | 404 | Нет такого id; чужая бронь тоже «не найдена» | Проверить id |
| `idempotency_key_reused` | 422 | Тот же `Idempotency-Key` с другим запросом | Новый ключ на каждую новую бронь; тот же — только для повтора того же запроса |
| `resource_name_taken` | 409 | Ресурс с таким названием уже есть | Другое название |
| `slot_overlap` | 409 | Слот пересекается с другим слотом этого ресурса | Сдвинуть время |
| `slot_has_bookings` | 409 | У слота есть активные брони — удалить нельзя | Сначала отменить брони (админка → Bookings) |
| `capacity_below_booked` | 409 | Вместимость меньше числа уже сделанных броней | Увеличить или отменить лишние брони |
| `cannot_modify_self` | 409 | Админ пытается забанить, понизить или удалить себя | Сделать это из-под другого админа |
| `conflict` | 409 | Запрос противоречит текущему состоянию данных | Перечитать данные и повторить |
| `validation_error` | 422 | Поля запроса не прошли проверку; в `detail` — какие | Исправить запрос |
| `body_too_large` | 413 | Тело запроса больше 1 МБ | — |
| `service_busy`, `overloaded`, `db_pool_exhausted`, `query_timeout`, `request_timeout`, `dependency_unavailable` | 503 | Временная перегрузка или недоступны база/Redis | Повторить через `Retry-After`; часто — смотреть алерты ([RUNBOOK](docs/RUNBOOK.md#алерты)) |
| `commit_outcome_unknown` | 503 | Связь с базой оборвалась при записи: неизвестно, сохранилось ли | Повторить с тем же `Idempotency-Key` (бронь не задвоится) или проверить `GET /bookings/me` |
| `internal_error` | 500 | Ошибка в коде | В ответе и заголовке `X-Request-ID` — номер запроса: по нему найти строку в логе (`make logs`, `./server.sh logs api-1`) и событие в Sentry |

С `EMAIL_VERIFICATION_REQUIRED=true` бронировать можно только после подтверждения
e-mail (`403 email_not_verified`). Без `SMTP_HOST` письма не отправляются: вне
продакшена их текст со ссылками пишется в лог.

## Сценарии проверки: `./stand.sh`

Все проверки собраны в одном меню. У каждой есть описание: зачем она, что делает,
какой результат ожидать и куда смотреть. Нужен только Docker.

```bash
./stand.sh               # меню: номер сценария → описание → Enter — запуск
./stand.sh list          # список одной строкой каждый
./stand.sh seed          # сразу запустить сценарий (сначала печатает описание)
./stand.sh help race     # только описание
```

| Сценарий | Что проверяет |
|---|---|
| `up`, `down`, `status`, `logs` | Запуск, остановка, состояние и лог локального стенда |
| `version` | Работает ли стенд на коде из этой папки (после патча или `git pull`) |
| `seed`, `unseed` | Реалистичные данные: 17 ресурсов (коворкинг, клиника, корты, занятия), ~3200 слотов, 150 человек, ~2800 броней; удаление только их |
| `tour` | Маршрут для ручной проверки на сайте, в админке и в Swagger: что открыть, под кем войти, что нажать |
| `smoke`, `smoke-full` | 14 быстрых проверок, включая страницы сайта; плюс лимит подбора пароля и слишком большой запрос |
| `mail` | Подтверждение e-mail и сброс пароля от письма до входа с новым паролем |
| `race` | 50 человек бронируют последнее место одновременно — ровно одна бронь |
| `load` | Нагрузочный тест Locust на 60 секунд |
| `backup` | Дамп, восстановление в отдельную базу, проверка целостности |
| `totp` | Код 2FA админа без приложения |
| `ha-up`, `ha-smoke`, `chaos`, `alerts`, `ha-down` | Стенд отказоустойчивости: отказы API, Redis, реплики, primary и реакция алертов |

Демо-пользователи: `<имя>@demo.example.com`, пароль `demo-password-2026`; любой из них
показывает `./stand.sh tour`. В production загрузка демо-данных запрещена.

## Локальный запуск

Нужен Docker с Compose v2 (Docker Desktop или Docker Engine). Для автотестов —
Python 3.12+. Список всех команд — `make` без аргументов.

### 1. Запустить

```bash
make up                    # PostgreSQL, Redis и API на http://localhost:8000
```

Если порт 8000 занят, задайте другой один раз на сессию терминала — его подхватят
и `docker compose`, и все команды `make`:

```bash
export API_PORT=9000
make up                    # теперь http://localhost:9000; ниже подставляйте свой порт
```

### 2. Где что смотреть

| Что | Где |
|---|---|
| Сайт для клиентов: регистрация, вход, бронь, свои брони, аккаунт и 2FA | http://localhost:8000/ |
| Swagger: все методы API, можно вызывать из браузера | http://localhost:8000/docs |
| Админка: ресурсы, слоты, брони, пользователи, журнал | http://localhost:8000/admin |
| Процесс жив | http://localhost:8000/health/live |
| Готовность: база, реплики, Redis | http://localhost:8000/health/ready |
| Метрики Prometheus | http://localhost:8000/metrics |
| Лог API (JSON, у каждой строки `request_id`) | `make logs` |
| Ссылки из писем: подтверждение e-mail, сброс пароля | `make links` |
| База | `make psql` |
| Redis | `docker compose exec redis redis-cli` |

Почта локально не отправляется: текст писем со ссылками пишется в лог, `make links`
достаёт из него последние ссылки.

### 3. Войти

- **Админ:** `admin@example.com` / `admin-password-123` и код 2FA. Код — `make totp`
  (после `make venv`) или из приложения-аутентификатора, куда вручную добавлен ключ
  `JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP`.
- **Пользователь:** на сайте — **Create account** на http://localhost:8000/ (пароль
  от 10 символов, без части e-mail) или любой демо-пользователь после
  `./stand.sh seed`. Через API: в Swagger `POST /api/v1/auth/register`, затем кнопка
  **Authorize** — e-mail в поле `username` и пароль. Админ через Authorize не войдёт
  (нужна 2FA): админские действия — в админке. На сайт админ входит с кодом 2FA.

### 4. Пройти основной сценарий

Быстрее всего — на демо-данных:

```bash
./stand.sh seed    # 17 ресурсов, ~3200 слотов на 2 недели, 150 пользователей, ~2800 броней
./stand.sh tour    # что открыть, под кем войти и что нажать - с вашим портом и e-mail демо-пользователя
```

Пароль любого демо-пользователя — `demo-password-2026`. Убрать демо-данные —
`./stand.sh unseed` (ваши ресурсы и брони останутся).

Или с нуля, руками:

1. Админка → Resources → Create, затем Slots → Create: даты в будущем, вместимость 2.
2. Сайт http://localhost:8000/: **Create account** → ресурс → день → **Book** →
   **My bookings** → **Cancel booking**. Второй раз то же время забронировать нельзя;
   когда мест нет, у слота надпись **Full** и нет кнопки.
3. Почта: после регистрации `make links` покажет ссылку подтверждения — открыть,
   нажать кнопку; на странице **Account** пропадёт просьба подтвердить e-mail. Сброс
   пароля: **Sign in** → **Forgot your password?** → `make links` → новый пароль.
4. **Account**: смена пароля; **Turn on two-factor authentication** → **Set it up** →
   QR-код в приложение-аутентификатор → код (следующий вход спросит его); выгрузка
   своих данных, **Sign out everywhere**, **Delete my account**.
5. То же через API в Swagger: `GET /api/v1/resources` → `GET /api/v1/resources/{id}/slots`
   → `POST /api/v1/bookings` → `GET /api/v1/bookings/me` → `POST /api/v1/bookings/{id}/cancel`.
6. Админка → Audit log: входы и действия с сайта и из API; Dashboard — сводка.

Чтобы проверить запрет брони без подтверждённого e-mail, добавьте
`EMAIL_VERIFICATION_REQUIRED: "true"` в `environment` сервиса `api` в
`docker-compose.yml` и снова `make up`. Чтобы письма приходили на настоящую почту —
там же `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `MAIL_FROM`.

### 5. Автопроверки

```bash
make smoke-docker   # smoke-проверки стенда из контейнера: локальный Python не нужен
```

С локальным Python 3.12+ (на macOS: `brew install python@3.12`):

```bash
make venv     # один раз: .venv с зависимостями из lock-файла; Python 3.12+ находит сам
make smoke    # smoke-проверки запущенного стенда, пара секунд
make test     # все тесты, кроме HA; база из make up, slots_test создают сами
```

### 6. Остановить

```bash
make stop     # остановить, данные остаются
make down     # остановить и удалить данные
```

### Стенд отказоустойчивости

```bash
make ha-up    # :8080 — 2 API за nginx, PostgreSQL primary + replica, Redis + 3 Sentinel,
              # Prometheus :9090, Alertmanager :9093
make smoke BASE_URL=http://localhost:8080
make chaos    # учения: падение API, Redis master, реплики, primary; можно повторять
make ha-down
```

Во время учений на http://localhost:9090/alerts видно, какие алерты загораются.
Дашборд `deploy/monitoring/grafana-dashboard.json` импортируется в Grafana.

### Разработка из исходников

```bash
cp .env.example .env
make up && make venv
make run      # API из исходников с перезагрузкой на :8001; база и Redis из make up
```

### Если что-то не так

| Симптом | Что делать |
|---|---|
| `port is already allocated` | Порт занят: `export API_PORT=9000`, `make up`. Для 5432 и 6379 — остановить свои PostgreSQL и Redis (или другой проект в Docker: `docker ps`) |
| API `unhealthy`, `dependency failed to start` | `./stand.sh up` печатает лог проверки здоровья и API — причина в последних строках. Часто помогает `make down && make up` (данные стенда удалятся) |
| Сборка: `frontend grpc server closed unexpectedly` | Сбой BuildKit в Docker Desktop: повторить; `./stand.sh` повторяет сам. Не проходит — перезапустить Docker Desktop |
| `pytest not found` | `make smoke-docker` (без Python) или `make venv` |
| `Python 3.12+ not found` | macOS: `brew install python@3.12`, затем снова `make venv` |
| `./stand.sh seed`: `demo data is already loaded` | Уже загружено. Заново: `./stand.sh unseed`, затем `./stand.sh seed` |
| Swagger: `401 invalid_token` | Токен живёт 15 минут: Authorize заново |
| Swagger под админом: `403 mfa_required` | Админские действия — в админке (вход с кодом 2FA) |
| Админка не принимает код 2FA | Код одноразовый и живёт 30 с: дождаться следующего (`make totp` или `./stand.sh totp`) |
| `429 too_many_failed_logins` | Вход заблокирован на 15 минут: подождать или `docker compose exec api python -m app.cli unlock --email <e-mail>` |
| `429 rate_limited` | Сработал лимит запросов, подождать минуту |
| Smoke или race ждут до 30 с перед входом админа | Код 2FA одноразовый: если его только что использовали, берётся следующий |
| `422 weak_password` | Пароль короче 10 символов, содержит часть e-mail или слишком частый |
| `403 email_not_verified` | Включено `EMAIL_VERIFICATION_REQUIRED`: подтвердить e-mail по ссылке из `make links` |
| `409 slot_full`, `already_booked`, `slot_in_past` | Это не сбой, а правила брони: см. [коды ошибок](#коды-ошибок) |
| Сайт: `The form expired. Reload the page and try again.` | Страница была открыта, когда стенд пересоздали, или браузер не принимает cookies: обновить страницу и повторить. Сайту нужны свои cookies (только строго необходимые) |
| Сайт: после входа снова просит войти | Cookies для `localhost` заблокированы в браузере, или стенд пересоздан (`./stand.sh down`): разрешить cookies, войти заново |
| Сайт: время не в вашем часовом поясе | Пояс берётся из браузера через JavaScript; если он выключен — `WEB_TIMEZONE` (по умолчанию UTC) |
| Сайт: `Confirm your e-mail first` | Включено `EMAIL_VERIFICATION_REQUIRED`: ссылка из `make links` или **Account** → отправить ссылку ещё раз |
| `bash: apply-….sh: No such file or directory` | Скрипт патча лежит не в папке проекта, а в «Загрузках»: `bash ~/Downloads/apply-….sh`; найти — `ls ~/Downloads/apply-*`. Файлы проекта при этом не менялись |
| Патч: `Запустите из папки slot-booking` | Перейти в папку проекта (где `pyproject.toml`): `cd ~/slot-booking`, и запустить снова |
| Патч: `Сначала примените патчи …` | Не хватает предыдущих патчей: применить их по порядку или взять полный архив, см. [обновление](#обновление) |
| Патч применён, а ничего не изменилось | `./stand.sh version`: `✖` — стенд работает на старом образе, `make up`. `✔` — обновить страницу в браузере (Cmd+Shift+R) |
| `/` открывает Swagger, а не сайт | Работает версия без сайта: `./stand.sh version`, затем `make up`. Или задано `WEB_ENABLED=false`. Или браузер сам дописал `/docs` из истории — ввести адрес целиком: `http://localhost:<порт>/signin` |
| Код изменён, а стенд старый | `make up` пересобирает образ; проверить — `./stand.sh version` |
| `ha-up`: `container ha-pg-replica-1 is unhealthy` | `./stand.sh ha-down`, затем `./stand.sh ha-up`; `chaos` сам возвращает стенд в исходное состояние |
| `ha-up`: порты 9090 или 9093 заняты | Prometheus или Alertmanager другого проекта: остановить его или его стенд |
| Меню `./stand.sh` не выходит по `q` | Русская раскладка: `й` тоже работает, или `выход` |
| Docker съел диск | `docker system df`; освободить: `docker builder prune -f`, `docker image prune -f` |

Ошибки репетиции и настоящего сервера (`./server.sh`) — в
[docs/SERVER.md](docs/SERVER.md#если-что-то-пошло-не-так).

Секреты для настоящего окружения: `python -m app.cli secret`, `keygen`, `totp-secret`.

## Обновление

Новая версия приходит патчем, через git или полным архивом. После любого способа
нужна пересборка: стенд и сервер работают на образе, собранном из папки, а не на
самих файлах. Данные (база в Docker), `.env` и секреты обновление не трогает.

| Как пришла | Локально | На своём сервере |
|---|---|---|
| Патч `apply-<версия>-fixes-<N>.sh` | `bash ~/Downloads/apply-…sh`, затем `make up` | скопировать патч на сервер, там `bash apply-…sh`, затем `./server.sh update` |
| git | `git pull`, затем `make up` | `./server.sh update --pull` |
| Архив `slot-booking-v<версия>.zip` | распаковать поверх папки, затем `make up` | [SERVER.md, шаг 3](docs/SERVER.md#шаг-3-код-на-сервере), затем `./server.sh update` |

### Патч локально

```bash
cd ~/slot-booking                          # папка проекта: в ней pyproject.toml
ls ~/Downloads/apply-*                     # где лежит скачанный патч и как называется
bash ~/Downloads/apply-1.3.0-fixes-14.sh   # имя — из ls; с пробелом — в кавычках:
                                           #   bash ~/Downloads/"apply-1.3.0-fixes-14 (1).sh"
make up                                    # пересобрать образ и перезапустить
./stand.sh version                         # ✔ стенд работает на коде из этой папки
```

Что делает скрипт патча:
- проверяет, что запущен из папки проекта и что предыдущие патчи уже стоят;
- копирует старые версии файлов во временную папку и печатает её путь
  (`старые версии: …`);
- переписывает изменённые файлы целиком (`пишу …`), удаляет ненужные; остальные
  файлы, `.env` и данные стенда не трогает;
- в конце печатает `готово` и что сделать дальше.

Патчи ставятся по порядку: каждый проверяет, что стоит предыдущий. Пропустили
несколько — примените их по очереди или возьмите полный архив. Что вошло в патч —
первые строки скрипта (`head -12 apply-….sh`) и [CHANGELOG.md](CHANGELOG.md).

| Что поменялось | Что сделать после патча |
|---|---|
| Код, шаблоны, миграции (`app/`, `alembic/`) | `make up`: пересоберёт образ, миграции применятся при старте |
| Зависимости (`requirements*.lock`) | `make up`; для `make test` и `make lint` ещё `make venv` |
| `stand.sh`, `server.sh`, документация, тесты | ничего, работают сразу |

**Проверить, что работает новый код:** `./stand.sh version` (или `make version`)
сравнивает отпечаток кода (`app/`, `alembic/`) в папке и в запущенном контейнере.
`✖ в контейнере другой код` — патч применён, а образ старый: `make up`. На сервере
то же показывает `./server.sh status` в разделе «Версия».

**Отменить патч:** вернуть файлы из папки, которую он напечатал, и пересобрать:

```bash
cp -R /var/folders/…/slot-booking-backup.XXXXXX/. .   # путь из строки «старые версии: …»
make up
```

Файлы, которые патч добавил, останутся; старому коду они не мешают. Временная
папка живёт до перезагрузки или очистки системой, поэтому надёжнее перед патчем
закоммитить проект в git (`git add -A && git commit -m "до патча"`): тогда отмена —
`git stash -u`, вернуть патч обратно — `git stash pop`.

### Архив локально

```bash
unzip -o ~/Downloads/slot-booking-v1.3.0.zip -d /tmp/sb
cp -R /tmp/sb/slot-booking/. ~/slot-booking/   # поверх: .env и данные стенда остаются
rm -rf /tmp/sb
cd ~/slot-booking && make up && ./stand.sh version
```

Папку не переименовывайте и не распаковывайте рядом под другим именем: Docker
привязывает данные стенда к имени папки (`slot-booking`), в новой стенд начнётся с
пустой базы.

### Патч на своём сервере

```bash
scp ~/Downloads/apply-1.3.0-fixes-14.sh deploy@<IP>:/opt/slot-booking/   # со своего компьютера
ssh deploy@<IP>
cd /opt/slot-booking
bash apply-1.3.0-fixes-14.sh
./server.sh update     # сборка, бэкап, миграции, перезапуск по одному, smoke; при ошибке — откат
./server.sh status     # «Версия»: работает код из этой папки
```

Если на сервере git-клон: примените патч у себя, закоммитьте и запушьте, а на сервере —
`./server.sh update --pull`. Репетиция сервера (`slots.localhost`) живёт в той же
папке, что и локальный стенд: патч один, затем `make up` и `./server.sh update`.
Что делать, если обновление не прошло, — [SERVER.md](docs/SERVER.md#обновление-не-прошло).

## Тесты

```bash
make up && make venv
make test       # базу slots_test создают сами; для тестов бэкапа нужны pg_dump и age
make test-ha    # 9 тестов; нужны локальные postgresql (PG_BIN) и redis-server
make lint typecheck
```

| Набор | Что проверяет |
|---|---|
| `test_concurrency.py` | Последнее место, вместимость, двойной клик, массовые отмены и брони |
| `test_idempotency.py` | Повтор с ключом, параллельные повторы, другой запрос с тем же ключом |
| `test_auth.py`, `test_tokens_crypto.py` | Сессии, повторное использование refresh, 2FA, подделка JWT, ротация ключей |
| `test_resilience.py`, `test_ratelimit.py` | Breaker, повторы с дедлайном, прерванный COMMIT, таймауты, перегрузка, лимиты |
| `test_db_hardening.py` | Неизменяемый аудит, права роли приложения из `deploy/sql/least_privilege.sql` |
| `test_admin_api.py`, `test_admin_panel.py` | 2FA, таймаут простоя, CSRF, бан завершает сессии, аудит |
| `test_security_headers.py` | Заголовки, адрес клиента за прокси, закрытые `/metrics` в проде, границы id, 422 без эха значений |
| `test_account.py`, `test_mail.py` | Подтверждение e-mail, сброс и смена пароля, страницы из писем (CSP, XSS, CSRF), экспорт и удаление аккаунта; outbox: повторы, отказы, аренда, два воркера; SMTP на настоящем сервере (aiosmtpd) |
| `test_web.py` | Сайт: регистрация, вход с 2FA, бронь и отмена с защитой от повтора, полный слот, чужие брони, неподтверждённый e-mail, CSRF, подделанная cookie, открытый редирект, CSP, часовые пояса, страницы аккаунта, `WEB_ENABLED=false` |
| `test_passwords.py`, `test_rotation.py` | Ограничение одновременного Argon2; смена `DATA_ENCRYPTION_KEY` и `reencrypt` |
| `test_observability.py`, `test_monitoring.py` | В Sentry не уходят пароли, токены, e-mail, IP; алерты используют существующие метрики, ссылаются на runbook, совпадают с PrometheusRule; promtool |
| `test_demo_data.py` | Демо-данные согласованы со схемой (счётчики мест, уникальность броней), повторяемы, удаляются только свои, в production не грузятся |
| `test_backup.py` | `backup.sh` → `restore.sh` → проверка восстановленной базы; чужой ключ, испорченный файл, S3 |
| `tests/ha/` | Репликация, отставание, проверка реплики под ролью без привилегий, failover, Sentinel, стенд из 2 API |

Смоук-тесты против запущенного сервиса (всё созданное удаляют):

```bash
make smoke BASE_URL=https://<app>.onrender.com ADMIN_EMAIL=... ADMIN_PASSWORD=... ADMIN_TOTP=...
```

## CI/CD

| Workflow | Что делает |
|---|---|
| `ci.yml` | ruff, mypy, import-linter, актуальность lock-файлов; actionlint, kubeconform со схемами CRD, shellcheck, Caddyfile; тесты на Python 3.12 и 3.13; HA-тесты; e2e на образе (смоук, гонка, отказы); стенд в compose с `chaos.sh`; боевой стек сервера целиком (`./server.sh`: HTTPS, смоук, бэкап, проверка восстановления, обновление, откат, восстановление); сборка образа, Trivy, SBOM |
| `security.yml` | pip-audit по lock-файлу, gitleaks по истории, CodeQL, Trivy по конфигурации; еженедельно |
| `cd.yml` | деплой коммита, ожидание его в `/health/live`, смоук-тесты, при провале откат |
| `backup.yml` | ежедневный зашифрованный бэкап в S3, по воскресеньям учебное восстановление с проверкой (включается переменной `BACKUP_ENABLED`) |

### Свой сервер (VPS)

Один сервер с Docker и домен. Caddy получает и продлевает сертификат Let's Encrypt,
два контейнера API обновляются по одному без простоя, бэкапы шифруются и
проверяются восстановлением, алерты приходят на почту или в Telegram:

```bash
./server.sh init --domain slots.example.com --email you@example.com
./server.sh up
./server.sh install-timers
```

Подготовка сервера, регламент и действия при сбоях — [docs/SERVER.md](docs/SERVER.md).
Обновление — `git pull && ./server.sh update` (сам откатывается, если новая версия
не прошла проверки).

### Render

1. **New → Blueprint** с этим репозиторием: API, PostgreSQL и Key Value. Секреты
   `JWT_SIGNING_KEY`, `SESSION_SECRET`, `DATA_ENCRYPTION_KEY`, `METRICS_TOKEN` Render
   сгенерирует сам; `FIRST_ADMIN_EMAIL`, `FIRST_ADMIN_PASSWORD` и `FIRST_ADMIN_TOTP_SECRET`
   введите в панели. Для писем — `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`,
   `MAIL_FROM` (ссылки в письмах ведут на `RENDER_EXTERNAL_URL` или `PUBLIC_URL`).
2. Для `cd.yml`: переменные `DEPLOY_TARGET=render`, `PUBLIC_URL`; секреты
   `RENDER_DEPLOY_HOOK_URL`, `SMOKE_ADMIN_EMAIL`, `SMOKE_ADMIN_PASSWORD`,
   `SMOKE_ADMIN_TOTP_SECRET`, `SMOKE_METRICS_TOKEN`.

На бесплатном плане сервис засыпает после 15 минут без запросов (просыпается около
минуты), бесплатная база удаляется через 30 дней после создания, реплик нет.

### Fly.io и Kubernetes

- Fly.io: `fly.toml`, миграции в `release_command` через прямой адрес базы
  (`MIGRATIONS_DATABASE_URL`), приложение — через PgBouncer.
- Kubernetes: `kubectl apply -f k8s/namespace.yaml`, секреты по образцу
  `k8s/secret.example.yaml`, затем `kubectl apply -k k8s/data` (CloudNativePG, Redis)
  и `kubectl apply -k k8s`. Вход через Gateway API (`k8s/httproute.yaml`).
  Манифесты проверены `make k8s-validate`, на живом кластере не запускались.

Команды, переменные и секреты — [docs/DEPLOY.md](docs/DEPLOY.md).

## Что не сделано

- Письма о бронях (outbox и воркер уже есть, нужны только тексты и события).
- Смена e-mail пользователем (сейчас через администратора).
- Сайт и письма на других языках (сейчас только английский).
- OpenTelemetry-трейсинг.
- Стек сбора логов в репозитории: логи — JSON в stdout, отправка средствами
  платформы (см. [RUNBOOK](docs/RUNBOOK.md#логи)).
- WebAuthn для админов, проверка паролей по базам утечек.
- Подпись образов (cosign) и канареечные релизы.
- Автоматический деплой на свой сервер из CI: сейчас `./server.sh update` запускается
  на сервере вручную.
