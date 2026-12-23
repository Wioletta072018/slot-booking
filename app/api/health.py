from __future__ import annotations

import secrets

from fastapi import APIRouter, Request, Response, status

from app.api.deps import ContainerDep
from app.container import Container

router = APIRouter(tags=["health"])


@router.get("/health/live")
async def live(container: ContainerDep) -> dict[str, str]:
    """The process is running. Checks no dependency, so a database outage never
    restarts the API."""
    s = container.settings
    return {"status": "ok", "version": s.app_version, "commit": s.git_commit}


@router.get("/health/ready")
async def ready(request: Request, response: Response, container: ContainerDep) -> dict[str, object]:
    """503 until this process has reached the primary once, 200 afterwards.

    A release that can't reach the database never takes traffic, but a later
    database outage doesn't take every instance out of rotation (or get it
    restarted by the platform): requests keep failing fast with 503 and recover
    on their own. The current state is in ``status`` and, for callers with the
    metrics token, in the details.
    """
    db_ok = await container.db.primary.ping()
    if db_ok:
        container.database_seen = True
    if not container.database_seen:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    state = "ok" if db_ok else ("degraded" if container.database_seen else "unavailable")
    body: dict[str, object] = {"status": state}
    if may_see_internals(request, container):
        redis_ok = await container.cache.ping()
        body.update(
            database="ok" if db_ok else "down",
            redis="ok" if redis_ok else "degraded",
            redis_circuit=container.redis_breaker.state.value,
            replicas=container.db.status(),
        )
    return body


def may_see_internals(request: Request, container: Container) -> bool:
    token = container.settings.metrics_token
    if token is None:
        return not container.settings.is_production
    expected = f"Bearer {token.get_secret_value()}"
    return secrets.compare_digest(request.headers.get("authorization", ""), expected)


@router.get("/.well-known/jwks.json", tags=["auth"])
async def jwks(response: Response, container: ContainerDep) -> dict[str, list[dict[str, str]]]:
    """Public keys for verifying access tokens."""
    response.headers["Cache-Control"] = "public, max-age=300"
    return container.keys.jwks()
