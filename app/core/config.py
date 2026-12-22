from __future__ import annotations

import os
import warnings
from functools import lru_cache
from typing import Literal, Self
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Known value, accepted only outside production.
DEV_SECRET = "dev-only-secret-never-use-in-production-0123456789"  # noqa: S105

Environment = Literal["local", "test", "production"]


def normalize_database_url(url: str) -> str:
    """Convert a libpq/PaaS DSN to the SQLAlchemy asyncpg form.

    Handles the ``postgres://`` scheme, ``sslmode`` and the multi-host form
    ``h1:5432,h2:5432``, which becomes repeated ``host`` parameters plus
    ``target_session_attrs=read-write`` so that the driver connects to whichever
    host is the writable primary.
    """
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            url = "postgresql+asyncpg://" + url[len(prefix) :]
            break

    parts = urlsplit(url)
    query = parse_qsl(parts.query)
    params = {k: v for k, v in query if k != "host"}
    hosts = [v for k, v in query if k == "host"]

    sslmode = params.pop("sslmode", None)
    if sslmode and sslmode != "disable":
        params.setdefault("ssl", sslmode)

    netloc = parts.netloc
    userinfo, _, hostlist = netloc.rpartition("@")
    if "," in hostlist:
        hosts.extend(hostlist.split(","))
        netloc = f"{userinfo}@" if userinfo else ""
    if len(hosts) > 1:
        params.setdefault("target_session_attrs", "read-write")

    pairs = [("host", h) for h in hosts] + list(params.items())
    return urlunsplit(parts._replace(netloc=netloc, query=urlencode(pairs, quote_via=quote)))


