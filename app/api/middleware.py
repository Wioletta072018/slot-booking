from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Callable

import sentry_sdk
from fastapi import FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import OverloadedError, RequestTimeoutError
from app.core.logging import RequestContext, request_context
from app.core.metrics import HTTP_IN_FLIGHT, HTTP_LATENCY, HTTP_REQUESTS, HTTP_SHED
from app.core.net import client_address, forwarded_scheme
from app.core.resilience import reset_deadline, set_deadline

logger = logging.getLogger("app.access")

KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


async def _send_json(
    send: Send,
    status: int,
    body: dict[str, str],
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    payload = json.dumps(body).encode()
    raw_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode()),
        *(headers or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": raw_headers})
    await send({"type": "http.response.body", "body": payload})


class ProxyHeadersMiddleware:
    """Sets the client address and scheme from trusted proxy headers (app.core.net).
    Replaces uvicorn's ``--proxy-headers``, which trusts the leftmost
    X-Forwarded-For entry when told to trust every peer."""

    def __init__(self, app: ASGIApp, *, trusted_hops: int, client_ip_header: str | None) -> None:
        self.app = app
        self.trusted_hops = trusted_hops
        self.client_ip_header = client_ip_header
        self.enabled = trusted_hops > 0 or client_ip_header is not None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.enabled and scope["type"] == "http":
            headers = scope.get("headers") or []
            client = scope.get("client")
            peer = str(client[0]) if client else "unknown"
            ip = client_address(
                headers,
                peer,
                trusted_hops=self.trusted_hops,
                client_ip_header=self.client_ip_header,
            )
            scope["client"] = (ip, client[1] if client else 0)
            scheme = forwarded_scheme(headers)
            if scheme is not None:
                scope["scheme"] = scheme
        await self.app(scope, receive, send)


class RouteLabeler:
    """Maps a path to its route template for metric labels, e.g.
    ``/api/v1/bookings/42/cancel`` to ``/api/v1/bookings/{booking_id}/cancel``, so that
    ids don't create a time series each."""

    EXTRA = (
        "/",
        "/metrics",
        "/docs",
        "/openapi.json",
        "/account/verify-email",
        "/account/reset-password",
    )

    def __init__(self, app: FastAPI, prefixes: tuple[str, ...] = ("/admin",)) -> None:
        self._app = app
        self._prefixes = prefixes
        self._patterns: list[tuple[re.Pattern[str], str]] | None = None

    def _build(self) -> list[tuple[re.Pattern[str], str]]:
        # Routes hidden from the schema (the web pages) list themselves in app.state.
        hidden = getattr(self._app.state, "route_templates", [])
        templates = list({*self._app.openapi().get("paths", {}), *self.EXTRA, *hidden})
        # Literal segments first: /bookings/me must match before /bookings/{id}.
        templates.sort(key=lambda t: (t.count("{"), -len(t)))
        patterns = []
        for template in templates:
            parts = re.split(r"\{[^}]+\}", template)
            regex = "[^/]+".join(re.escape(part) for part in parts)
            patterns.append((re.compile(regex), template))
        return patterns

    def __call__(self, path: str) -> str:
        for prefix in self._prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                return prefix + "/*"
        if self._patterns is None:
            self._patterns = self._build()
        for regex, template in self._patterns:
            if regex.fullmatch(path):
                return template
        return "unmatched"


class RequestContextMiddleware:
    """Request id, access log, metrics and the handler of last resort for 500s."""

    def __init__(self, app: ASGIApp, route_label: Callable[[str], str]) -> None:
        self.app = app
        self.route_label = route_label

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        incoming = headers.get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if 0 < len(incoming) <= 64 and incoming.isprintable() else ""
        request_id = request_id or uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        context_token = request_context.set(RequestContext(request_id))
        started = time.perf_counter()
        status_code = 500

        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                message.setdefault("headers", [])
                message["headers"].append((b"x-request-id", request_id.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            logger.exception("unhandled error")
            with sentry_sdk.new_scope() as sentry_scope:
                sentry_scope.set_tag("request_id", request_id)
                sentry_sdk.capture_exception(exc)
            if not response_started:
                status_code = 500
                await _send_json(
                    send,
                    500,
                    {
                        "detail": "Internal server error",
                        "code": "internal_error",
                        "request_id": request_id,
                    },
                    [(b"x-request-id", request_id.encode())],
                )
        finally:
            elapsed = time.perf_counter() - started
            label = self.route_label(scope["path"])
            method = scope["method"] if scope["method"] in KNOWN_METHODS else "OTHER"
            HTTP_REQUESTS.labels(method, label, str(status_code)).inc()
            HTTP_LATENCY.labels(method, label).observe(elapsed)
            logger.info(
                "%s %s -> %s %.1fms",
                scope["method"],
                scope["path"],
                status_code,
                elapsed * 1000,
                extra={"status": status_code, "duration_ms": round(elapsed * 1000, 1)},
            )
            request_context.reset(context_token)


class RequestTimeoutMiddleware:
    """Upper bound on request time. Also publishes the deadline that database
    retries respect."""

    def __init__(self, app: ASGIApp, timeout: float) -> None:
        self.app = app
        self.timeout = timeout

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        deadline_token = set_deadline(self.timeout)
        try:
            async with asyncio.timeout(self.timeout) as timer:
                await self.app(scope, receive, send_wrapper)
        except TimeoutError:
            if not timer.expired():
                raise  # raised by the app, not by our deadline
            logger.warning("request timed out after %ss: %s", self.timeout, scope["path"])
            if not started:
                error = RequestTimeoutError()
                await _send_json(
                    send,
                    error.status_code,
                    {"detail": error.detail, "code": error.code},
                    [(b"retry-after", b"1")],
                )
        finally:
            reset_deadline(deadline_token)


class LoadSheddingMiddleware:
    """At most ``limit`` requests in flight per process; beyond that an immediate
    503 instead of a queue. Health checks and metrics are exempt."""

    EXEMPT = ("/health/", "/metrics")

    def __init__(self, app: ASGIApp, limit: int) -> None:
        self.app = app
        self.limit = limit
        self.in_flight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(self.EXEMPT):
            await self.app(scope, receive, send)
            return
        if self.in_flight >= self.limit:
            HTTP_SHED.inc()
            error = OverloadedError()
            await _send_json(
                send,
                error.status_code,
                {"detail": error.detail, "code": error.code},
                [(b"retry-after", b"1")],
            )
            return
        self.in_flight += 1
        HTTP_IN_FLIGHT.inc()
        try:
            await self.app(scope, receive, send)
        finally:
            self.in_flight -= 1
            HTTP_IN_FLIGHT.dec()


class _BodyTooLargeError(Exception):
    pass


class BodySizeLimitMiddleware:
    """413 for bodies over ``max_bytes``, by Content-Length or by counting chunks."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.max_bytes:
            await self._reject(send)
            return

        received = 0
        started = False
        rejected = False

        async def limited_receive() -> Message:
            nonlocal received, rejected
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    # Answer 413 now; anything the app sends afterwards is dropped.
                    if not started and not rejected:
                        rejected = True
                        await self._reject(send)
                    raise _BodyTooLargeError
            return message

        async def send_wrapper(message: Message) -> None:
            nonlocal started
            if rejected:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, send_wrapper)
        except Exception:
            if not rejected:
                raise

    async def _reject(self, send: Send) -> None:
        await _send_json(send, 413, {"detail": "Request body too large", "code": "body_too_large"})


API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
# Swagger UI loads from jsDelivr and starts with an inline script.
DOCS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "frame-ancestors 'none'; base-uri 'self'"
)
# SQLAdmin serves its own assets but uses inline scripts and styles.
ADMIN_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self' data:; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'self'"
)


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp, *, hsts: bool, admin_path: str = "/admin") -> None:
        self.app = app
        self.hsts = hsts
        self.admin_path = admin_path

    def _csp(self, path: str) -> str:
        if path.startswith(self.admin_path):
            return ADMIN_CSP
        if path.startswith(("/docs", "/redoc")):
            return DOCS_CSP
        return API_CSP

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope["path"]
        extra: list[tuple[bytes, bytes]] = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
            (b"cross-origin-opener-policy", b"same-origin"),
            (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
            (b"content-security-policy", self._csp(path).encode()),
        ]
        if self.hsts:
            extra.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
        if path.startswith(("/api/v1/auth", "/api/v1/admin", self.admin_path)):
            extra.append((b"cache-control", b"no-store"))

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                existing = {k.lower() for k, _ in message.get("headers", [])}
                message.setdefault("headers", [])
                message["headers"].extend(h for h in extra if h[0] not in existing)
            await send(message)

        await self.app(scope, receive, send_wrapper)
