from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Iterator
from email import message_from_bytes
from typing import Any

import pytest
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP, Envelope, Session
from pydantic import ValidationError
from sqlalchemy import select, update

from app.container import build_mailer
from app.core.config import Settings
from app.core.mail import Email, LogMailer, MailError, SmtpMailer
from app.core.resilience import RetryPolicy
from app.db.cluster import DatabaseCluster
from app.db.engine import Database
from app.models import OutboxEmail
from app.repositories.unit_of_work import TransactionRunner
from app.services.outbox import OutboxWorker, backoff_seconds
from tests.fakes import PERMANENT, TRANSIENT, MemoryMailer

# ----------------------------------------------------------------------- outbox worker


def runner(db: Database) -> TransactionRunner:
    return TransactionRunner(DatabaseCluster(db), RetryPolicy(1))


def worker(db: Database, mailer: Any, max_attempts: int = 3) -> OutboxWorker:
    return OutboxWorker(runner(db), mailer, interval=0.05, max_attempts=max_attempts)


async def enqueue(db: Database, *recipients: str) -> None:
    async def work(uow: Any) -> None:
        for to in recipients:
            uow.outbox.enqueue(recipient=to, subject="hello", body=f"text for {to}")

    await runner(db)(work)


async def rows(db: Database) -> list[OutboxEmail]:
    async with db.session_factory() as s:
        return list(await s.scalars(select(OutboxEmail).order_by(OutboxEmail.id)))


async def make_due(db: Database) -> None:
    async with db.session_factory() as s:
        await s.execute(update(OutboxEmail).values(next_attempt_at=OutboxEmail.created_at))
        await s.commit()


async def test_sends_and_erases_text(db: Database) -> None:
    mailer = MemoryMailer()
    await enqueue(db, "a@example.com", "b@example.com")
    assert await worker(db, mailer).run_once() == 2
    assert [e.to for e in mailer.sent] == ["a@example.com", "b@example.com"]
    assert mailer.sent[0].body == "text for a@example.com"
    stored = await rows(db)
    assert all(r.sent_at is not None and r.body == "" for r in stored)
    assert await worker(db, mailer).run_once() == 0  # nothing sent twice


async def test_transient_failure_is_retried_later(db: Database) -> None:
    mailer = MemoryMailer()
    mailer.fail_with = TRANSIENT
    await enqueue(db, "a@example.com")
    await worker(db, mailer).run_once()
    [row] = await rows(db)
    assert row.sent_at is None
    assert row.failed_at is None
    assert row.attempts == 1
    assert row.last_error == "421 try later"
    assert row.body  # kept for the retry
    assert await worker(db, mailer).run_once() == 0  # not due yet

    mailer.fail_with = None
    await make_due(db)
    assert await worker(db, mailer).run_once() == 1
    [row] = await rows(db)
    assert row.sent_at is not None
    assert row.attempts == 2


async def test_permanent_failure_gives_up_at_once(db: Database) -> None:
    mailer = MemoryMailer()
    mailer.fail_with = PERMANENT
    await enqueue(db, "gone@example.com")
    await worker(db, mailer).run_once()
    [row] = await rows(db)
    assert row.failed_at is not None
    assert row.body == ""
    assert row.attempts == 1


async def test_gives_up_after_max_attempts(db: Database) -> None:
    mailer = MemoryMailer()
    mailer.fail_with = RuntimeError("bug in a mailer")
    await enqueue(db, "a@example.com")
    for _ in range(3):
        await make_due(db)
        await worker(db, mailer, max_attempts=3).run_once()
    [row] = await rows(db)
    assert row.failed_at is not None
    assert row.attempts == 3


async def test_two_workers_do_not_send_the_same_email(db: Database) -> None:
    mailer = MemoryMailer()
    await enqueue(db, *[f"u{i}@example.com" for i in range(30)])
    await asyncio.gather(worker(db, mailer).run_once(), worker(db, mailer).run_once())
    assert len(mailer.sent) == 30
    assert len({e.to for e in mailer.sent}) == 30


async def test_claimed_email_is_leased(db: Database) -> None:
    await enqueue(db, "a@example.com")
    first = await runner(db)(lambda uow: uow.outbox.claim(limit=10, lease_seconds=60))
    again = await runner(db)(lambda uow: uow.outbox.claim(limit=10, lease_seconds=60))
    assert len(first) == 1
    assert again == []  # a worker that died mid-send leaves it for the lease time


async def test_loop_wakes_up_on_new_email(db: Database) -> None:
    mailer = MemoryMailer()
    w = OutboxWorker(runner(db), mailer, interval=60, max_attempts=3)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run(stop))
    await asyncio.sleep(0.1)
    await enqueue(db, "a@example.com")
    w.wake()
    for _ in range(50):
        if mailer.sent:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert [e.to for e in mailer.sent] == ["a@example.com"]


def test_backoff_grows_and_is_capped() -> None:
    assert 48 <= backoff_seconds(1) <= 72
    assert 96 <= backoff_seconds(2) <= 144
    assert backoff_seconds(20) <= 3600 * 1.2


# ------------------------------------------------------------------- SMTP, real server


class Recorder:
    def __init__(self) -> None:
        self.messages: list[Envelope] = []
        self.auth: list[tuple[bytes, bytes]] = []

    async def handle_RCPT(
        self, server: SMTP, session: Session, envelope: Envelope, address: str, options: Any
    ) -> str:
        if address.startswith("unknown@"):
            return "550 5.1.1 no such user"
        if address.startswith("busy@"):
            return "451 4.3.0 try again later"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server: SMTP, session: Session, envelope: Envelope) -> str:
        self.messages.append(envelope)
        return "250 Message accepted"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@pytest.fixture
