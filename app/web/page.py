from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Request
from jinja2 import Environment, FileSystemLoader, StrictUndefined, pass_context, select_autoescape
from starlette.responses import HTMLResponse, RedirectResponse, Response

from app.container import Container
from app.core.crypto import b64url, derive_key
from app.core.logging import set_user_id
from app.core.net import same_origin
from app.services.auth import ClientInfo, Principal, WebSession
from app.web.messages import NOTICES

HERE = Path(__file__).parent
STATIC_DIR = HERE / "static"
TEMPLATES_DIR = HERE / "templates"

SESSION = "sb_session"
CSRF = "sb_csrf"
MFA = "sb_mfa"
TZ = "sb_tz"
CSRF_FIELD = "csrf"
_CSRF_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_TZ_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+-]{0,31}(/[A-Za-z0-9_+-]{1,32}){0,2}")


class FormRejected(Exception):
    """A form post without our CSRF token or from another site."""


class SignInRequired(Exception):
    def __init__(self, next_url: str) -> None:
        super().__init__(next_url)
        self.next_url = next_url


class Signer:
    """HMAC-SHA256 over ``purpose`` and value; one purpose can't stand in for another."""

    def __init__(self, secret: str) -> None:
        self._key = derive_key(secret, "web-cookie")

    def _mac(self, purpose: str, value: str) -> str:
        digest = hmac.new(self._key, f"{purpose}\n{value}".encode(), hashlib.sha256).digest()
        return b64url(digest)

    def sign(self, purpose: str, value: str) -> str:
        return f"{value}.{self._mac(purpose, value)}"

    def unsign(self, purpose: str, token: str) -> str | None:
        value, _, mac = token.rpartition(".")
        if value and hmac.compare_digest(mac, self._mac(purpose, value)):
            return value
        return None


