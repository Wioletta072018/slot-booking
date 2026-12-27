from __future__ import annotations

from typing import Any

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from starlette.requests import Request

from app.core.config import Settings
from app.db.engine import Database
from app.main import create_app


async def _client(settings: Settings, db: Database, redis: Any) -> tuple[Any, AsyncClient]:
    app = create_app(settings, database=db, redis=redis)
    return app, AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


async def test_security_headers_on_api(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/resources")
    h = resp.headers
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] == "no-referrer"
    assert h["content-security-policy"].startswith("default-src 'none'")
    assert "strict-transport-security" not in h  # HSTS only in production
    assert "server" not in h


async def test_docs_get_a_csp_that_allows_swagger(client: AsyncClient) -> None:
    resp = await client.get("/docs")
    assert resp.status_code == 200
    assert "https://cdn.jsdelivr.net" in resp.headers["content-security-policy"]


async def test_production_hardening(settings: Settings, db: Database, redis: Any) -> None:
    prod = settings.model_copy(
        update={
            "environment": "production",
            "docs_enabled": False,
            "metrics_token": SecretStr("scrape-me"),
            "allowed_hosts": ["api.example.com"],
            "cors_origins": ["https://app.example.com"],
        }
    )
    app = create_app(prod, database=db, redis=redis)
    transport = ASGITransport(app=app)
    async with (
        LifespanManager(app),
        AsyncClient(transport=transport, base_url="https://api.example.com") as client,
    ):
        live = await client.get("/health/live")
        assert "max-age=31536000" in live.headers["strict-transport-security"]
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404
        start = await client.get("/")
        assert start.status_code == 200
        # Over HTTPS the cookies are Secure and pinned to the host with __Host-.
        csrf_cookie = start.headers["set-cookie"]
        assert csrf_cookie.startswith("__Host-sb_csrf=")
        assert "Secure" in csrf_cookie

        assert (await client.get("/metrics")).status_code == 401
        scraped = await client.get("/metrics", headers={"Authorization": "Bearer scrape-me"})
        assert scraped.status_code == 200
        assert "http_requests_total" in scraped.text

        preflight = await client.options(
            "/api/v1/bookings",
            headers={
                "Origin": "https://app.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Idempotency-Key",
            },
        )
        assert preflight.headers["access-control-allow-origin"] == "https://app.example.com"
        evil = await client.get("/health/live", headers={"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in evil.headers

    async with AsyncClient(transport=transport, base_url="https://attacker.example") as other:
        assert (await other.get("/health/live")).status_code == 400  # Host header check


async def test_metrics_are_labelled_by_route_template(client: AsyncClient, alice: Any) -> None:
    await client.get("/api/v1/resources/123")
    await client.get("/api/v1/resources/456")
    text = (await client.get("/metrics")).text
    assert 'route="/api/v1/resources/{resource_id}"' in text
    assert "/api/v1/resources/123" not in text  # no per-id label explosion
    assert "bookings_total" in text


async def test_request_id_validation(client: AsyncClient) -> None:
    ok = await client.get("/health/live", headers={"X-Request-ID": "abc-123"})
    assert ok.headers["x-request-id"] == "abc-123"
    too_long = await client.get("/health/live", headers={"X-Request-ID": "x" * 200})
    assert len(too_long.headers["x-request-id"]) == 32  # replaced with our own id


def test_json_logging(capsys: Any) -> None:
    import json
    import logging

    from app.core.logging import configure_logging

    configure_logging("INFO", json_format=True)
    try:
        try:
            raise ValueError("boom")
        except ValueError:
            logging.getLogger("t").exception("failed", extra={"request_id": "rid-1"})
        line = capsys.readouterr().out.strip().splitlines()[-1]
        record = json.loads(line)
        assert record["msg"] == "failed"
        assert record["level"] == "ERROR"
        assert record["request_id"] == "rid-1"
        assert "ValueError: boom" in record["exc"]
    finally:
        configure_logging("WARNING")


def test_client_address_from_forwarded_for() -> None:
    from app.core.net import client_address

    def resolve(xff: list[str] | None, hops: int, header: str | None = None) -> str:
        headers = [(b"x-forwarded-for", v.encode()) for v in (xff or [])]
        return client_address(headers, "10.0.0.1", trusted_hops=hops, client_ip_header=header)

    assert resolve(["1.1.1.1"], 0) == "10.0.0.1"
    assert resolve(None, 1) == "10.0.0.1"
    # The client sent "6.6.6.6"; our proxy appended the real address.
    assert resolve(["6.6.6.6, 203.0.113.7"], 1) == "203.0.113.7"
    # Render: Cloudflare appends the client, Render's proxy appends Cloudflare.
    assert resolve(["6.6.6.6", "203.0.113.7, 104.22.17.40"], 2) == "203.0.113.7"
    # Fewer entries than trusted proxies: not from our proxies, use the peer.
    assert resolve(["203.0.113.7"], 3) == "10.0.0.1"
    assert resolve(["not-an-ip"], 1) == "10.0.0.1"


def test_client_address_from_platform_header() -> None:
    from app.core.net import client_address

    headers = [
        (b"x-forwarded-for", b"6.6.6.6, 104.22.17.40"),
        (b"cf-connecting-ip", b"203.0.113.9"),
    ]
    resolve = client_address
    assert resolve(headers, "10.0.0.1", trusted_hops=0, client_ip_header="CF-Connecting-IP") == (
        "203.0.113.9"
    )
    # Header configured but missing: never fall back to the spoofable list.
    assert resolve(headers[:1], "10.0.0.1", trusted_hops=1, client_ip_header="Fly-Client-IP") == (
        "10.0.0.1"
    )


async def test_proxy_headers_set_client_and_scheme(
    settings: Settings, db: Database, redis: Any
) -> None:
    cfg = settings.model_copy(update={"client_ip_header": "Fly-Client-IP"})
    app = create_app(cfg, database=db, redis=redis)
    seen: dict[str, str] = {}

    @app.get("/_whoami")
    async def whoami(request: Request) -> dict[str, str]:
        seen.update(ip=request.client.host if request.client else "", url=str(request.url))
        return seen

    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        await client.get(
            "/_whoami", headers={"Fly-Client-IP": "203.0.113.5", "X-Forwarded-Proto": "https"}
        )
    assert seen == {"ip": "203.0.113.5", "url": "https://test/_whoami"}


async def test_spoofed_forwarded_for_does_not_bypass_rate_limit(
    settings: Settings, db: Database, redis: Any
) -> None:
    app = create_app(
        settings.model_copy(update={"trusted_proxy_hops": 1}), database=db, redis=redis
    )
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        codes = []
        for i in range(settings.login_rate_per_minute + 1):
            resp = await client.post(
                "/api/v1/auth/login",
                data={"username": f"u{i}@example.com", "password": "wrong-password"},
                # The attacker varies the leftmost entry; the proxy appends the real IP.
                headers={"X-Forwarded-For": f"198.51.100.{i}, 203.0.113.7"},
            )
            codes.append(resp.status_code)
    assert codes[-1] == 429


async def test_internals_are_closed_in_production_without_a_token(
    settings: Settings, db: Database, redis: Any
) -> None:
    prod = settings.model_copy(update={"environment": "production"})
    app, client = await _client(prod, db, redis)
    async with LifespanManager(app), client:
        assert (await client.get("/metrics")).status_code == 401
        ready = await client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ok"}

    token = settings.model_copy(
        update={"environment": "production", "metrics_token": SecretStr("t" * 40)}
    )
    app, client = await _client(token, db, redis)
    async with LifespanManager(app), client:
        auth = {"Authorization": "Bearer " + "t" * 40}
        assert (await client.get("/metrics", headers=auth)).status_code == 200
        assert "replicas" in (await client.get("/health/ready", headers=auth)).json()


async def test_out_of_range_ids_are_rejected_not_500(
    client: AsyncClient, alice: Any, admin: Any
) -> None:
    huge = 2**40
    resp = await client.post("/api/v1/bookings", json={"slot_id": huge}, headers=alice.headers)
    assert resp.status_code == 422
    assert (await client.get(f"/api/v1/resources/{huge}")).status_code == 422
    assert (
        await client.post(f"/api/v1/bookings/{huge}/cancel", headers=alice.headers)
    ).status_code == 422
    assert (await client.get("/api/v1/resources/0")).status_code == 422
    resp = await client.get(
        "/api/v1/admin/audit-log", params={"actor_id": huge}, headers=admin.headers
    )
    assert resp.status_code == 422


async def test_validation_errors_do_not_echo_submitted_values(client: Any) -> None:
    resp = await client.post(
        "/api/v1/auth/register",
        json={"email": "carol@example.com", "password": "carol-secret-pass"},
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "validation_error"
    assert "carol-secret-pass" not in resp.text
    assert body["detail"][0]["msg"].endswith("password must not contain the e-mail")
    assert set(body["detail"][0]) == {"loc", "msg", "type"}
