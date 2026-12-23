from __future__ import annotations

import inspect

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles

from app.container import Container
from app.core.errors import AppError
from app.web import account_pages, auth_pages, booking_pages
from app.web.messages import explain
from app.web.page import (
    STATIC_DIR,
    FormRejected,
    Page,
    SignInRequired,
    WebConfig,
    get_page,
    sign_in_url,
)

WEB_TAG = "web"
STATIC_PATH = "/static"
API_PREFIXES = ("/api/", "/health", "/admin", "/docs", "/openapi.json", "/metrics", "/.well-known")


class CachedStatic(StaticFiles):
    """Files are linked with ?v=<content hash>, so browsers may keep them a year."""

    def file_response(self, *args: object, **kwargs: object) -> Response:
        response = super().file_response(*args, **kwargs)  # type: ignore[arg-type]
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def _is_web(request: Request) -> bool:
    route = request.scope.get("route")
    return isinstance(route, APIRoute) and WEB_TAG in route.tags


async def _page_or_fallback(request: Request) -> Page:
    """The page of an error; without the sign-in state if that is what failed."""
    try:
        return await get_page(request)
    except AppError:
        web: WebConfig = request.app.state.web
        return Page(
            request=request,
            container=request.app.state.container,
            web=web,
            user=None,
            tz=web.default_tz,
            csrf="",
            secure=request.url.scheme == "https",
        )


def setup_web(app: FastAPI, container: Container, *, pages: bool = True) -> None:
    """The pages opened from e-mail links are always there; the rest with ``pages``
    (WEB_ENABLED)."""
    app.state.web = WebConfig.create(container)
    app.mount(STATIC_PATH, CachedStatic(directory=STATIC_DIR), name="static")
    routers = [auth_pages.link_router]
    if pages:
        routers += [booking_pages.router, auth_pages.router, account_pages.router]
    for router in routers:
        app.include_router(router)
    # For metric labels (RouteLabeler): these routes are not in the OpenAPI schema.
    app.state.route_templates = sorted(
        {route.path for router in routers for route in router.routes if isinstance(route, APIRoute)}
    )

    json_app_error = app.exception_handlers[AppError]

    async def app_error(request: Request, exc: Exception) -> Response:
        if not isinstance(exc, AppError) or not _is_web(request):
            result = json_app_error(request, exc)
            return await result if inspect.isawaitable(result) else result
        page = await _page_or_fallback(request)
        response = page.render(
            "message.html",
            status=exc.status_code,
            heading="Something went wrong",
            text=explain(exc),
            link=(request.url.path, "Try again"),
        )
        response.headers.update(exc.headers)
        return response

    async def form_rejected(request: Request, _: Exception) -> Response:
        page = await _page_or_fallback(request)
        return page.render(
            "message.html",
            status=403,
            heading="The form expired",
            text="Reload the page and send the form again.",
            link=("/", "Go to the start page"),
        )

    async def sign_in_required(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, SignInRequired)  # noqa: S101 - registered for it only
        page = await _page_or_fallback(request)
        return page.redirect(sign_in_url(exc.next_url))

    async def not_found(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, HTTPException)  # noqa: S101 - registered for it only
        wants_html = "text/html" in request.headers.get("accept", "")
        if exc.status_code != 404 or not wants_html or request.url.path.startswith(API_PREFIXES):
            return await http_exception_handler(request, exc)
        page = await _page_or_fallback(request)
        return page.render(
            "message.html",
            status=404,
            heading="Page not found",
            text="There is no page at this address.",
            link=("/", "See what you can book"),
        )

    app.add_exception_handler(AppError, app_error)
    app.add_exception_handler(FormRejected, form_rejected)
    app.add_exception_handler(SignInRequired, sign_in_required)
    app.add_exception_handler(HTTPException, not_found)