class Settings(BaseSettings):
    # An empty variable (a dashboard field left blank) means "not set".
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    app_name: str = "Slot Booking API"
    app_version: str = "1.3.0"
    environment: Environment = "local"
    log_level: str = "INFO"
    log_json: bool = False
    git_commit: str = Field(
        default="unknown", validation_alias=AliasChoices("GIT_COMMIT", "RENDER_GIT_COMMIT")
    )

    # Several hosts (libpq syntax) enable client-side failover to the new primary.
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/slots"
    # Schema owner used by migrations; DATABASE_URL then needs only DML rights.
    migrations_database_url: str | None = None
    # Hot standbys for reads that tolerate a few seconds of staleness.
    database_replica_urls: list[str] = Field(default_factory=list)
    replica_max_lag_seconds: float = Field(default=2.0, gt=0)
    replica_check_interval_seconds: float = Field(default=2.0, gt=0)

    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout_seconds: float = Field(default=5, gt=0)
    db_echo: bool = False
    db_pgbouncer: bool = False
    db_statement_timeout_ms: int = Field(default=5_000, ge=0)
    db_lock_timeout_ms: int = Field(default=3_000, ge=0)
    db_idle_in_transaction_timeout_ms: int = Field(default=10_000, ge=0)
    db_retry_attempts: int = Field(default=3, ge=1, le=10)

    redis_url: str = "redis://localhost:6379/0"
    # "host:port,host:port" of Sentinels; when set, REDIS_URL is not used.
    redis_sentinels: str | None = None
    redis_sentinel_service: str = "mymaster"
    redis_password: SecretStr | None = None
    redis_timeout_seconds: float = Field(default=0.5, gt=0)
    redis_breaker_failures: int = Field(default=5, ge=1)
    redis_breaker_reset_seconds: float = Field(default=15, gt=0)
    cache_ttl_seconds: int = Field(default=30, ge=1)
    cache_prefix: str = "sb"

    # The Ed25519 signing key is derived from this secret.
    jwt_signing_key: SecretStr = SecretStr(DEV_SECRET)
    # Previous public keys (base64url) still accepted during a key rotation.
    jwt_additional_public_keys: list[str] = Field(default_factory=list)
    jwt_issuer: str = "slot-booking-api"
    jwt_audience: str = "slot-booking-clients"
    access_token_ttl_minutes: int = Field(default=15, ge=1, le=60)
    refresh_token_ttl_days: int = Field(default=7, ge=1)
    session_max_age_days: int = Field(default=30, ge=1)
    mfa_token_ttl_seconds: int = Field(default=300, ge=60)
    session_secret: SecretStr = SecretStr(DEV_SECRET)
    data_encryption_key: SecretStr = SecretStr(DEV_SECRET)
    # Previous DATA_ENCRYPTION_KEY values, kept until `python -m app.cli reencrypt`.
    data_encryption_old_keys: list[SecretStr] = Field(default_factory=list)

    # Base address for links in e-mails. Render sets RENDER_EXTERNAL_URL itself.
    public_url: str = Field(
        default="http://localhost:8000",
        validation_alias=AliasChoices("PUBLIC_URL", "RENDER_EXTERNAL_URL"),
    )
    # Without SMTP_HOST e-mails are only logged (with their text outside production).
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_security: Literal["starttls", "tls", "none"] = "starttls"
    smtp_timeout_seconds: float = Field(default=10, gt=0)
    mail_from: str = "Slot Booking <no-reply@example.com>"
    email_verification_required: bool = False
    password_reset_ttl_minutes: int = Field(default=30, ge=5, le=24 * 60)
    email_verification_ttl_hours: int = Field(default=48, ge=1)
    outbox_worker_enabled: bool = True
    outbox_interval_seconds: float = Field(default=5, gt=0)
    outbox_max_attempts: int = Field(default=8, ge=1)

    sentry_dsn: SecretStr | None = None
    sentry_traces_sample_rate: float = Field(default=0.0, ge=0, le=1)

    rate_limit_enabled: bool = True
    login_rate_per_minute: int = Field(default=10, ge=1)
    register_rate_per_hour: int = Field(default=20, ge=1)
    booking_rate_per_minute: int = Field(default=30, ge=1)
    login_max_failures: int = Field(default=5, ge=1)
    login_lockout_seconds: int = Field(default=900, ge=1)
    idempotency_ttl_hours: int = Field(default=24, ge=1)
    admin_mfa_required: bool = True

    # How to find the client address behind proxies: see app/core/net.py.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)
    client_ip_header: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,64}$")
    request_timeout_seconds: float = Field(default=15, gt=0)
    max_concurrent_requests: int = Field(default=200, ge=1)
    # Argon2 runs at once per process (each uses several cores for ~0.1 s), and how
    # long a login or sign-up may wait for a turn before it gets a 503.
    password_hash_concurrency: int = Field(default=2, ge=1, le=64)
    password_hash_max_wait_seconds: float = Field(default=5, gt=0)
    max_body_bytes: int = Field(default=1_000_000, ge=1_024)
    cors_origins: list[str] = Field(default_factory=list)
    allowed_hosts: list[str] = Field(default_factory=list)
    docs_enabled: bool = True
    # Protects /metrics and readiness details; without it both stay closed in production.
    metrics_token: SecretStr | None = None

    # Pages for the people who book (app/web): sign-up, sign-in, booking, account.
    # Off: API, admin panel and the pages from e-mail links only.
    web_enabled: bool = True
    web_title: str = Field(default="Slot Booking", min_length=1, max_length=60)
    # Pages show times in the browser's time zone; this one until the browser tells.
    web_timezone: str = "UTC"

    admin_enabled: bool = True
    admin_session_max_age_seconds: int = Field(default=8 * 3600, ge=60)
    admin_idle_timeout_seconds: int = Field(default=30 * 60, ge=60)

    janitor_enabled: bool = True
    janitor_interval_seconds: int = Field(default=3600, ge=10)

    first_admin_email: str | None = None
    first_admin_password: SecretStr | None = None
    first_admin_totp_secret: SecretStr | None = None

    @field_validator("web_timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}, e.g. Europe/Berlin") from exc
        return value

    @field_validator("database_url", "migrations_database_url")
    @classmethod
    def _normalize_url(cls, value: str | None) -> str | None:
        return normalize_database_url(value) if value else value

    @field_validator("database_replica_urls")
    @classmethod
    def _normalize_replicas(cls, value: list[str]) -> list[str]:
        return [normalize_database_url(v) for v in value]

    @model_validator(mode="after")
    def _check_production(self) -> Self:
        secrets = {
            "JWT_SIGNING_KEY": self.jwt_signing_key,
            "SESSION_SECRET": self.session_secret,
            "DATA_ENCRYPTION_KEY": self.data_encryption_key,
        }
        values = [s.get_secret_value() for s in secrets.values()]
        weak = [name for name, s in secrets.items() if _is_weak(s.get_secret_value())]
        if self.environment == "production":
            if weak:
                raise ValueError(f"set strong random values (32+ chars) for: {', '.join(weak)}")
            if len(set(values)) != len(values):
                raise ValueError(f"{', '.join(secrets)} must be three different values")
            if self.smtp_host and self.public_url.startswith("http://"):
                raise ValueError("PUBLIC_URL must be the https address used in e-mail links")
            if self.smtp_security == "none" and self.smtp_username:
                raise ValueError("SMTP_SECURITY=none would send the SMTP password unencrypted")
            if self.email_verification_required and not self.smtp_host:
                raise ValueError("EMAIL_VERIFICATION_REQUIRED needs SMTP_HOST")
            if "*" in self.cors_origins:
                raise ValueError("CORS_ORIGINS='*' is not allowed in production")
            password = self.first_admin_password
            if password is not None and len(password.get_secret_value()) < 14:
                raise ValueError("FIRST_ADMIN_PASSWORD must be at least 14 characters")
        elif weak and self.environment == "local":
            warnings.warn(f"development secrets in use: {', '.join(weak)}", stacklevel=2)
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def public_base_url(self) -> str:
        return self.public_url.rstrip("/")

    @property
    def effective_migrations_url(self) -> str:
        return self.migrations_database_url or self.database_url


def _is_weak(secret: str) -> bool:
    return secret == DEV_SECRET or len(secret) < 32


@lru_cache
def get_settings() -> Settings:
    secrets_dir = os.environ.get("SECRETS_DIR")
    return Settings(_secrets_dir=secrets_dir)
