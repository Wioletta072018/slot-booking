from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.core.config import Settings

if TYPE_CHECKING:
    from sentry_sdk.transport import Transport
    from sentry_sdk.types import Breadcrumb, BreadcrumbHint, Event, Hint

_SECRET_IN_TEXT = re.compile(
    r"(token|password|secret|authorization|bearer)([\"']?\s*[=:]\s*[\"']?|\s+)[^\s&\"',;]+",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_BEARER = re.compile(r"\bbearer\s+\S+", re.IGNORECASE)
_JWT = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*")
_REFRESH = re.compile(r"\brt_[\w-]{16,}")


def init_sentry(settings: Settings, transport: Transport | None = None) -> bool:
    if settings.sentry_dsn is None:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.sentry_dsn.get_secret_value(),
        environment=settings.environment,
        release=settings.git_commit,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        transport=transport,
        send_client_reports=False,
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {
                "request": {
                    "mode": "allowlist",
                    "terms": ["accept", "content-type", "content-length", "user-agent", "host"],
                }
            },
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "database_query_data": False,
            "stack_frame_variables": False,
        },
        before_send=_scrub_event,
        before_breadcrumb=_scrub_breadcrumb,
    )
    return True


def scrub_text(text: str) -> str:
    text = _BEARER.sub("Bearer [Filtered]", text)
    text = _JWT.sub("[jwt]", text)
    text = _REFRESH.sub("[refresh-token]", text)
    text = _SECRET_IN_TEXT.sub(r"\1\2[Filtered]", text)
    return _EMAIL.sub("[email]", text)


def _scrub_event(event: Event, _hint: Hint) -> Event:
    request: Any = event.get("request")
    if isinstance(request, dict):
        request.pop("query_string", None)
        request.pop("data", None)
        request.pop("cookies", None)
        request.pop("env", None)
        if isinstance(request.get("url"), str):
            request["url"] = request["url"].split("?", 1)[0]
    event.pop("user", None)
    logentry: Any = event.get("logentry")
    if isinstance(logentry, dict):
        for key in ("message", "formatted"):
            if isinstance(logentry.get(key), str):
                logentry[key] = scrub_text(logentry[key])
        logentry.pop("params", None)
    exceptions: Any = event.get("exception") or {}
    for exception in exceptions.get("values") or []:
        if isinstance(exception.get("value"), str):
            exception["value"] = scrub_text(exception["value"])
    return event


def _scrub_breadcrumb(crumb: Breadcrumb, _hint: BreadcrumbHint) -> Breadcrumb | None:
    if isinstance(crumb.get("message"), str):
        crumb["message"] = scrub_text(crumb["message"])
    data: Any = crumb.get("data")
    if isinstance(data, dict):
        if isinstance(data.get("url"), str):
            data["url"] = data["url"].split("?", 1)[0]
        data.pop("http.query", None)
        data.pop("db.params", None)
    return crumb
