# Свой сервер: запуск и эксплуатация

Как запустить сервис в продакшене на одном сервере (VPS) и что делать дальше:
каждый день, при обновлении и когда что-то сломалось. Всё делается одной командой
`./server.sh` из папки проекта; `./server.sh help` — список команд.

- [Что получится](#что-получится)
- [Что нужно](#что-нужно)
- [Репетиция на своём компьютере](#репетиция-на-своём-компьютере)
- [Шаг 1. Подготовка сервера](#шаг-1-подготовка-сервера)
- [Шаг 2. Домен](#шаг-2-домен)
- [Шаг 3. Код на сервере](#шаг-3-код-на-сервере)
- [Шаг 4. Настройки и секреты](#шаг-4-настройки-и-секреты)
- [Шаг 5. Запуск и первый вход](#шаг-5-запуск-и-первый-вход)
- [Шаг 6. Бэкапы](#шаг-6-бэкапы)
- [Шаг 7. Алерты и мониторинг](#шаг-7-алерты-и-мониторинг)
- [Что когда делать](#что-когда-делать)
- [Если что-то пошло не так](#если-что-то-пошло-не-так)
- [Где что лежит](#где-что-лежит)
- [Как это защищено](#как-это-защищено)

## Что получится

```
Интернет ──► Caddy :80/:443 ──► api-1 ─┐
             HTTPS, Let's Encrypt       ├──► PostgreSQL 16
             (сертификат продлевает     │    (роль API — только чтение и запись строк)
             сам)                ──► api-2 ─┴──► Redis (кеш, лимиты)

Ночью: зашифрованный бэкап ─► deploy/server/backups/ (+ S3)
Раз в неделю: бэкап восстанавливается в отдельную базу и проверяется
Мониторинг (только для вас, через SSH): Prometheus, Alertmanager, Grafana
```

- Наружу открыты только 80 и 443. База, Redis и мониторинг снаружи недоступны.
- Два контейнера API: обновление перезапускает их по одному, сайт не прерывается.
  Если новая версия не прошла проверки, прежняя возвращается сама.
- Пароли и ключи — файлы в `deploy/server/secrets/`, их создаёт `./server.sh init`.
  В переменных окружения и в git их нет.
- Алерты приходят на почту или в Telegram: сервис недоступен, ошибки, бэкап не
  сделан, кончается диск.

## Что нужно

| Что | Минимум | Зачем |
|---|---|---|
| Сервер (VPS) | Ubuntu 24.04 / 22.04 или Debian 12; 2 vCPU, **4 ГБ** памяти (2 ГБ — без мониторинга), 40 ГБ SSD | Всё работает на нём в Docker |
| Домен | A-запись на IP сервера | HTTPS-сертификат выдаётся на домен |
| SMTP | Любой почтовый сервис (Postmark, Mailgun, SES, почта на своём домене) | Сброс пароля, подтверждение e-mail, алерты на почту |
| S3-хранилище | По желанию, но очень желательно: Backblaze B2, Cloudflare R2, AWS S3 и др. | Копии бэкапов вне сервера: диск может умереть вместе с бэкапами на нём |
| Telegram-бот | По желанию | Алерты в Telegram |

## Репетиция на своём компьютере

Необязательно, но за 15 минут вы пройдёте весь путь без сервера и домена: те же
команды, только домен `slots.localhost`, а сертификат выдаёт сам Caddy. Нужен
Docker Desktop (macOS, Windows/WSL) или Docker Engine (Linux).

```bash
./server.sh init --domain slots.localhost --email admin@example.com
./server.sh up              # первая сборка образа — несколько минут
./server.sh admin           # e-mail, пароль и 2FA для входа в админку
./server.sh smoke           # 14 проверок через HTTPS
./server.sh backup
./server.sh restore-check
./server.sh update          # «новая версия»: сборка, бэкап, по одному, проверка
./server.sh rollback        # вернуть предыдущую
./server.sh status
```

Откройте https://slots.localhost в Chrome или Firefox (Safari — после строки
`127.0.0.1 slots.localhost` в `/etc/hosts`). Браузер предупредит о сертификате — для
репетиции это нормально. Мониторинг на репетиции открывается без SSH:
`./server.sh monitoring` покажет адреса и пароль Grafana.

Если на компьютере уже заняты нужные порты (их держит другой проект или
программа), `up` до запуска покажет какие и кем и предложит свободные — ответьте
Enter, и он запишет их в `deploy/server/.env`. Проверить заранее —
`./server.sh doctor`. Порты: `HTTP_PORT` (80), `HTTPS_PORT` (443), `GRAFANA_PORT`
(3000), `PROMETHEUS_PORT` (9090), `ALERTMANAGER_PORT` (9093). На настоящем сервере
80 и 443 заменить нельзя — их нужно освободить.

Репетиция не мешает локальному стенду (`./stand.sh`): это отдельный проект Docker
со своей базой. Мешает только стенд отказоустойчивости — он занимает порты 9090 и
9093, остановите его: `./stand.sh ha-down`.

Убрать всё после репетиции: `./server.sh destroy`, затем
`rm -rf deploy/server/.env deploy/server/secrets deploy/server/state deploy/server/backups`.

## Шаг 1. Подготовка сервера

Один раз. Команды для Ubuntu; на Debian замените `ubuntu` на `debian` в адресе
репозитория Docker.

**1.1. Пользователь вместо root.** Войдите по SSH под root и создайте пользователя:

```bash
adduser deploy
usermod -aG sudo deploy
rsync --archive --chown=deploy:deploy ~/.ssh /home/deploy   # ваш SSH-ключ
```

Дальше всё — под `deploy` (`ssh deploy@<IP>`). Когда вход по ключу работает,
отключите вход по паролю: в `/etc/ssh/sshd_config.d/10-hardening.conf` строки
`PasswordAuthentication no` и `PermitRootLogin no`, затем `sudo systemctl reload ssh`.

**1.2. Обновления и файрвол.**

```bash
sudo apt update && sudo apt -y upgrade
sudo apt -y install unattended-upgrades git curl unzip
sudo dpkg-reconfigure -plow unattended-upgrades       # автоматические обновления безопасности
sudo ufw allow OpenSSH && sudo ufw allow 80/tcp && sudo ufw allow 443/tcp && sudo ufw allow 443/udp
sudo ufw enable
```

Если у хостера есть свой файрвол (security group), откройте в нём те же порты.

**1.3. Swap** — страховка от нехватки памяти на 2–4 ГБ:

```bash
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

**1.4. Docker** из официального репозитория:

```bash
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt update
sudo apt -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker deploy
```

Выйдите из SSH и войдите снова, чтобы группа `docker` подействовала. Проверка:
`docker compose version` — 2.20 или новее.

## Шаг 2. Домен

У регистратора домена создайте A-запись: `slots.example.com` → IP сервера (и AAAA,
если у сервера есть IPv6). Проверка с любого компьютера:

```bash
dig +short slots.example.com      # должен вернуть IP сервера
```

Записи расходятся от минут до пары часов. Пока домен не указывает на сервер,
Let's Encrypt не выдаст сертификат.

## Шаг 3. Код на сервере

```bash
sudo mkdir -p /opt/slot-booking && sudo chown deploy: /opt/slot-booking
```

**Вариант А — git** (удобно обновлять). Для приватного репозитория — ключ только на
чтение:

```bash
ssh-keygen -t ed25519 -N "" -f ~/.ssh/slot_booking_deploy
cat ~/.ssh/slot_booking_deploy.pub
# GitHub -> репозиторий -> Settings -> Deploy keys -> Add deploy key (без write access)
printf 'Host github.com\n  IdentityFile ~/.ssh/slot_booking_deploy\n' >> ~/.ssh/config
git clone git@github.com:<you>/slot-booking.git /opt/slot-booking
```

**Вариант Б — архив** с вашего компьютера:

```bash
scp slot-booking-v1.3.0.zip deploy@<IP>:~                         # на своём компьютере
ssh deploy@<IP> 'unzip -o ~/slot-booking-v1.3.0.zip -d /tmp/sb && cp -a /tmp/sb/slot-booking/. /opt/slot-booking/ && rm -rf /tmp/sb'
```

Настройки, секреты и бэкапы в архив не входят, поэтому распаковка новой версии
поверх их не трогает.

## Шаг 4. Настройки и секреты

```bash
cd /opt/slot-booking
./server.sh init --domain slots.example.com --email you@example.com
```

`init` создаёт:
- `deploy/server/.env` — настройки (домен, порты, почта, алерты, бэкапы);
- `deploy/server/secrets/` — случайные ключи и пароли: подписи токенов, шифрования
  данных, базы, Redis, пароль и 2FA-секрет администратора, пароль Grafana;
- ключ шифрования бэкапов (age): публичный — в `.env`, закрытый — в
  `secrets/backup/age_identity`.

Повторный `init` ничего не перезаписывает, только добавляет недостающее.

**Сразу сохраните копию секретов у себя.** Без `data_encryption_key` не прочитать
2FA-секреты, без закрытого ключа age — бэкапы:

```bash
./server.sh export-secrets           # спросит пароль для архива; запишите его в менеджер паролей
# на своём компьютере:
scp deploy@<IP>:/opt/slot-booking/slot-booking-secrets-*.tar.age .
ssh deploy@<IP> 'rm /opt/slot-booking/slot-booking-secrets-*.tar.age'
```

Повторяйте после каждой смены секретов (`secret set`, `secret rotate`).

**Почта.** В `deploy/server/.env` раскомментируйте и заполните блок SMTP, затем:

```bash
./server.sh secret set smtp_password      # значение вводится скрыто
```

Без SMTP сервис работает, но пользователи не смогут сбросить забытый пароль.

**Sentry** (по желанию): `./server.sh secret set sentry_dsn`.

Любые другие настройки API из `.env.example` в корне проекта (например,
`DOCS_ENABLED=false`, лимиты) можно дописать в `deploy/server/.env`.

## Шаг 5. Запуск и первый вход

```bash
./server.sh doctor       # Docker, память, диск, DNS домена, занятые порты
./server.sh up
```

`up` собирает образ API (первый раз несколько минут), поднимает базу, миграции,
два контейнера API, Caddy и мониторинг, получает сертификат и проверяет сайт по
HTTPS. В конце печатает адреса.

```bash
./server.sh admin        # адрес админки, e-mail, пароль, 2FA-секрет и текущий код
./server.sh smoke        # 14 проверок через HTTPS; созданные ими данные удаляются
```

Сайт для клиентов — `https://<домен>/`: регистрация, вход, брони, аккаунт и 2FA.
Ссылки из писем (подтверждение e-mail, сброс пароля) ведут туда же, поэтому почту
стоит настроить до того, как давать адрес людям. Название в шапке и часовой пояс по
умолчанию — `WEB_TITLE` и `WEB_TIMEZONE` в `.env`; только API без сайта —
`WEB_ENABLED=false`. После правки `.env` — `./server.sh up`.

Первый вход в `https://<домен>/admin`: e-mail и пароль из `./server.sh admin`, код —
из приложения-аутентификатора. Добавьте туда 2FA-секрет вручную (Google
Authenticator, Aegis, 1Password, Bitwarden: «ввести ключ», тип TOTP) или откройте
напечатанную ссылку `otpauth://` на телефоне. Код без телефона:
`./server.sh totp`.

## Шаг 6. Бэкапы

```bash
./server.sh backup             # бэкап сейчас -> deploy/server/backups/
./server.sh restore-check      # восстановить в отдельную базу и проверить; рабочую не трогает
./server.sh install-timers     # каждую ночь бэкап; раз в неделю проверка; раз в месяц чистка аудита
```

Бэкап — `pg_dump`, зашифрованный ключом age на лету: на диске нет незашифрованных
данных. Локальные копии старше `BACKUP_KEEP_DAYS` (14 дней) удаляются, три
последних остаются всегда.

**Копии вне сервера.** Создайте бакет и ключ доступа у S3-провайдера, затем в `.env`:

```
BACKUP_S3_URI=s3://my-bucket/slot-booking
AWS_REGION=eu-central-1
# для не-AWS (R2, B2, MinIO...):
AWS_ENDPOINT_URL=https://<account>.r2.cloudflarestorage.com
```

```bash
./server.sh secret set aws_access_key_id
./server.sh secret set aws_secret_access_key
./server.sh backup && ./server.sh backups --from-s3
```

Срок хранения в бакете задайте правилом жизненного цикла (lifecycle) у провайдера,
например 30 дней. Ключу сервера лучше дать права на запись и чтение, но не на
удаление: тогда взломщик сервера не сотрёт бэкапы.

Журнал ночных задач: `journalctl -u slot-booking-nightly --since yesterday`.

## Шаг 7. Алерты и мониторинг

Пока получатель не задан, алерты видны только в Prometheus. В `.env`:

```
ALERT_EMAIL=you@example.com        # нужен блок SMTP выше
TELEGRAM_CHAT_ID=123456789         # и/или Telegram
```

Telegram: бот создаётся у @BotFather (он выдаст токен). Напишите своему боту
любое сообщение и откройте `https://api.telegram.org/bot<токен>/getUpdates` —
`"chat":{"id":...}` и есть `TELEGRAM_CHAT_ID` (для группы он отрицательный).

```bash
./server.sh secret set telegram_bot_token
./server.sh up                     # пересоберёт настройки Alertmanager и перезапустит его
```

Проверить, что алерты доходят: `docker compose -p slot-booking-server -f deploy/server/compose.yml stop api-2`,
через 3–4 минуты придёт `SlotBookingApiDown`; затем `./server.sh up` — придёт
«resolved».

Графики и алерты — только через SSH-туннель, снаружи их не видно:

```bash
./server.sh monitoring             # точная команда ssh -L и пароль Grafana
```

Что означает каждый алерт и что делать — [RUNBOOK.md](RUNBOOK.md#алерты).

## Что когда делать

| Когда | Что | Команда |
|---|---|---|
| Каждый день, 1 минута | Контейнеры, версия, сайт, база, бэкапы, диск, алерты | `./server.sh status` |
| Вышла новая версия кода | Сборка, бэкап, миграции, перезапуск по одному, проверка; при ошибке — откат | `git pull`, патч (`bash apply-….sh`) или архив, затем `./server.sh update`; подробно — [README: обновление](../README.md#обновление) |
| После обновления что-то не так | Вернуть предыдущую версию | `./server.sh rollback` |
| Изменили `deploy/server/.env` | Применить | `./server.sh up` |
| Изменили секрет | Применить | `./server.sh restart api` (что ещё — подскажет `secret set`) |
| Каждую ночь, само | Бэкап, раз в неделю проверка восстановления, раз в месяц чистка аудита | таймер (`install-timers`); вручную — `./server.sh nightly` |
| Раз в неделю | Есть ли бэкапы и в S3 | `./server.sh status`, `./server.sh backups --from-s3` |
| Раз в месяц | Обновления безопасности PostgreSQL, Redis, Caddy, мониторинга (перерыв на секунды — в тихое время) | `./server.sh pull` |
| Раз в месяц | Обновления системы; перезагрузка, если просит | `sudo apt update && sudo apt -y upgrade`; `[ -f /var/run/reboot-required ] && sudo reboot` — после перезагрузки всё поднимается само |
| Раз в квартал | Учение: восстановить бэкап из S3 на репетиции (на ноутбуке), как при гибели сервера | см. «Сервер умер» ниже |
| После смены секретов | Свежая копия секретов у себя | `./server.sh export-secrets` |
| Пришёл алерт | Раздел алерта в runbook | [RUNBOOK.md](RUNBOOK.md#алерты) |

## Если что-то пошло не так

Сначала всегда `./server.sh status`: он показывает, какой контейнер не работает,
что с базой и Redis и какие алерты горят. Логи — `./server.sh logs <сервис>`
(`api-1`, `api-2`, `caddy`, `db`, `redis`, `migrate`), больше строк:
`TAIL=1000 ./server.sh logs api-1`.

### Сайт не открывается

1. `./server.sh status` — все ли контейнеры `Up (healthy)`.
2. Контейнер перезапускается по кругу → `./server.sh logs <сервис>`, ошибка в
   последних строках. После правки `.env` или секрета — `./server.sh up`.
3. Всё работает, но снаружи не открывается: файрвол сервера (`sudo ufw status`) и
   файрвол хостера — открыты ли 80 и 443; указывает ли домен на этот IP
   (`dig +short <домен>`).
4. Сервер перезагрузился — контейнеры поднимаются сами; если нет:
   `./server.sh up`.

### Сертификат не выдаётся

`./server.sh logs caddy` — Caddy пишет причину. Почти всегда это DNS (домен
указывает не сюда или запись ещё не разошлась) либо закрытый порт 80: Let's Encrypt
проверяет домен через него. После исправления Caddy повторит сам. Let's Encrypt
ограничивает число неудачных попыток в час — не перезапускайте Caddy по кругу.

### Обновление не прошло

`./server.sh update` сам вернул прежнюю версию и написал причину. Сайт при этом
работал. Дальше:
- ошибка сборки или миграции — ничего не изменилось, чините код;
- новая версия не стала healthy или не прошла smoke — смотрите
  `./server.sh logs api-1`; новые миграции остались в базе, прежний код с ними
  работает (миграции только добавляют). Если всё же что-то сломалось — бэкап перед
  обновлением назван в выводе: `./server.sh restore <имя>`.

### После обновления ошибки или медленно

```bash
./server.sh rollback          # прежняя версия за минуту, без простоя
```

Повторный `rollback` вернёт новую. Схема базы при откате не меняется. Дальше
разбирайтесь по Sentry и логам; действия по алертам — в [RUNBOOK.md](RUNBOOK.md).

### Кончается место на диске

Алерт `SlotBookingDiskSpaceLow`. Что занято: `df -h /`,
`docker system df`, `du -sh /opt/slot-booking/deploy/server/backups`.
Безопасно освободить:

```bash
docker builder prune -f          # кеш сборки образов - обычно самое большое
docker image prune -f            # образы без тегов
./server.sh drop-database        # прежние базы после restore: список, затем удалить ненужные
```

Не запускайте `docker image prune -a`: он удалит и предыдущую версию API, к которой
возвращает `rollback`. `update` сам хранит пять последних сборок.

Уменьшите `BACKUP_KEEP_DAYS`, если включён S3. Логи контейнеров ограничены
(5 × 10 МБ на контейнер). Если база растёт сама — разбор в RUNBOOK.

### Удалили данные по ошибке, база повреждена

```bash
./server.sh backups                   # список; бэкап делается каждую ночь и перед каждым update
./server.sh restore latest            # или имя нужного бэкапа
```

`restore` сначала делает страховочный бэкап текущей базы, восстанавливает бэкап в
отдельную базу и проверяет его — только потом на 1–2 минуты останавливает API и
подменяет базу. Прежняя база остаётся как `slots_before_restore_<время>`: если
нужно что-то из неё достать, `./server.sh psql` и `\c slots_before_restore_...`.
Удалить, когда не нужна: `./server.sh drop-database <имя>`.

Всё, что записано после момента бэкапа, пропадёт; сообщите пользователям.

### Сервер умер

Новый сервер, шаги 1–3, затем вместо `init`:

```bash
scp slot-booking-secrets-*.tar.age deploy@<новый IP>:/opt/slot-booking/     # с вашего компьютера
cd /opt/slot-booking
./server.sh import-secrets slot-booking-secrets-*.tar.age   # пароль от архива
./server.sh up                        # пустая база
./server.sh restore latest --from-s3 --no-safety-backup
```

Перенесите A-запись домена на новый IP; сертификат выпустится сам. Без копии
секретов данные из бэкапа не расшифровать — поэтому `export-secrets` обязателен.

### Утёк секрет

```bash
./server.sh secret rotate <имя>       # новый случайный и сразу применяется
./server.sh export-secrets            # свежая копия у себя
```

| Имя | Что почувствуют пользователи |
|---|---|
| `jwt_signing_key` | Ничего: приложения сами обновят токен (refresh-токены не зависят от ключа) |
| `session_secret` | Администраторы заново входят в `/admin` |
| `data_encryption_key` | Ничего: 2FA-секреты перешифровываются новым ключом |
| `db_passwords` | Ничего; возможны единичные ошибки во время перезапуска |
| `redis_password` | Несколько секунд без кеша |
| `metrics_token` | Ничего |
| `first_admin_password`, `first_admin_totp_secret` | Новый пароль или 2FA администратора — в выводе и в `./server.sh admin` |

SMTP-пароль, DSN Sentry, токен Telegram, ключи S3: выпустите новые у провайдера,
`./server.sh secret set <имя>`, затем отзовите старые.

### Пароль или 2FA администратора

`./server.sh admin` покажет текущие. Сменить: `./server.sh secret rotate
first_admin_password` (или `first_admin_totp_secret`). Они применяются при каждом
запуске API. Пользователь заблокирован после неверных паролей:
`./server.sh cli unlock --email user@example.com`.

### Письма не приходят

`./server.sh logs api-1 | grep -i mail` — ошибки SMTP. Проверьте `SMTP_*` в `.env` и
`./server.sh secret set smtp_password`, затем `./server.sh restart api`. Письма не
теряются: они ждут в очереди (outbox) и уйдут после исправления. Подробно —
[RUNBOOK.md](RUNBOOK.md#slotbookingemailfailures).

### Ничего не помогло

`./server.sh rollback` — если проблема началась с обновления. Иначе
`./server.sh restart api`, затем `./server.sh up`. Сохраните вывод
`./server.sh status` и `./server.sh logs api-1` до перезапусков — по ним потом
искать причину.

## Где что лежит

| Путь | Что | В git |
|---|---|---|
| `server.sh` | Все команды | да |
| `deploy/server/compose.yml` | Состав стека | да |
| `deploy/server/Caddyfile` | HTTPS и прокси | да |
| `deploy/server/env.example` | Образец настроек с пояснениями | да |
| `deploy/server/.env` | Ваши настройки | **нет** |
| `deploy/server/secrets/` | Ключи и пароли | **нет** — копия через `export-secrets` |
| `deploy/server/backups/` | Зашифрованные бэкапы | **нет** |
| `deploy/server/state/` | Время последнего бэкапа, история обновлений (`releases.log`), настройки Alertmanager | **нет** |
| Тома Docker `slot-booking-server_*` | База, сертификаты, данные мониторинга | — |

## Как это защищено

- Наружу — только Caddy на 80 и 443; HTTP перенаправляется на HTTPS. `/metrics`
  снаружи не отдаётся. Prometheus, Alertmanager и Grafana слушают только
  `127.0.0.1` сервера. Docker открывает порты в обход ufw, поэтому остальные порты
  в `compose.yml` и не публикуются.
- Caddy заменяет `X-Forwarded-For` настоящим адресом клиента: подделать IP для
  лимитов нельзя.
- API работает с `ENVIRONMENT=production`: без сильных случайных секретов он не
  запустится. Контейнеры API — только чтение файловой системы, без root и без
  Linux capabilities.
- Секреты — файлы в `secrets/`, куда может войти только владелец; в контейнеры они
  попадают только для чтения. Роль API в базе не может менять схему и журнал аудита;
  миграции идут от отдельной роли-владельца.
- Бэкапы шифруются ключом age до записи на диск; закрытый ключ нужен только для
  восстановления.
- Логи контейнеров ограничены по размеру; журнал аудита (в нём IP) чистится по
  `AUDIT_RETENTION_DAYS`.

Подробнее о модели угроз — [SECURITY.md](../SECURITY.md).