def page_csp(*, scripts: bool) -> str:
    script = "'self'" if scripts else "'none'"
    return (
        "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
        f"script-src {script}; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    )


def safe_next(value: str | None, default: str = "/") -> str:
    """Only paths of this site: no scheme, no host, no ``//`` or ``/\\`` tricks."""
    if not value or not value.startswith("/") or value.startswith(("//", "/\\")):
        return default
    if any(ch in value for ch in "\r\n\t") or len(value) > 512:
        return default
    return value


def _static_versions() -> dict[str, str]:
    return {
        str(path.relative_to(STATIC_DIR)): hashlib.sha256(path.read_bytes()).hexdigest()[:10]
        for path in STATIC_DIR.rglob("*")
        if path.is_file()
    }


@pass_context
def _local(ctx: Any, value: datetime) -> datetime:
    zone: ZoneInfo = ctx["tz"]
    return value.astimezone(zone)


@pass_context
def _hm(ctx: Any, value: datetime) -> str:
    return _local(ctx, value).strftime("%H:%M")


@pass_context
def _day(ctx: Any, value: datetime) -> str:
    local = _local(ctx, value)
    return f"{local:%a} {local.day} {local:%b}"


@pass_context
def _long_day(ctx: Any, value: datetime) -> str:
    local = _local(ctx, value)
    return f"{local:%A} {local.day} {local:%B}"


def _relative_day(day: date, today: date) -> str | None:
    if day == today:
        return "Today"
    if day == today + timedelta(days=1):
        return "Tomorrow"
    return None


@pass_context
def _when(ctx: Any, value: datetime) -> str:
    """'Today, 14:00', 'Tomorrow, 09:30' or 'Mon 7 Dec, 10:00'."""
    local = _local(ctx, value)
    relative = _relative_day(local.date(), datetime.now(ctx["tz"]).date())
    return f"{relative or _day(ctx, value)}, {local:%H:%M}"


@pass_context
def _when_day(ctx: Any, value: datetime) -> str:
    local = _local(ctx, value)
    return _relative_day(local.date(), datetime.now(ctx["tz"]).date()) or _day(ctx, value)


@pass_context
def _day_name(ctx: Any, value: date) -> str:
    return _relative_day(value, datetime.now(ctx["tz"]).date()) or f"{value:%a}"


@dataclass(frozen=True)
class WebConfig:
    signer: Signer
    env: Environment
    default_tz: ZoneInfo
    title: str
    docs: bool

    @classmethod
    def create(cls, container: Container) -> WebConfig:
        settings = container.settings
        env = Environment(
            loader=FileSystemLoader(TEMPLATES_DIR),
            autoescape=select_autoescape(["html"]),
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        versions = _static_versions()
        env.globals["static"] = lambda name: f"/static/{name}?v={versions[name]}"
        env.globals["csrf_field_name"] = CSRF_FIELD
        env.filters.update(
            hm=_hm,
            day=_day,
            long_day=_long_day,
            local=_local,
            when=_when,
            when_day=_when_day,
            day_name=_day_name,
        )
        env.globals["notices"] = NOTICES
        return cls(
            signer=Signer(settings.session_secret.get_secret_value()),
            env=env,
            default_tz=ZoneInfo(settings.web_timezone),
            title=settings.web_title,
            docs=settings.docs_enabled,
        )


@dataclass
class Page:
    """One web request: render templates, read forms, set cookies."""

    request: Request
    container: Container
    web: WebConfig
    user: Principal | None
    tz: ZoneInfo
    csrf: str
    secure: bool
    _pending: list[Callable[[Response], None]] = field(default_factory=list)

    @property
    def client(self) -> ClientInfo:
        client = self.request.client
        return ClientInfo(client.host if client else None, self.request.headers.get("user-agent"))

    def cookie(self, base: str) -> str:
        return f"__Host-{base}" if self.secure else base

    def require_user(self) -> Principal:
        if self.user is None:
            url = self.request.url
            raise SignInRequired(url.path + (f"?{url.query}" if url.query else ""))
        return self.user

    async def form(self) -> dict[str, str]:
        """Fields of a posted form, after the cross-site checks."""
        headers = {k.lower(): v for k, v in self.request.headers.items()}
        data = await self.request.form()
        token = data.get(CSRF_FIELD)
        cookie = self.request.cookies.get(self.cookie(CSRF))
        if (
            not same_origin(headers)
            or not isinstance(token, str)
            or not cookie
            or not hmac.compare_digest(token, cookie)
        ):
            raise FormRejected()
        return {key: value for key, value in data.items() if isinstance(value, str)}

    # --- responses ---------------------------------------------------------------

    def render(
        self, template: str, *, status: int = 200, scripts: bool = True, **context: Any
    ) -> HTMLResponse:
        query = self.request.query_params
        html = self.web.env.get_template(template).render(
            title=self.web.title,
            docs=self.web.docs,
            user=self.user,
            tz=self.tz,
            csrf=self.csrf,
            path=self.request.url.path,
            scripts=scripts,
            verification_required=self.container.settings.email_verification_required,
            notice=context.pop("notice", None) or query.get("notice"),
            **context,
        )
        response = HTMLResponse(html, status_code=status)
        response.headers["Content-Security-Policy"] = page_csp(scripts=scripts)
        response.headers["Cache-Control"] = "no-store"
        return self.finish(response)

    def redirect(self, url: str) -> RedirectResponse:
        return self.finish(RedirectResponse(url, status_code=303))

    def finish[R: Response](self, response: R) -> R:
        for apply in self._pending:
            apply(response)
        self._pending.clear()
        return response

    def _set(self, base: str, value: str, *, max_age: int, same_site: str = "lax") -> None:
        name, secure = self.cookie(base), self.secure

        def apply(response: Response) -> None:
            response.set_cookie(
                name,
                value,
                max_age=max_age,
                path="/",
                secure=secure,
                httponly=True,
                samesite=same_site,  # type: ignore[arg-type]
            )

        self._pending.append(apply)

    def _clear(self, base: str) -> None:
        name, secure = self.cookie(base), self.secure
        self._pending.append(
            lambda response: response.delete_cookie(name, path="/", secure=secure, httponly=True)
        )

    # --- sign-in state -----------------------------------------------------------

    def start_session(self, session: WebSession) -> None:
        value = self.web.signer.sign("session", f"{session.user_id}:{session.session_id}")
        max_age = int(
            (session.expires_at - datetime.now(session.expires_at.tzinfo)).total_seconds()
        )
        self._set(SESSION, value, max_age=max(max_age, 0))
        self._clear(MFA)

    def end_session(self) -> None:
        self._clear(SESSION)

    def keep_challenge(self, mfa_token: str, ttl: int) -> None:
        self._set(MFA, self.web.signer.sign("mfa", mfa_token), max_age=ttl, same_site="strict")

    def challenge(self) -> str | None:
        raw = self.request.cookies.get(self.cookie(MFA))
        return self.web.signer.unsign("mfa", raw) if raw else None

    def drop_challenge(self) -> None:
        self._clear(MFA)


def _zone(name: str | None, default: ZoneInfo) -> ZoneInfo:
    if not name or not _TZ_NAME.fullmatch(name):
        return default
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return default


def _session_ids(value: str | None) -> tuple[int, str] | None:
    if value is None:
        return None
    user_id, _, session_id = value.partition(":")
    if not user_id.isdigit() or not session_id or len(user_id) > 10:
        return None
    return int(user_id), session_id


async def get_page(request: Request) -> Page:
    """FastAPI dependency of every web page."""
    web: WebConfig = request.app.state.web
    container: Container = request.app.state.container
    secure = request.url.scheme == "https"
    prefix = "__Host-" if secure else ""

    user = None
    raw = request.cookies.get(prefix + SESSION)
    ids = _session_ids(web.signer.unsign("session", raw)) if raw else None
    if ids is not None:
        user = await container.auth.web_principal(*ids)
    if user is not None:
        set_user_id(user.user_id)

    csrf = request.cookies.get(prefix + CSRF) or ""
    fresh_csrf = not _CSRF_TOKEN.fullmatch(csrf)
    if fresh_csrf:
        csrf = secrets.token_urlsafe(32)

    page = Page(
        request=request,
        container=container,
        web=web,
        user=user,
        tz=_zone(unquote(request.cookies.get(TZ, "")), web.default_tz),
        csrf=csrf,
        secure=secure,
    )
    if fresh_csrf:
        page._set(CSRF, csrf, max_age=7 * 86400, same_site="strict")
    if raw and user is None:
        page.end_session()
    return page


def sign_in_url(next_url: str) -> str:
    return "/signin?next=" + quote(next_url, safe="/")
