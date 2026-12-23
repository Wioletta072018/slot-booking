from __future__ import annotations

import re
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends
from pydantic import ValidationError
from starlette.responses import Response

from app.core.errors import AppError, InvalidOtpError, InvalidTokenError
from app.core.passwords import MAX_LENGTH, MIN_LENGTH, password_problem
from app.core.ratelimit import Rate
from app.schemas.auth import MfaChallenge, UserCreate
from app.web.messages import error_text, explain
from app.web.page import Page, get_page, safe_next

router = APIRouter(include_in_schema=False, tags=["web"])
# Pages that e-mails link to: there even with WEB_ENABLED=false.
link_router = APIRouter(include_in_schema=False, tags=["web"])
PageDep = Annotated[Page, Depends(get_page)]
CODE = re.compile(r"\d{6}")
TOKEN_MAX = 128


def sentence(text: str) -> str:
    text = text.strip().rstrip(".")
    return text[:1].upper() + text[1:] + "."


async def _limit(page: Page, name: str, rate: Rate) -> None:
    """Shares the budget with the API endpoint of the same name."""
    await page.container.limiter.check(name, page.client.ip or "unknown", rate)


def _login_rate(page: Page) -> Rate:
    return Rate(page.container.settings.login_rate_per_minute, 60)


# --- sign-in ---------------------------------------------------------------------


@router.get("/signin")
async def signin_form(page: PageDep, next: str = "/", error: str = "") -> Response:
    target = safe_next(next)
    if page.user is not None:
        return page.redirect(target)
    return page.render("signin.html", next=target, email="", error=error_text(error))


@router.post("/signin")
async def signin(page: PageDep) -> Response:
    form = await page.form()
    target = safe_next(form.get("next"))
    email = form.get("email", "")[:320]
    try:
        await _limit(page, "login", _login_rate(page))
        result = await page.container.auth.login_web(
            email, form.get("password", "")[:MAX_LENGTH], page.client
        )
    except AppError as exc:
        return page.render(
            "signin.html", status=exc.status_code, next=target, email=email, error=explain(exc)
        )
    if isinstance(result, MfaChallenge):
        page.keep_challenge(result.mfa_token, result.expires_in)
        return page.redirect("/signin/code?next=" + quote(target, safe="/"))
    page.start_session(result)
    return page.redirect(target)


@router.get("/signin/code")
async def code_form(page: PageDep, next: str = "/") -> Response:
    if page.challenge() is None:
        return page.redirect("/signin")
    return page.render("code.html", next=safe_next(next), error=None)


@router.post("/signin/code")
async def code(page: PageDep) -> Response:
    form = await page.form()
    target = safe_next(form.get("next"))
    challenge = page.challenge()
    if challenge is None:
        return page.redirect("/signin?error=challenge_expired")
    entered = re.sub(r"\s", "", form.get("code", ""))[:12]
    if not CODE.fullmatch(entered):
        return page.render(
            "code.html", status=422, next=target, error="Enter the 6 digits from the app."
        )
    try:
        await _limit(page, "login", _login_rate(page))
        session = await page.container.auth.complete_mfa_web(challenge, entered, page.client)
    except InvalidOtpError as exc:
        return page.render("code.html", status=401, next=target, error=explain(exc))
    except InvalidTokenError:
        page.drop_challenge()
        return page.redirect("/signin?error=challenge_expired")
    except AppError as exc:
        return page.render("code.html", status=exc.status_code, next=target, error=explain(exc))
    page.start_session(session)
    return page.redirect(target)


@router.post("/signout")
async def signout(page: PageDep) -> Response:
    await page.form()
    if page.user is not None:
        await page.container.auth.end_session(page.user.session_id)
    page.end_session()
    return page.redirect("/?notice=signed_out")


# --- sign-up ---------------------------------------------------------------------


@router.get("/signup")
async def signup_form(page: PageDep) -> Response:
    if page.user is not None:
        return page.redirect("/")
    return page.render("signup.html", email="", error=None, min_length=MIN_LENGTH)


