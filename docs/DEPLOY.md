# Платформы и автоматизация

Дополняет README: точные команды для Fly.io и Kubernetes, переменные и секреты
GitHub Actions, настройки смоук-тестов. Свой сервер — [SERVER.md](SERVER.md).

Секретные значения создаёт `python -m app.cli secret`, секрет 2FA —
`python -m app.cli totp-secret`.

## GitHub Actions: деплой (`cd.yml`)

Запускается после успешного CI на `main`. Пока переменная `DEPLOY_TARGET` не
задана, ничего не делает. Настройки: *Settings → Secrets and variables → Actions*.

| Для чего | Переменные | Секреты |
|---|---|---|
| Всегда | `DEPLOY_TARGET` (`render`, `fly` или `k8s`), `PUBLIC_URL` | `SMOKE_ADMIN_EMAIL`, `SMOKE_ADMIN_PASSWORD`, `SMOKE_ADMIN_TOTP_SECRET`, `SMOKE_METRICS_TOKEN` |
| Render | — | `RENDER_DEPLOY_HOOK_URL` |
| Fly.io | `FLY_APP_NAME` | `FLY_API_TOKEN` |
| Kubernetes | `K8S_NAMESPACE` | `KUBE_CONFIG` (в base64) |

## GitHub Actions: бэкапы (`backup.yml`)

Включается переменной `BACKUP_ENABLED=true`. Остальное — в окружении `production`:

| Вид | Имя | Значение |
|---|---|---|
| Секрет | `BACKUP_DATABASE_URL` | Роль-владелец, `sslmode=require` |
| Секрет | `BACKUP_AGE_IDENTITY` | Приватный ключ age, нужен только учебному восстановлению |
| Секрет | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Доступ к хранилищу |
| Переменная | `BACKUP_AGE_RECIPIENTS` | Публичные ключи age |
| Переменная | `BACKUP_S3_URI` | `s3://bucket/prefix` |
| Переменная | `AWS_DEFAULT_REGION` | Регион |
| Переменная | `AWS_ENDPOINT_URL` | Только для R2, B2, MinIO |

Те же скрипты вручную: `scripts/backup.sh` берёт `BACKUP_DATABASE_URL`,
`AGE_RECIPIENTS` и `BACKUP_S3_URI` (без него пишет в `BACKUP_DIR`, по умолчанию
`./backups`). `scripts/restore.sh [имя]` берёт `RESTORE_DATABASE_URL` (пустая база)
и `AGE_IDENTITY_FILE`; `RESTORE_SKIP_VERIFY=1` пропускает проверку.

## Fly.io

```bash
fly launch --no-deploy --copy-config      # затем задать уникальное имя app
fly mpg create && fly mpg attach <cluster-id>
fly secrets set MIGRATIONS_DATABASE_URL=<прямой адрес базы, вкладка Connect>
fly redis create
fly secrets set REDIS_URL=redis://... \
    JWT_SIGNING_KEY=$(python -m app.cli secret) \
    SESSION_SECRET=$(python -m app.cli secret) \
    DATA_ENCRYPTION_KEY=$(python -m app.cli secret) \
    METRICS_TOKEN=$(python -m app.cli secret) \
    FIRST_ADMIN_EMAIL=admin@example.com FIRST_ADMIN_PASSWORD=... \
    FIRST_ADMIN_TOTP_SECRET=$(python -m app.cli totp-secret)
fly secrets set PUBLIC_URL=https://<app>.fly.dev SMTP_HOST=... SMTP_USERNAME=... \
    SMTP_PASSWORD=... MAIL_FROM="Slot Booking <no-reply@your-domain>"
fly deploy
```

`fly mpg attach` задаёт `DATABASE_URL` с адресом PgBouncer, поэтому миграциям нужен
отдельный прямой адрес. `SENTRY_DSN` — по желанию.

## Kubernetes

Нужны оператор CloudNativePG с плагином Barman Cloud и контроллер Gateway API.

```bash
kubectl apply -f k8s/namespace.yaml
kubectl -n slot-booking create secret generic slot-booking-secrets \
    --from-literal=JWT_SIGNING_KEY="$(python -m app.cli secret)" \
    --from-literal=SESSION_SECRET="$(python -m app.cli secret)" \
    --from-literal=DATA_ENCRYPTION_KEY="$(python -m app.cli secret)" \
    --from-literal=METRICS_TOKEN="$(python -m app.cli secret)" \
    --from-literal=FIRST_ADMIN_PASSWORD='...' \
    --from-literal=FIRST_ADMIN_TOTP_SECRET="$(python -m app.cli totp-secret)" \
    --from-literal=SMTP_PASSWORD='...'
kubectl apply -k k8s/data        # PostgreSQL и Redis
kubectl apply -k k8s             # API
kubectl apply -k k8s/monitoring  # нужны CRD Prometheus Operator
```

Остальные секреты перечислены в `k8s/secret.example.yaml`. API читает их как файлы
из `/run/secrets`, а не из переменных окружения. Под свой кластер поправьте
`parentRefs` в `k8s/httproute.yaml` и имена пространств в `k8s/networkpolicy.yaml`.

`k8s/monitoring/prometheusrule.yaml` создаётся из `deploy/monitoring/alerts.yml`:
после правки алертов запустите `python scripts/sync_prometheus_rule.py`.

### Учебное восстановление CNPG

Раз в месяц и после изменений в бэкапах:

```bash
kubectl -n slot-booking apply -f k8s/data/restore-drill.yaml
kubectl -n slot-booking wait cluster/slots-pg-restore-drill \
    --for=condition=Ready --timeout=30m
kubectl -n slot-booking port-forward svc/slots-pg-restore-drill-rw 15432:5432 &
python scripts/verify_restore.py "postgresql://slots_owner:...@localhost:15432/slots"
kubectl -n slot-booking delete -f k8s/data/restore-drill.yaml
```

Для восстановления на момент времени раскомментируйте `recoveryTarget`. Секцию
`plugins` в учебный кластер не добавляйте: он не должен писать WAL в боевое хранилище.

## Смоук-тесты

```bash
SMOKE_BASE_URL=https://<app> SMOKE_ADMIN_EMAIL=... SMOKE_ADMIN_PASSWORD=... \
SMOKE_ADMIN_TOTP_SECRET=... pytest smoke -v
```

| Переменная | Что меняет |
|---|---|
| `SMOKE_ADMIN_*` | Без них идут только анонимные и пользовательские проверки |
| `SMOKE_EXPECTED_COMMIT` | Сначала ждать, пока `/health/live` покажет этот коммит |
| `SMOKE_CA_BUNDLE` | Дополнительный CA, например для репетиции на `*.localhost` |
| `SMOKE_DESTRUCTIVE=1` | Включает проверку лимитов: адрес на минуту блокируется на входе |

## Проверка конфигурации мониторинга

```bash
promtool check rules deploy/monitoring/alerts.yml
promtool test rules deploy/monitoring/alerts.test.yml
promtool test rules deploy/server/alerts-server.test.yml
amtool check-config deploy/monitoring/alertmanager.yml
```
