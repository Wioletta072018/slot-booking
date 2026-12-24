from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response

from app.api.health import may_see_internals
from app.api.health import router as health_router
from app.api.middleware import (
    BodySizeLimitMiddleware,
    LoadSheddingMiddleware,
    ProxyHeadersMiddleware,
    RequestContextMiddleware,
    RequestTimeoutMiddleware,
    RouteLabeler,
    SecurityHeadersMiddleware,
)
from app.api.router import api_router
from app.bootstrap.errors import install_error_handlers
from app.container import Container
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.mail import Mailer
from app.core.metrics import (
    APP_INFO,
    DB_POOL_CAPACITY,
    DB_POOL_CHECKED_OUT,
    REDIS_CIRCUIT_OPEN,
    REGISTRY,
)
from app.core.observability import init_sentry
from app.core.resilience import BreakerState
from app.db.cluster import DatabaseCluster
from app.db.engine import Database
from app.web import STATIC_PATH, setup_web

logger = logging.getLogger(__name__)

DESCRIPTION = """
Booking of time slots with a fixed number of seats.

* Concurrent requests for the last seat: exactly one `201`, the others `409 slot_full`.
* `POST /bookings` accepts an `Idempotency-Key` header for safe retries.
* Errors have the form `{"detail": ..., "code": ...}`; clients should branch on `code`.
* Access tokens are EdDSA JWTs; public keys are at `/.well-known/jwks.json`.
"""


def create_app(
    settings: Settings | None = None,
    *,
    database: DatabaseCluster | Database | None = None,
    redis: Redis | None = None,
    mailer: Mailer | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_format=settings.log_json)
    init_sentry(settings)
    container = Container.create(settings, database=database, redis=redis, mailer=mailer)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await container.start()
        logger.info(
            "started %s %s (%s)", settings.app_name, settings.git_commit, settings.environment
        )
        try:
            yield
        finally:
            await container.stop()
            logger.info("stopped")

    docs = settings.docs_enabled
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
        swagger_ui_parameters={"persistAuthorization": True},
    )
    app.state.container = container
    install_error_handlers(app)
    _install_middleware(app, settings)
    app.include_router(health_router)
    app.include_router(api_router)
    _install_ops_routes(app, container)
    setup_web(app, container, pages=settings.web_enabled)
    if settings.admin_enabled:
        from app.admin import setup_admin

        setup_admin(app, container)
    return app


def _install_middleware(app: FastAPI, settings: Settings) -> None:
    """Each add_middleware call wraps the previous ones: the last added runs first."""
    app.add_middleware(RequestTimeoutMiddleware, timeout=settings.request_timeout_seconds)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
        )
    if settings.allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    app.add_middleware(LoadSheddingMiddleware, limit=settings.max_concurrent_requests)
    app.add_middleware(
        RequestContextMiddleware, route_label=RouteLabeler(app, prefixes=("/admin", STATIC_PATH))
    )
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.is_production)
    app.add_middleware(
        ProxyHeadersMiddleware,
        trusted_hops=settings.trusted_proxy_hops,
        client_ip_header=settings.client_ip_header,
    )


def _install_ops_routes(app: FastAPI, container: Container) -> None:
    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        if not may_see_internals(request, container):
            return JSONResponse(
                {"detail": "Metrics token required", "code": "invalid_token"}, status_code=401
            )
        REDIS_CIRCUIT_OPEN.set(1 if container.redis_breaker.state is BreakerState.OPEN else 0)
        DB_POOL_CHECKED_OUT.set(container.db.primary.pool_checked_out())
        settings = container.settings
        DB_POOL_CAPACITY.set(settings.db_pool_size + settings.db_max_overflow)
        APP_INFO.labels(settings.app_version, settings.git_commit).set(1)
        return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    if not container.settings.web_enabled:

        @app.get("/", include_in_schema=False)
        async def root() -> RedirectResponse:
            return RedirectResponse("/docs" if container.settings.docs_enabled else "/health/live")
