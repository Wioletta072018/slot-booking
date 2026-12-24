.PHONY: help stand venv install lock up down stop logs links totp version psql seed unseed ha-up ha-down chaos migrate run \
	lint format typecheck test test-ha cov smoke smoke-docker race-demo k8s-validate
.DEFAULT_GOAL := help

API_PORT ?= 8000
export API_PORT
BASE_URL ?= http://localhost:$(API_PORT)
ADMIN_EMAIL ?= admin@example.com
ADMIN_PASSWORD ?= admin-password-123
ADMIN_TOTP ?= JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP
# The first of these that is Python 3.12+ (macOS ships an older python3).
PYTHON ?= $(firstword $(foreach p,python3.14 python3.13 python3.12 python3,$(shell \
	$(p) -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1 && echo $(p))))
# Tools from .venv (make venv) when it exists, otherwise from PATH.
BIN := $(if $(wildcard .venv/bin/python),.venv/bin/,)
CRD_SCHEMAS = https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json

help:  ## this list
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-12s %s\n", $$1, $$2}'

stand:  ## menu of check scenarios with descriptions (same as ./stand.sh)
	@./stand.sh

venv:  ## .venv with the pinned dev dependencies (finds Python 3.12+ itself)
	@test -n "$(PYTHON)" || { \
		echo "Python 3.12+ not found. macOS: brew install python@3.12, then make venv again."; \
		echo "Smoke tests also run without a local Python: make smoke-docker"; exit 1; }
	@$(PYTHON) -c 'import sys; sys.exit(sys.version_info < (3, 12))' || \
		{ echo "$(PYTHON) is older than 3.12: make venv PYTHON=python3.12"; exit 1; }
	$(PYTHON) -m venv .venv
	.venv/bin/pip install -q --upgrade pip
	.venv/bin/pip install -q --require-hashes --no-deps -r requirements-dev.lock
	.venv/bin/pip install -q --no-deps -e .
	@echo "ready: make smoke / make test use .venv without activating it"

install:  ## dev install from the hash-pinned lockfile
	pip install --require-hashes --no-deps -r requirements-dev.lock
	pip install --no-deps -e .

lock:  ## regenerate lockfiles after editing dependencies in pyproject.toml
	uv pip compile pyproject.toml --generate-hashes --universal --python-version 3.12 -o requirements.lock
	uv pip compile pyproject.toml --extra dev --generate-hashes --universal --python-version 3.12 -o requirements-dev.lock

up:  ## postgres + redis + api in docker on API_PORT (default 8000)
	docker compose up --build -d --wait
	@echo "Site     $(BASE_URL)/"
	@echo "Admin    $(BASE_URL)/admin   ($(ADMIN_EMAIL) / $(ADMIN_PASSWORD), code: make totp)"
	@echo "Swagger  $(BASE_URL)/docs"

stop:  ## stop the local stack, keep its data
	docker compose stop

down:  ## stop the local stack and delete its data
	docker compose down -v

logs:  ## follow the API log
	docker compose logs -f api

links:  ## links from e-mails (confirmation, password reset) - SMTP is off locally
	@out=$$(docker compose logs api | grep -o 'http://localhost:$(API_PORT)/account/[^ "\\]*'); \
		if [ -n "$$out" ]; then echo "$$out" | tail -n 5; else echo "no e-mail links yet"; fi

version:  ## is the local stand running the code in this folder (after a patch or git pull)
	@./stand.sh version

totp:  ## current 2FA code of the local admin
	@docker compose exec -T api python -m app.cli totp-now --secret $(ADMIN_TOTP) 2>/dev/null \
		|| $(BIN)python -c "import pyotp; print(pyotp.TOTP('$(ADMIN_TOTP)').now())" 2>/dev/null \
		|| echo "start the stack (make up) or add $(ADMIN_TOTP) to an authenticator app"

seed:  ## realistic demo data in the local stack (DEMO_USERS, DEMO_DAYS)
	docker compose exec -T api python -m app.cli seed-demo \
		--users $${DEMO_USERS:-150} --days $${DEMO_DAYS:-14}

unseed:  ## remove the demo data again (other data stays)
	docker compose exec -T api python -m app.cli seed-demo --remove

psql:  ## psql in the local database
	docker compose exec db psql -U postgres slots

ha-up:  ## HA stand on :8080: 2 API + nginx, Postgres primary+replica, Redis+Sentinels, Prometheus :9090
	docker compose -f deploy/ha/compose.yml --profile monitoring up --build -d --wait

ha-down:  ## stop the HA stand and delete its data
	docker compose -f deploy/ha/compose.yml --profile monitoring down -v

chaos:  ## failure drills against the HA stand
	./deploy/ha/chaos.sh

migrate:
	$(BIN)alembic upgrade head

run:  ## API from source with reload on :8001 (database and Redis from make up)
	PUBLIC_URL=http://localhost:8001 $(BIN)uvicorn app.main:app --reload --port 8001

lint:
	$(BIN)ruff check .
	$(BIN)ruff format --check .
	$(BIN)lint-imports

format:
	$(BIN)ruff check --fix .
	$(BIN)ruff format .

typecheck:
	$(BIN)mypy

test:  ## all tests except HA; needs PostgreSQL on 5432 (make up), creates slots_test itself
	$(BIN)pytest -m "not ha"

test-ha:  ## real replication / failover / Sentinel from local binaries (no Docker)
	$(BIN)pytest -m ha tests/ha -v

cov:
	$(BIN)pytest --cov --cov-report=term-missing --cov-report=html

smoke:  ## smoke tests against a running instance (default: the local stack)
	@test -n "$(BIN)" || command -v pytest >/dev/null || \
		{ echo "pytest not found: make venv, or without a local Python: make smoke-docker"; exit 1; }
	SMOKE_BASE_URL=$(BASE_URL) SMOKE_ADMIN_EMAIL=$(ADMIN_EMAIL) \
		SMOKE_ADMIN_PASSWORD=$(ADMIN_PASSWORD) SMOKE_ADMIN_TOTP_SECRET=$(ADMIN_TOTP) \
		$(BIN)pytest smoke -v -p no:cacheprovider --durations=5 --durations-min=1

smoke-docker:  ## smoke tests of the local stack from a container (no local Python needed)
	docker compose --profile tools run --rm smoke

race-demo:  ## fire N parallel bookings at a running instance
	$(BIN)python scripts/race_demo.py --base-url $(BASE_URL) \
		--admin-email $(ADMIN_EMAIL) --admin-password $(ADMIN_PASSWORD) \
		--admin-totp-secret $(ADMIN_TOTP) -n 50 --spoof-client-ips

k8s-validate:  ## render the kustomizations, validate against k8s + CRD schemas
	for dir in k8s k8s/data k8s/monitoring; do \
		kustomize build $$dir | kubeconform -strict -summary -kubernetes-version 1.35.0 \
			-schema-location default -schema-location '$(CRD_SCHEMAS)' - || exit 1; \
	done
	kubeconform -strict -summary -kubernetes-version 1.35.0 -schema-location default \
		-schema-location '$(CRD_SCHEMAS)' k8s/data/restore-drill.yaml
