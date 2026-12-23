from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI
from sqladmin import Admin, BaseView, ModelView, action, expose
from sqladmin.audit import AuditBackend, AuditEntry
from sqladmin.authentication import AuthenticationBackend, get_current_user_id
from sqladmin.filters import BooleanFilter, StaticValuesFilter
from sqladmin.flash import flash
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import async_object_session
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.container import Container
from app.core.cache import RESOURCES_NS, slots_ns
from app.core.crypto import derive_key
from app.core.errors import AppError, MfaEnrollmentRequiredError, RateLimitedError
from app.core.net import same_origin
from app.core.ratelimit import Rate
from app.models import AuditLog, Booking, BookingStatus, Resource, Slot, User, UserSession
from app.services.auth import ClientInfo, Principal

ADMIN_PATH = "/admin"
TEMPLATES_DIR = Path(__file__).parent / "templates"
SENSITIVE_FIELDS = frozenset({"hashed_password", "password", "totp_secret_enc"})


def container_of(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


def client_of(request: Request) -> ClientInfo:
    ip = request.client.host if request.client else None
    return ClientInfo(ip, request.headers.get("user-agent"))


def principal_of(request: Request) -> Principal:
    principal: Principal = request.state.admin
    return principal


class SameOriginMiddleware:
    """CSRF protection: rejects cross-site requests that change state, judged by
    ``Sec-Fetch-Site`` or, from older browsers, ``Origin``. Requests with neither
    header don't come from a browser and so can't carry a victim's cookie."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and self._is_state_changing(scope)
            and not self._same_origin(scope)
        ):
            response = PlainTextResponse("Cross-site request rejected", status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _is_state_changing(scope: Scope) -> bool:
        return scope["method"] not in {"GET", "HEAD", "OPTIONS"} or "/action/" in scope["path"]

    @staticmethod
    def _same_origin(scope: Scope) -> bool:
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])}
        return same_origin(headers)


class AdminAuth(AuthenticationBackend):
    def __init__(self, container: Container) -> None:
        settings = container.settings
        super().__init__(
            secret_key=derive_key(settings.session_secret.get_secret_value(), "admin-cookie").hex(),
            session_cookie="sb_admin",
            max_age=settings.admin_session_max_age_seconds,
            path=ADMIN_PATH,
            same_site="strict",
            https_only=settings.is_production,
        )
        self.idle_timeout = settings.admin_idle_timeout_seconds
        self.login_rate = Rate(settings.login_rate_per_minute, 60)

    async def login(self, request: Request) -> Response | bool:
        container = container_of(request)
        client = client_of(request)
        form = await request.form()
        try:
            await container.limiter.check("admin-login", client.ip or "unknown", self.login_rate)
            session = await container.auth.login_panel(
                str(form.get("username", ""))[:320],
                str(form.get("password", ""))[:128],
                str(form.get("otp", "")).strip()[:6],
                client,
            )
        except (RateLimitedError, MfaEnrollmentRequiredError) as exc:
            return PlainTextResponse(exc.detail, status_code=exc.status_code, headers=exc.headers)
        except AppError:
            return False
        request.session.clear()
        request.session.update(uid=session.user_id, sid=session.session_id, seen=int(time.time()))
        return True

    async def logout(self, request: Request) -> Response | bool:
        session_id = request.session.get("sid")
        if session_id:
            await container_of(request).auth.end_session(session_id)
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> Response | bool:
        user_id, session_id = request.session.get("uid"), request.session.get("sid")
        seen = int(request.session.get("seen", 0))
        now = int(time.time())
        if not user_id or not session_id:
            return False
        if now - seen > self.idle_timeout:
            await container_of(request).auth.end_session(session_id, "idle_timeout")
            request.session.clear()
            return False
        principal = await container_of(request).auth.panel_principal(user_id, session_id)
        if principal is None:
            request.session.clear()
            return False
        request.session["seen"] = now
        request.state.admin = principal
        return True

    async def get_user_id(self, request: Request) -> Any:
        return request.session.get("uid")


class PanelAudit(AuditBackend):
    def __init__(self, container: Container) -> None:
        self.container = container

    async def log(self, entry: AuditEntry, request: Request) -> None:
        changes = None
        if entry.changes is not None:
            safe = {k: v for k, v in entry.changes.items() if k not in SENSITIVE_FIELDS}
            changes = json.loads(json.dumps(safe, default=str))
        await self.container.admin.record_panel_change(
            actor_id=get_current_user_id(request),
            operation=entry.action,
            target_type=entry.identity,
            target_id=entry.pk,
            ip=client_of(request).ip,
            changes=changes,
        )


async def run_bulk(
    view: ModelView,
    request: Request,
    operation: Callable[[Container, Principal, int], Awaitable[Any]],
) -> Response:
    """Apply ``operation`` to each selected row; errors are listed, not fatal."""
    container, admin = container_of(request), principal_of(request)
    errors = []
    for pk in (
        int(p) for p in request.query_params.get("pks", "").split(",") if p.strip().isdigit()
    ):
        try:
            await operation(container, admin, pk)
        except AppError as exc:
            errors.append(f"#{pk}: {exc.detail}")
    url = str(request.url_for("admin:list", identity=view.identity))
    if errors:
        return RedirectResponse(f"{url}?{urlencode({'error': '; '.join(errors)})}", status_code=302)
    flash(request, "Done", category="success")
    return RedirectResponse(url, status_code=302)


class DashboardView(BaseView):
    name = "Dashboard"
    icon = "fa-solid fa-gauge"

    @expose("/dashboard", methods=["GET"])
    async def dashboard(self, request: Request) -> Response:
        container = container_of(request)
        recent = await container.admin.audit_log(action=None, actor_id=None, limit=10, offset=0)
        health = {
            "database": "ok" if await container.db.primary.ping() else "down",
            "redis_circuit": container.redis_breaker.state.value,
            "db_connections_in_use": container.db.primary.pool_checked_out(),
            "replicas": container.db.status(),
            "version": container.settings.app_version,
            "commit": container.settings.git_commit[:12],
        }
        return await self.templates.TemplateResponse(
            request,
            "dashboard.html",
            {"stats": await container.admin.stats(), "recent": recent.items, "health": health},
        )


class UserAdmin(ModelView, model=User):
    name_plural = "Users"
    icon = "fa-solid fa-user"
    column_list = [
        User.id,
        User.email,
        User.is_admin,
        User.is_active,
        User.totp_enabled_at,
        User.created_at,
        User.last_login_at,
    ]
    column_searchable_list = [User.email]
    column_sortable_list = [User.id, User.email, User.created_at, User.last_login_at]
    column_default_sort = (User.id, True)
    column_filters = [BooleanFilter(User.is_active), BooleanFilter(User.is_admin)]
    column_details_exclude_list = [User.hashed_password, User.totp_secret_enc, User.totp_last_step]
    column_export_list = [User.id, User.email, User.is_admin, User.is_active, User.created_at]
    form_columns = [User.is_admin, User.is_active]
    can_create = False
    can_delete = False  # see the "Delete safely" action

    async def on_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        demoting = data.get("is_admin") is False or data.get("is_active") is False
        if model.id == principal_of(request).user_id and demoting:
            raise ValueError("You cannot demote or disable yourself")
        if data.get("is_admin") != model.is_admin or data.get("is_active") != model.is_active:
            session = async_object_session(model)
            if session is None:  # pragma: no cover - SQLAdmin always attaches it
                raise RuntimeError("model is not attached to a session")
            await session.execute(
                update(UserSession)
                .where(UserSession.user_id == model.id, UserSession.revoked_at.is_(None))
                .values(revoked_at=func.now(), revoke_reason="privileges_changed")
            )

    @action("ban", "Ban (end sessions)", "Ban selected users?")
    async def ban(self, request: Request) -> Response:
        return await run_bulk(
            self,
            request,
            lambda c, admin, pk: c.admin.set_active(
                admin=admin, user_id=pk, active=False, ip=client_of(request).ip
            ),
        )

    @action("unban", "Unban")
    async def unban(self, request: Request) -> Response:
        return await run_bulk(
            self,
            request,
            lambda c, admin, pk: c.admin.set_active(
                admin=admin, user_id=pk, active=True, ip=client_of(request).ip
            ),
        )

    @action(
        "delete-safely",
        "Delete safely",
        "Cancel active bookings of selected users and delete them?",
    )
    async def delete_safely(self, request: Request) -> Response:
        return await run_bulk(
            self,
            request,
            lambda c, admin, pk: c.admin.delete_user(
                admin=admin, user_id=pk, ip=client_of(request).ip
            ),
        )


class ResourceAdmin(ModelView, model=Resource):
    name_plural = "Resources"
    icon = "fa-solid fa-building"
    column_list = [Resource.id, Resource.name, Resource.description, Resource.created_at]
    column_searchable_list = [Resource.name]
    column_sortable_list = [Resource.id, Resource.name]
    form_columns = [Resource.name, Resource.description]

    async def after_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        await container_of(request).cache.invalidate(RESOURCES_NS, slots_ns(model.id))

    async def after_model_delete(self, model: Any, request: Request) -> None:
        await container_of(request).cache.invalidate(RESOURCES_NS, slots_ns(model.id))


class SlotAdmin(ModelView, model=Slot):
    name_plural = "Slots"
    icon = "fa-solid fa-calendar"
    column_list = [
        Slot.id,
        Slot.resource,
        Slot.starts_at,
        Slot.ends_at,
        Slot.capacity,
        Slot.booked_count,
    ]
    column_sortable_list = [Slot.id, Slot.starts_at, Slot.capacity, Slot.booked_count]
    column_default_sort = (Slot.starts_at, True)
    # booked_count is maintained by the booking service only.
    form_columns = [Slot.resource, Slot.starts_at, Slot.ends_at, Slot.capacity]
    can_delete = False  # see "Delete if empty"

    async def after_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        await container_of(request).cache.invalidate(slots_ns(model.resource_id))

    @action("delete-empty", "Delete if empty", "Delete selected slots without bookings?")
    async def delete_empty(self, request: Request) -> Response:
        return await run_bulk(self, request, lambda c, _, pk: c.catalog.delete_slot(pk))


class BookingAdmin(ModelView, model=Booking):
    name_plural = "Bookings"
    icon = "fa-solid fa-ticket"
    column_list = [
        Booking.id,
        Booking.user_id,
        Booking.slot_id,
        Booking.status,
        Booking.created_at,
        Booking.cancelled_at,
    ]
    column_sortable_list = [Booking.id, Booking.created_at, Booking.slot_id]
    column_default_sort = (Booking.id, True)
    column_filters = [
        StaticValuesFilter(Booking.status, [(s.value, s.value) for s in BookingStatus])
    ]
    can_create = can_edit = can_delete = False

    @action("cancel", "Cancel booking", "Cancel selected bookings and free the seats?")
    async def cancel(self, request: Request) -> Response:
        return await run_bulk(
            self, request, lambda c, admin, pk: c.bookings.cancel(booking_id=pk, actor=admin)
        )


class AuditLogAdmin(ModelView, model=AuditLog):
    name = "Audit entry"
    name_plural = "Audit log"
    icon = "fa-solid fa-shield-halved"
    column_list = [
        AuditLog.id,
        AuditLog.created_at,
        AuditLog.action,
        AuditLog.actor_id,
        AuditLog.target_type,
        AuditLog.target_id,
        AuditLog.ip,
    ]
    column_searchable_list = [AuditLog.action]
    column_sortable_list = [AuditLog.id, AuditLog.created_at, AuditLog.action]
    column_default_sort = (AuditLog.id, True)
    can_create = can_edit = can_delete = False
    page_size = 50


VIEWS: tuple[type[ModelView] | type[BaseView], ...] = (
    DashboardView,
    UserAdmin,
    ResourceAdmin,
    SlotAdmin,
    BookingAdmin,
    AuditLogAdmin,
)


def setup_admin(app: FastAPI, container: Container) -> Admin:
    admin = Admin(
        app,
        session_maker=container.db.primary.session_factory,
        base_url=ADMIN_PATH,
        title="Slot Booking Admin",
        templates_dir=str(TEMPLATES_DIR),
        middlewares=[Middleware(SameOriginMiddleware)],
        authentication_backend=AdminAuth(container),
        audit_backend=PanelAudit(container),
    )
    admin.admin.state.container = container
    for view in VIEWS:
        if issubclass(view, ModelView):
            admin.add_model_view(view)
        else:
            admin.add_base_view(view)
    return admin