def smtp_server() -> Iterator[tuple[Recorder, int]]:
    recorder = Recorder()
    port = free_port()
    controller = Controller(recorder, hostname="127.0.0.1", port=port)
    controller.start()
    try:
        yield recorder, port
    finally:
        controller.stop()


def plain_mailer(port: int) -> SmtpMailer:
    return SmtpMailer(
        host="127.0.0.1",
        port=port,
        sender="Slot Booking <no-reply@slots.example.com>",
        security="none",
        timeout=5,
    )


async def test_smtp_delivers_a_message(smtp_server: tuple[Recorder, int]) -> None:
    recorder, port = smtp_server
    await plain_mailer(port).send(
        Email("carol@example.com", "Slot Booking: hi", "Привет, link: https://x/y?token=abc\n")
    )
    [envelope] = recorder.messages
    assert envelope.mail_from == "no-reply@slots.example.com"
    assert envelope.rcpt_tos == ["carol@example.com"]
    assert isinstance(envelope.content, bytes)
    message = message_from_bytes(envelope.content)
    assert message["Subject"] == "Slot Booking: hi"
    assert message["Message-ID"].endswith("@slots.example.com>")
    assert message["Date"]
    payload = message.get_payload(decode=True)
    assert isinstance(payload, bytes)
    assert "Привет" in payload.decode(message.get_content_charset() or "utf-8")


async def test_smtp_rejected_recipient_is_permanent(smtp_server: tuple[Recorder, int]) -> None:
    _, port = smtp_server
    with pytest.raises(MailError) as caught:
        await plain_mailer(port).send(Email("unknown@example.com", "s", "b"))
    assert caught.value.permanent


async def test_smtp_temporary_rejection_is_retried(smtp_server: tuple[Recorder, int]) -> None:
    _, port = smtp_server
    with pytest.raises(MailError) as caught:
        await plain_mailer(port).send(Email("busy@example.com", "s", "b"))
    assert not caught.value.permanent


async def test_smtp_server_down_is_transient() -> None:
    with pytest.raises(MailError) as caught:
        await plain_mailer(free_port()).send(Email("a@example.com", "s", "b"))
    assert not caught.value.permanent


async def test_starttls_required_but_not_offered(smtp_server: tuple[Recorder, int]) -> None:
    _, port = smtp_server
    mailer = SmtpMailer(
        host="127.0.0.1", port=port, sender="a@example.com", security="starttls", timeout=5
    )
    with pytest.raises(MailError) as caught:
        await mailer.send(Email("a@example.com", "s", "b"))
    assert not caught.value.permanent  # never falls back to plain text


async def test_log_mailer(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.core.mail")
    await LogMailer(include_body=True).send(Email("carol@example.com", "s", "the link"))
    assert "the link" in caplog.text
    caplog.clear()
    await LogMailer(include_body=False).send(Email("carol@example.com", "s", "the link"))
    assert "the link" not in caplog.text
    assert "c***@example.com" in caplog.text


def test_mailer_choice(settings: Settings) -> None:
    assert isinstance(build_mailer(settings), LogMailer)
    smtp = settings.model_copy(update={"smtp_host": "smtp.example.com"})
    assert isinstance(build_mailer(smtp), SmtpMailer)


def test_production_mail_settings() -> None:
    strong = {
        k: f"{k}-" + "x" * 40 for k in ("jwt_signing_key", "session_secret", "data_encryption_key")
    }
    with pytest.raises(ValidationError, match="PUBLIC_URL"):
        Settings(environment="production", smtp_host="smtp.example.com", **strong)
    with pytest.raises(ValidationError, match="unencrypted"):
        Settings(
            environment="production",
            smtp_host="smtp.example.com",
            smtp_security="none",
            smtp_username="user",
            public_url="https://slots.example.com",
            **strong,
        )
    with pytest.raises(ValidationError, match="SMTP_HOST"):
        Settings(environment="production", email_verification_required=True, **strong)


def test_public_url_from_render(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://slots.onrender.com/")
    assert Settings().public_base_url == "https://slots.onrender.com"
    monkeypatch.setenv("PUBLIC_URL", "https://book.example.com")
    assert Settings().public_base_url == "https://book.example.com"


async def test_outcome_is_recorded_despite_a_busy_pool(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.errors import PoolExhaustedError
    from app.services import outbox as outbox_module

    mailer = MemoryMailer()
    await enqueue(db, "a@example.com")
    w = worker(db, mailer)
    real_tx = w._tx
    calls = {"n": 0}

    async def flaky_tx(work: Any) -> Any:
        calls["n"] += 1
        if calls["n"] in (2, 3):  # the first two attempts to record the send
            raise PoolExhaustedError()
        return await real_tx(work)

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(w, "_tx", flaky_tx)
    monkeypatch.setattr(outbox_module.asyncio, "sleep", no_sleep)
    assert await w.run_once() == 1
    [row] = await rows(db)
    assert row.sent_at is not None  # recorded on the third try: no duplicate later
    assert len(mailer.sent) == 1


def test_blank_variables_mean_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "MAIL_FROM", "SENTRY_DSN"):
        monkeypatch.setenv(name, "")
    settings = Settings()
    assert settings.smtp_host is None
    assert settings.smtp_password is None
    assert settings.sentry_dsn is None
    assert settings.mail_from == "Slot Booking <no-reply@example.com>"
