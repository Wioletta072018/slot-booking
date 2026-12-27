from __future__ import annotations

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select

from app.core import totp
from app.core.config import Settings
from app.db.engine import Database
from app.main import create_app
from app.models import Booking, BookingStatus, OutboxEmail, Resource, Slot, User, UserSession
from app.web.booking_pages import seat_dots
from app.web.page import Signer, safe_next
from tests.conftest import PASSWORD, AuthUser, SlotFactory, UserFactory, login
from tests.fakes import MemoryMailer

NEW_PASSWORD = "a-brand-new-passphrase"


class Browser:
    """A browser of the web pages: keeps cookies, sends the CSRF token with forms."""

    def __init__(self, client: AsyncClient) -> None:
        self.client = client

    @property
    def cookies(self) -> Any:
        return self.client.cookies

    async def get(self, url: str, **kwargs: Any) -> Response:
        return await self.client.get(url, headers={"accept": "text/html"}, **kwargs)

    async def post(self, url: str, data: dict[str, str] | None = None, **headers: str) -> Response:
        if "sb_csrf" not in self.client.cookies:
            await self.get("/signin")
        form = {"csrf": self.client.cookies["sb_csrf"], **(data or {})}
        return await self.client.post(
            url, data=form, headers={"sec-fetch-site": "same-origin", **headers}
        )

    async def sign_in(self, email: str, password: str = PASSWORD, next_url: str = "/") -> Response:
        resp = await self.post("/signin", {"email": email, "password": password, "next": next_url})
        assert resp.status_code == 303, resp.text
        return resp


BrowserFactory = Callable[[], Awaitable[Browser]]


@pytest.fixture
async def browsers(app: Any) -> AsyncIterator[BrowserFactory]:
    clients: list[AsyncClient] = []

    async def make() -> Browser:
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        clients.append(client)
        return Browser(client)

    yield make
    for client in clients:
        await client.aclose()


@pytest.fixture
async def browser(browsers: BrowserFactory) -> Browser:
    return await browsers()


def text_of(resp: Response) -> str:
    return re.sub(r"<[^>]+>", "", resp.text)


def day_of(slot: Slot) -> str:
    return slot.starts_at.astimezone(UTC).date().isoformat()


async def deliver(app: Any) -> None:
    await app.state.container.outbox.run_once()


# --- the pages and their headers -------------------------------------------------


async def test_catalogue_is_public_and_locked_down(
    browser: Browser, resource: Resource, slot: Slot
) -> None:
    resp = await browser.get("/")
    assert resp.status_code == 200
    assert resource.name in resp.text
    assert "Next free:" in resp.text
    csp = resp.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith("sb_csrf=")
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie

    page = await browser.get(f"/resources/{resource.id}", params={"day": day_of(slot)})
    assert page.status_code == 200
    assert "1 of 1 free" in page.text
    assert "Sign in to book" in page.text
    assert 'action="/book"' not in page.text


async def test_static_files_are_versioned(browser: Browser) -> None:
    page = await browser.get("/signin")
    css = re.search(r'href="(/static/app\.css\?v=[0-9a-f]{10})"', page.text)
    assert css is not None
    resp = await browser.client.get(css.group(1))
    assert resp.status_code == 200
    assert "immutable" in resp.headers["cache-control"]


async def test_not_found_pages(browser: Browser) -> None:
    assert (await browser.get("/resources/999999")).status_code == 404
    assert (await browser.get("/resources/abc")).status_code == 404
    page = await browser.get("/no-such-page")
    assert page.status_code == 404
    assert "Page not found" in page.text
    api = await browser.client.get("/api/v1/no-such", headers={"accept": "text/html"})
    assert api.headers["content-type"].startswith("application/json")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/bookings", "/bookings"),
        ("/resources/1?day=2030-01-01", "/resources/1?day=2030-01-01"),
        ("https://evil.example", "/"),
        ("//evil.example", "/"),
        ("/\\evil.example", "/"),
        ("/x\r\nSet-Cookie: a=b", "/"),
        (None, "/"),
    ],
)
def test_next_stays_on_this_site(value: str | None, expected: str) -> None:
    assert safe_next(value) == expected


# --- cross-site protection -------------------------------------------------------