@router.post("/signup")
async def signup(page: PageDep) -> Response:
    form = await page.form()
    email = form.get("email", "").strip()[:320]
    password = form.get("password", "")[: MAX_LENGTH + 1]

    def again(error: str, status: int) -> Response:
        return page.render(
            "signup.html", status=status, email=email, error=error, min_length=MIN_LENGTH
        )

    if password != form.get("confirm", ""):
        return again("The passwords don't match.", 422)
    problem = password_problem(password, email)
    if problem:
        return again(sentence(problem), 422)
    try:
        data = UserCreate(email=email, password=password)
    except ValidationError:
        return again("Enter a valid e-mail address.", 422)
    try:
        await _limit(page, "register", Rate(page.container.settings.register_rate_per_hour, 3600))
        await page.container.auth.register(data, page.client)
        result = await page.container.auth.login_web(data.email, password, page.client)
    except AppError as exc:
        return again(explain(exc), exc.status_code)
    if isinstance(result, MfaChallenge):  # pragma: no cover - a new account has no 2FA
        return page.redirect("/signin")
    page.start_session(result)
    return page.redirect("/?notice=welcome")


# --- forgotten password and e-mail links -----------------------------------------


@router.get("/forgot-password")
async def forgot_form(page: PageDep) -> Response:
    return page.render("forgot.html", sent=False, email="", error=None)


@router.post("/forgot-password")
async def forgot(page: PageDep) -> Response:
    form = await page.form()
    email = form.get("email", "").strip()[:320]
    if "@" not in email:
        return page.render(
            "forgot.html", status=422, sent=False, email=email, error="Enter your e-mail address."
        )
    try:
        await _limit(page, "account", _login_rate(page))
        await page.container.account.request_password_reset(email, page.client)
    except AppError as exc:
        return page.render(
            "forgot.html", status=exc.status_code, sent=False, email=email, error=explain(exc)
        )
    return page.render("forgot.html", sent=True, email=email, error=None)


@link_router.get("/account/verify-email")
async def verify_email_form(page: PageDep, token: str = "") -> Response:
    if not token or len(token) > TOKEN_MAX:
        return page.render(
            "verify_email.html",
            status=400,
            scripts=False,
            token="",
            done=False,
            error="The link is incomplete. Open it from the e-mail again.",
        )
    return page.render("verify_email.html", scripts=False, token=token, done=False, error=None)


@link_router.post("/account/verify-email")
async def verify_email(page: PageDep) -> Response:
    form = await page.form()
    token = form.get("token", "")[:TOKEN_MAX]
    try:
        await _limit(page, "account", _login_rate(page))
        await page.container.account.verify_email(token, page.client)
    except AppError as exc:
        response = page.render(
            "verify_email.html",
            status=exc.status_code,
            scripts=False,
            token="",
            done=False,
            error=explain(exc),
        )
        response.headers.update(exc.headers)
        return response
    return page.render("verify_email.html", scripts=False, token="", done=True, error=None)


@link_router.get("/account/reset-password")
async def reset_form(page: PageDep, token: str = "") -> Response:
    if not token or len(token) > TOKEN_MAX:
        return page.render(
            "reset_password.html",
            status=400,
            scripts=False,
            token="",
            done=False,
            error="The link is incomplete. Open it from the e-mail again.",
            min_length=MIN_LENGTH,
        )
    return page.render(
        "reset_password.html",
        scripts=False,
        token=token,
        done=False,
        error=None,
        min_length=MIN_LENGTH,
    )


@link_router.post("/account/reset-password")
async def reset(page: PageDep) -> Response:
    form = await page.form()
    token = form.get("token", "")[:TOKEN_MAX]
    password = form.get("password", "")[: MAX_LENGTH + 1]

    def again(error: str, status: int, *, keep_token: bool = True) -> Response:
        return page.render(
            "reset_password.html",
            status=status,
            scripts=False,
            token=token if keep_token else "",
            done=False,
            error=error,
            min_length=MIN_LENGTH,
        )

    if password != form.get("confirm", ""):
        return again("The passwords don't match.", 422)
    try:
        await _limit(page, "account", _login_rate(page))
        await page.container.account.reset_password(token, password, page.client)
    except AppError as exc:
        if exc.status_code == 422:
            return again(sentence(exc.detail), 422)
        response = again(explain(exc), exc.status_code, keep_token=False)
        response.headers.update(exc.headers)
        return response
    return page.render(
        "reset_password.html",
        scripts=False,
        token="",
        done=True,
        error=None,
        min_length=MIN_LENGTH,
    )
