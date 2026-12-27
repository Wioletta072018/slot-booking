from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from app.bootstrap.app import create_app
from app.core.config import Settings
from app.core.logging import JsonFormatter, RequestContextFilter
from app.core.observability import init_sentry, scrub_text
from tests.conftest import AuthUser
from tests.fakes import MemoryMailer


class RecordingTransport(Transport):
    def __init__(self, options: dict[str, Any] | None = None) -> None:
        super().__init__(options)
        self.envelopes: list[Envelope] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.envelopes.append(envelope)

    def events(self) -> list[dict[str, Any]]:
        found = []
        for envelope in self.envelopes:
            for item in envelope:
                if item.type == "event":
                    found.append(json.loads(item.get_bytes()))
        return found


@pytest.fixture
def sentry(settings: Settings) -> Iterator[tuple[RecordingTransport, Settings]]:
    transport = RecordingTransport()
    configured = settings.model_copy(
        update={
            "sentry_dsn": SecretStr("https://public@o0.ingest.sentry.io/1"),
            "git_commit": "abc123",
        }
    )
    yield transport, configured
    sentry_sdk.init()  # no DSN: reporting off again


async def test_unhandled_error_reaches_sentry_without_personal_data(
    sentry: tuple[RecordingTransport, Settings],
    db: Any,
    redis: Any,
    alice: AuthUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport, settings = sentry
    application = create_app(settings, database=db, redis=redis, mailer=MemoryMailer())
    assert init_sentry(settings, transport=transport)

    # Built at run time: the source line itself is sent as context and must not match.
    password, token, address = "hunter" + "22", "SECRET" + "TOKEN", "bob" + "@example.com"

    async def explode(*_: Any) -> None:
        raise RuntimeError(f"smtp said: password={password} for {address} token={token}")

    monkeypatch.setattr(application.state.container.account, "change_password", explode)
    async with (
        LifespanManager(application),
        AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client,
    ):
        resp = await client.post(
            "/api/v1/auth/password/change?token=QUERYSECRET",
            json={"current_password": "my-old-password!", "new_password": "my-new-password!"},
            headers={
                **alice.headers,
                "X-Forwarded-For": "203.0.113.50",
                "Cookie": "session=COOKIESECRET",
                "X-Request-ID": "req-42",
            },
        )
    assert resp.status_code == 500
    assert resp.json()["request_id"] == "req-42"
    sentry_sdk.flush()

    events = transport.events()
    assert events, "no event was sent"
    errors = [e for e in events if e.get("exception")]
    assert len(errors) == 1  # the logged error and the capture are one event
    event = errors[0]
    assert event["tags"]["request_id"] == "req-42"
    assert event["release"] == "abc123"
    assert event["environment"] == "test"
    assert event["exception"]["values"][-1]["type"] == "RuntimeError"

    payload = json.dumps(events)
    for leaked in (
        password,
        address,
        token,
        "QUERYSECRET",
        "COOKIESECRET",
        "my-old-password",
        "my-new-password",
        "203.0.113.50",
        alice.token,
        "alice@example.com",
    ):
        assert leaked not in payload, leaked


def test_reporting_is_off_without_dsn(settings: Settings) -> None:
    assert init_sentry(settings) is False


def test_scrub_text() -> None:
    assert scrub_text("token=abc&x=1") == "token=[Filtered]&x=1"
    assert scrub_text('{"password": "p4ss"}') == '{"password": "[Filtered]"}'
    assert "eyJhbGc" not in scrub_text("Authorization: Bearer eyJhbGc.eyJzdWIi.c2ln")
    assert scrub_text("bad jwt eyJhbGc.eyJzdWIi.c2ln here") == "bad jwt [jwt] here"
    assert scrub_text("rt_" + "A" * 40) == "[refresh-token]"
    assert scrub_text("mail to a.b+c@example.co.uk failed") == "mail to [email] failed"


async def test_logs_carry_request_and_user_id(
    client: AsyncClient, alice: AuthUser, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.access")
    for handler in (caplog.handler,):
        handler.addFilter(RequestContextFilter())
    resp = await client.get("/api/v1/users/me", headers={**alice.headers, "X-Request-ID": "r-1"})
    assert resp.status_code == 200
    record = next(r for r in caplog.records if "/api/v1/users/me" in r.getMessage())
    line = json.loads(JsonFormatter().format(record))
    assert line["request_id"] == "r-1"
    assert line["user_id"] == alice.user.id
    assert line["status"] == 200