async def test_forms_need_the_csrf_token(browser: Browser, alice: AuthUser) -> None:
    await browser.get("/signin")
    bare = await browser.client.post(
        "/signin", data={"email": alice.user.email, "password": PASSWORD}
    )
    assert bare.status_code == 403
    assert "The form expired" in bare.text

    wrong = await browser.client.post(
        "/signin", data={"email": alice.user.email, "password": PASSWORD, "csrf": "x" * 43}
    )
    assert wrong.status_code == 403

    cross_site = await browser.post(
        "/signin",
        {"email": alice.user.email, "password": PASSWORD},
        **{"sec-fetch-site": "cross-site"},
    )
    assert cross_site.status_code == 403
    assert "sb_session" not in browser.cookies


# --- sign-up, sign-in, sign-out ----------------------------------------------------


async def test_sign_up(
    browser: Browser, browsers: BrowserFactory, app: Any, mailer: MemoryMailer
) -> None:
    mismatch = await browser.post(
        "/signup", {"email": "nina@example.com", "password": PASSWORD, "confirm": PASSWORD + "x"}
    )
    assert mismatch.status_code == 422
    assert "don&#39;t match" in mismatch.text

    weak = await browser.post(
        "/signup",
        {"email": "nina@example.com", "password": "nina12345678", "confirm": "nina12345678"},
    )
    assert weak.status_code == 422
    assert "Password must not contain the e-mail." in weak.text

    bad_email = await browser.post(
        "/signup", {"email": "not-an-email", "password": PASSWORD, "confirm": PASSWORD}
    )
    assert bad_email.status_code == 422

    ok = await browser.post(
        "/signup", {"email": "Nina@Example.com", "password": PASSWORD, "confirm": PASSWORD}
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/?notice=welcome"
    session_cookie = next(
        c for c in ok.headers.get_list("set-cookie") if c.startswith("sb_session=")
    )
    assert "HttpOnly" in session_cookie
    assert "SameSite=lax" in session_cookie

    home = await browser.get("/?notice=welcome")
    assert "Your account is ready" in home.text
    assert "Confirm your e-mail" in home.text  # the banner
    assert "nina@example.com" in home.text

    await deliver(app)
    assert "/account/verify-email?token=" in mailer.last_to("nina@example.com").body

    taken = await (await browsers()).post(
        "/signup", {"email": "nina@example.com", "password": PASSWORD, "confirm": PASSWORD}
    )
    assert taken.status_code == 409
    assert "already exists" in taken.text


async def browser_for(app: Any) -> Browser:
    return Browser(AsyncClient(transport=ASGITransport(app=app), base_url="http://test"))


async def test_sign_in_and_out(browser: Browser, alice: AuthUser, db: Database) -> None:
    wrong = await browser.post("/signin", {"email": alice.user.email, "password": "nope-nope-nope"})
    assert wrong.status_code == 401
    assert "Wrong e-mail or password." in wrong.text
    assert 'value="alice@example.com"' in wrong.text  # the e-mail stays filled in

    resp = await browser.sign_in(alice.user.email, next_url="/bookings")
    assert resp.headers["location"] == "/bookings"
    page = await browser.get("/bookings")
    assert page.status_code == 200
    assert "My bookings" in page.text

    async with db.session_factory() as s:
        sessions = await s.scalar(
            select(func.count())
            .select_from(UserSession)
            .where(UserSession.user_id == alice.user.id)
        )
    assert sessions == 2  # the fixture's API session and this one

    again = await browser.get("/signin?next=/account")
    assert again.status_code == 303
    assert again.headers["location"] == "/account"

    out = await browser.post("/signout")
    assert out.status_code == 303
    assert (await browser.get("/bookings")).status_code == 303


async def test_signed_out_pages_ask_to_sign_in(browser: Browser) -> None:
    for path in ("/bookings", "/account", "/account/two-factor"):
        resp = await browser.get(path)
        assert resp.status_code == 303
        assert resp.headers["location"] == f"/signin?next={path}"


async def test_tampered_session_cookie_is_ignored(
    browser: Browser, alice: AuthUser, settings: Settings
) -> None:
    signer = Signer(settings.session_secret.get_secret_value())
    forged = f"{alice.user.id}:{alice.session_id}.not-the-signature"
    browser.cookies.set("sb_session", forged)
    resp = await browser.get("/bookings")
    assert resp.status_code == 303
    assert any(c.startswith('sb_session=""') for c in resp.headers.get_list("set-cookie"))

    # A valid signature over the API session works: sessions are the same rows.
    browser.cookies.set("sb_session", signer.sign("session", f"{alice.user.id}:{alice.session_id}"))
    assert (await browser.get("/bookings")).status_code == 200


async def test_sign_in_with_two_factor(browser: Browser, make_user: UserFactory) -> None:
    carol = await make_user(email="carol@example.com", mfa=True)
    assert carol.totp_secret is not None
    first = await browser.post(
        "/signin", {"email": carol.user.email, "password": PASSWORD, "next": "/bookings"}
    )
    assert first.status_code == 303
    assert first.headers["location"] == "/signin/code?next=/bookings"
    assert "sb_session" not in browser.cookies
    assert "sb_mfa" in browser.cookies

    form = await browser.get("/signin/code?next=/bookings")
    assert 'autocomplete="one-time-code"' in form.text

    wrong = await browser.post("/signin/code", {"code": "000000", "next": "/bookings"})
    assert wrong.status_code == 401
    assert "didn&#39;t work" in wrong.text

    ok = await browser.post(
        "/signin/code", {"code": totp.code_at(carol.totp_secret), "next": "/bookings"}
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/bookings"
    assert "sb_session" in browser.cookies
    assert "sb_mfa" not in browser.cookies


async def test_code_page_without_password_step(browser: Browser) -> None:
    resp = await browser.get("/signin/code")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/signin"
    late = await browser.post("/signin/code", {"code": "123456"})
    assert late.headers["location"] == "/signin?error=challenge_expired"


# --- booking ---------------------------------------------------------------------


async def test_book_and_cancel(
    browser: Browser, alice: AuthUser, resource: Resource, slot: Slot, db: Database
) -> None:
    await browser.sign_in(alice.user.email)
    page = await browser.get(f"/resources/{resource.id}", params={"day": day_of(slot)})
    key = re.search(r'name="idempotency_key" value="([^"]+)"', page.text)
    assert key is not None
    form = {
        "resource_id": str(resource.id),
        "slot_id": str(slot.id),
        "day": day_of(slot),
        "idempotency_key": key.group(1),
    }

    booked = await browser.post("/book", form)
    assert booked.status_code == 303
    location = booked.headers["location"]
    assert re.fullmatch(r"/bookings\?booked=\d+", location)
    # A double click sends the same key: the same booking, not a second one or an error.
    again = await browser.post("/book", form)
    assert again.headers["location"] == location

    mine = await browser.get(location)
    assert "Booked. See you there." in mine.text
    assert resource.name in mine.text
    assert "Cancel booking" in mine.text
    after = await browser.get(f"/resources/{resource.id}", params={"day": day_of(slot)})
    assert "Your seat" in after.text

    other_key = await browser.post("/book", {**form, "idempotency_key": "web:" + "b" * 22})
    assert other_key.headers["location"].endswith("error=already_booked")
    message = await browser.get(other_key.headers["location"])
    assert "You already have a booking for this time." in message.text

    booking_id = location.split("=")[1]
    cancelled = await browser.post(f"/bookings/{booking_id}/cancel")
    assert cancelled.headers["location"] == "/bookings?notice=cancelled"
    async with db.session_factory() as s:
        status = await s.scalar(select(Booking.status).where(Booking.id == int(booking_id)))
        seats = await s.scalar(select(Slot.booked_count).where(Slot.id == slot.id))
    assert status is BookingStatus.CANCELLED
    assert seats == 0


async def test_full_slot_and_signed_out_booking(
    browsers: BrowserFactory, alice: AuthUser, bob: AuthUser, resource: Resource, slot: Slot
) -> None:
    form = {"resource_id": str(resource.id), "slot_id": str(slot.id), "day": day_of(slot)}
    anonymous = await browsers()
    resp = await anonymous.post("/book", form)
    assert resp.headers["location"].startswith("/signin?next=/resources/")

    first, second = await browsers(), await browsers()
    await first.sign_in(alice.user.email)
    await second.sign_in(bob.user.email)
    assert (await first.post("/book", form)).headers["location"].startswith("/bookings?booked=")
    full = await second.post("/book", form)
    assert full.headers["location"].endswith("error=slot_full")
    page = await second.get(f"/resources/{resource.id}", params={"day": day_of(slot)})
    assert "Full" in page.text


async def test_cancel_only_own_bookings_even_as_admin(
    browsers: BrowserFactory,
    alice: AuthUser,
    resource: Resource,
    slot: Slot,
    make_user: UserFactory,
) -> None:
    owner = await browsers()
    await owner.sign_in(alice.user.email)
    booked = await owner.post(
        "/book", {"resource_id": str(resource.id), "slot_id": str(slot.id), "day": day_of(slot)}
    )
    booking_id = booked.headers["location"].split("=")[1]

    boss = await make_user(email="boss@example.com", is_admin=True, mfa=False)
    admin = await browsers()
    await admin.sign_in(boss.user.email)
    resp = await admin.post(f"/bookings/{booking_id}/cancel")
    assert resp.headers["location"] == "/bookings?error=booking_not_found"
    nav = await admin.get("/")
    assert 'href="/admin"' in nav.text


async def test_booking_needs_confirmed_email_when_required(
    settings: Settings, db: Database, redis: Any, resource: Resource, slot: Slot, alice: AuthUser
) -> None:
    strict = settings.model_copy(update={"email_verification_required": True})
    application = create_app(strict, database=db, redis=redis, mailer=MemoryMailer())
    async with LifespanManager(application):
        browser = await browser_for(application)
        await browser.sign_in(alice.user.email)
        resp = await browser.post(
            "/book", {"resource_id": str(resource.id), "slot_id": str(slot.id), "day": day_of(slot)}
        )
        assert resp.headers["location"].endswith("error=email_not_verified")
        page = await browser.get(resp.headers["location"])
        assert "You can book once it's confirmed." in page.text
        assert "Confirm your e-mail first" in page.text
        await browser.client.aclose()


def test_seat_dots() -> None:
    def slot(capacity: int, booked: int) -> Any:
        return type("S", (), {"capacity": capacity, "booked_count": booked})()

    assert seat_dots(slot(3, 1), mine=False) == ["taken", "free", "free"]
    assert seat_dots(slot(3, 1), mine=True) == ["mine", "free", "free"]
    big = seat_dots(slot(30, 1), mine=False)
    assert len(big) == 12
    assert big.count("taken") == 1  # one seat taken never looks empty
    assert seat_dots(slot(30, 30), mine=False).count("free") == 0


# --- account -----------------------------------------------------------------------


async def test_change_password(browser: Browser, alice: AuthUser, client: AsyncClient) -> None:
    await browser.sign_in(alice.user.email)
    wrong = await browser.post(
        "/account/password",
        {
            "current_password": "nope-nope-nope",
            "new_password": NEW_PASSWORD,
            "confirm": NEW_PASSWORD,
        },
    )
    assert wrong.status_code == 401
    assert "The current password is wrong." in wrong.text

    ok = await browser.post(
        "/account/password",
        {"current_password": PASSWORD, "new_password": NEW_PASSWORD, "confirm": NEW_PASSWORD},
    )
    assert ok.headers["location"] == "/account?notice=password_changed"
    assert (await browser.get("/account")).status_code == 200  # this session stays
    api = await client.get("/api/v1/users/me", headers=alice.headers)
    assert api.status_code == 401  # the other one has ended
    await login(client, alice.user.email, NEW_PASSWORD)


async def test_turn_on_two_factor(browser: Browser, alice: AuthUser, db: Database) -> None:
    await browser.sign_in(alice.user.email)
    intro = await browser.get("/account/two-factor")
    assert "Set it up" in intro.text
    setup = await browser.post("/account/two-factor")
    assert setup.status_code == 200
    assert "<svg" in setup.text  # the QR code, drawn here: nothing loads from elsewhere
    secret = re.search(r'name="secret" value="([A-Z2-7]+)"', setup.text)
    assert secret is not None

    wrong = await browser.post(
        "/account/two-factor/enable", {"secret": secret.group(1), "code": "000000"}
    )
    assert wrong.status_code == 401
    assert "<svg" in wrong.text

    ok = await browser.post(
        "/account/two-factor/enable",
        {"secret": secret.group(1), "code": totp.code_at(secret.group(1))},
    )
    assert ok.headers["location"] == "/account?notice=mfa_on"
    async with db.session_factory() as s:
        user = await s.get(User, alice.user.id)
    assert user is not None
    assert user.mfa_enabled
    account = await browser.get("/account")
    assert "On. Signing in asks for a code" in account.text
    assert (await browser.get("/account/two-factor")).status_code == 303


async def test_resend_confirmation(
    browser: Browser, alice: AuthUser, app: Any, mailer: MemoryMailer
) -> None:
    await browser.sign_in(alice.user.email)
    resp = await browser.post("/account/verification", {"back": "/bookings"})
    assert resp.headers["location"] == "/bookings?notice=verification_sent"
    await deliver(app)
    assert "verify-email?token=" in mailer.last_to(alice.user.email).body
    hostile = await browser.post("/account/verification", {"back": "https://evil.example"})
    assert hostile.headers["location"].startswith("/account?")


async def test_export_and_sign_out_everywhere(
    browser: Browser, alice: AuthUser, client: AsyncClient
) -> None:
    await browser.sign_in(alice.user.email)
    export = await browser.get("/account/export")
    assert export.status_code == 200
    assert export.headers["content-disposition"] == 'attachment; filename="my-data.json"'
    assert export.json()["user"]["email"] == alice.user.email

    out = await browser.post("/account/sign-out-everywhere")
    assert out.headers["location"] == "/signin?notice=signed_out_everywhere"
    assert (await client.get("/api/v1/users/me", headers=alice.headers)).status_code == 401
    assert (await browser.get("/account")).status_code == 303


async def test_delete_account(
    browser: Browser, alice: AuthUser, resource: Resource, slot: Slot, db: Database
) -> None:
    await browser.sign_in(alice.user.email)
    await browser.post(
        "/book", {"resource_id": str(resource.id), "slot_id": str(slot.id), "day": day_of(slot)}
    )
    unticked = await browser.post("/account/delete", {"password": PASSWORD})
    assert unticked.status_code == 422
    wrong = await browser.post("/account/delete", {"password": "nope-nope-nope", "confirm": "yes"})
    assert wrong.status_code == 401
    assert "The password is wrong." in wrong.text

    ok = await browser.post("/account/delete", {"password": PASSWORD, "confirm": "yes"})
    assert ok.headers["location"] == "/?notice=account_deleted"
    async with db.session_factory() as s:
        assert await s.get(User, alice.user.id) is None
        assert await s.scalar(select(Slot.booked_count).where(Slot.id == slot.id)) == 0


async def test_forgot_password(
    browser: Browser, alice: AuthUser, app: Any, mailer: MemoryMailer, db: Database
) -> None:
    sent = await browser.post("/forgot-password", {"email": alice.user.email})
    assert sent.status_code == 200
    assert "If there's an account for" in sent.text
    unknown = await browser.post("/forgot-password", {"email": "nobody@example.com"})
    assert unknown.status_code == 200  # the same answer: accounts aren't revealed
    await deliver(app)
    assert "/account/reset-password?token=" in mailer.last_to(alice.user.email).body
    async with db.session_factory() as s:
        to_nobody = await s.scalar(
            select(func.count())
            .select_from(OutboxEmail)
            .where(OutboxEmail.recipient == "nobody@example.com")
        )
    assert to_nobody == 0


# --- time zones and switches -------------------------------------------------------


async def test_times_in_the_browser_time_zone(
    browser: Browser, resource: Resource, make_slot: SlotFactory
) -> None:
    start = (datetime.now(UTC) + timedelta(days=3)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    await make_slot(starts_at=start)
    day = start.date().isoformat()
    utc = await browser.get(f"/resources/{resource.id}", params={"day": day})
    assert "12:00–13:00" in text_of(utc)
    assert "Times are shown in UTC." in utc.text

    browser.cookies.set("sb_tz", "Asia/Tokyo")
    tokyo = await browser.get(f"/resources/{resource.id}", params={"day": day})
    assert "21:00–22:00" in text_of(tokyo)
    assert "Asia/Tokyo" in tokyo.text

    browser.cookies.set("sb_tz", "../../etc/passwd")
    assert "Times are shown in UTC." in (await browser.get("/")).text


async def test_web_pages_can_be_turned_off(settings: Settings, db: Database, redis: Any) -> None:
    api_only = settings.model_copy(update={"web_enabled": False})
    application = create_app(api_only, database=db, redis=redis, mailer=MemoryMailer())
    async with LifespanManager(application):
        browser = await browser_for(application)
        root = await browser.get("/")
        assert root.status_code in (302, 307)
        assert root.headers["location"] == "/docs"
        assert (await browser.get("/signin")).status_code == 404
        # E-mails link to these pages, so they stay.
        assert (
            await browser.get("/account/reset-password", params={"token": "x" * 43})
        ).status_code == 200
        await browser.client.aclose()


async def test_metrics_label_web_routes(app: Any) -> None:
    from app.api.middleware import RouteLabeler

    label = RouteLabeler(app, prefixes=("/admin", "/static"))
    assert label("/resources/42") == "/resources/{resource_id}"
    assert label("/bookings/7/cancel") == "/bookings/{booking_id}/cancel"
    assert label("/static/app.css") == "/static/*"
    assert label("/") == "/"
