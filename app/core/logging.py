from __future__ import annotations

import contextvars
import json
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass
class RequestContext:
    """Mutable, so that a dependency can add the user id after authentication even if
    it runs with a copy of the context."""

    request_id: str
    user_id: int | None = None


request_context: contextvars.ContextVar[RequestContext | None] = contextvars.ContextVar(
    "request_context", default=None
)


def set_user_id(user_id: int) -> None:
    context = request_context.get()
    if context is not None:
        context.user_id = user_id


class RequestContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        context = request_context.get()
        if not hasattr(record, "request_id"):
            record.request_id = context.request_id if context else None
        if not hasattr(record, "user_id"):
            record.user_id = context.user_id if context else None
        return True


class JsonFormatter(logging.Formatter):
    EXTRA_FIELDS = ("request_id", "user_id", "status", "duration_ms", "method", "path")

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key in self.EXTRA_FIELDS:
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class _Marker(logging.StreamHandler):  # type: ignore[type-arg]
    """Marks our handler so that repeated configure_logging() calls replace it."""


def configure_logging(level: str, *, json_format: bool = False) -> None:
    root = logging.getLogger()
    for handler in [h for h in root.handlers if isinstance(h, _Marker)]:
        root.removeHandler(handler)
    handler = _Marker(sys.stdout)
    handler.addFilter(RequestContextFilter())
    handler.setFormatter(
        JsonFormatter()
        if json_format
        else logging.Formatter(
            "%(asctime)s %(levelname)s [%(name)s] rid=%(request_id)s uid=%(user_id)s %(message)s"
        )
    )
    root.addHandler(handler)
    root.setLevel(level.upper())
