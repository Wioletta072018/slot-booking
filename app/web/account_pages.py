from __future__ import annotations

import json
import re
from typing import Annotated

import segno
from fastapi import APIRouter, Depends
from starlette.responses import Response

from app.core import totp
from app.core.errors import AppError, InvalidOtpError
from app.core.passwords import MAX_LENGTH, MIN_LENGTH
from app.services.auth import Principal
from app.web.auth_pages import CODE, sentence
from app.web.messages import error_key, error_text, explain
from app.web.page import Page, get_page, safe_next, sign_in_url

router = APIRouter(include_in_schema=False, tags=["web"])
PageDep = Annotated[Page, Depends(get_page)]
BASE32 = re.compile(r"[A-Z2-7]{16,64}")


def _signed_in(page: Page, back: str = "/account") -> Principal | Response:
    """For form posts: a sign-in page if the session has ended meanwhile."""
    return page.user if page.user is not None else page.redirect(sign_in_url(back))


async def _account(
    page: Page,
    *,
    status: int = 200,
    change_error: str | None = None,
    delete_error: str | None = None,
    error: str | None = None,
) -> Response:
    user = page.require_user()
    profile = await page.container.auth.get_user(user.user_id)
    return page.render(
        "account.html",
        status=status,
        profile=profile,
        change_error=change_error,
        delete_error=delete_error,
        error=error,
        min_length=MIN_LENGTH,
    )


@router.get("/account")
async def account(page: PageDep, error: str = "") -> Response:
    return await _account(page, error=error_text(error))


@router.post("/account/password")
async def change_password(page: PageDep) -> Response:
    form = await page.form()
    user = _signed_in(page)
    if isinstance(user, Response):
        return user
    new = form.get("new_password", "")[: MAX_LENGTH + 1]
    if new != form.get("confirm", ""):
        return await _account(page, status=422, change_error="The new passwords don't match.")
    try:
        await page.container.account.change_password(
            user, form.get("current_password", "")[:MAX_LENGTH], new, page.client
        )
    except AppError as exc:
        message = sentence(exc.detail) if exc.code == "weak_password" else explain(exc)
        if exc.code == "invalid_credentials":
            message = "The current password is wrong."
        return await _account(page, status=exc.status_code, change_error=message)
    return page.redirect("/account?notice=password_changed")


@router.post("/account/verification")
async def resend_verification(page: PageDep) -> Response:
    form = await page.form()
    back = safe_next(form.get("back"), "/account")
    user = _signed_in(page, back)
    if isinstance(user, Response):
        return user
    joiner = "&" if "?" in back else "?"
    try:
        await page.container.account.resend_verification(user)
    except AppError as exc:
        return page.redirect(f"{back}{joiner}error={error_key(exc)}")
    return page.redirect(f"{back}{joiner}notice=verification_sent")


def _setup_page(
    page: Page, secret: str, *, status: int = 200, error: str | None = None
) -> Response:
    user = page.require_user()
    uri = totp.provisioning_uri(
        secret, account=user.email, issuer=page.container.settings.web_title
    )
    qr = segno.make(uri, error="m").svg_inline(
        scale=5,
        border=2,
        dark="#18243b",
        light="#ffffff",
        title="QR code for your authenticator app",
    )
    grouped = " ".join(secret[i : i + 4] for i in range(0, len(secret), 4))
    return page.render(
        "two_factor.html",
        status=status,
        step="setup",
        qr=qr,
        secret=secret,
        grouped=grouped,
        uri=uri,
        error=error,
    )


@router.get("/account/two-factor")
async def two_factor(page: PageDep) -> Response:
    user = page.require_user()
    profile = await page.container.auth.get_user(user.user_id)
    if profile.mfa_enabled:
        return page.redirect("/account")
    return page.render("two_factor.html", step="intro", error=None)


@router.post("/account/two-factor")
async def two_factor_start(page: PageDep) -> Response:
    await page.form()
    user = _signed_in(page, "/account/two-factor")
    if isinstance(user, Response):
        return user
    try:
        setup = await page.container.auth.start_mfa_setup(user)
    except AppError as exc:
        return page.redirect(f"/account?error={error_key(exc)}")
    return _setup_page(page, setup.secret)


@router.post("/account/two-factor/enable")
async def two_factor_enable(page: PageDep) -> Response:
    form = await page.form()
    user = _signed_in(page, "/account/two-factor")
    if isinstance(user, Response):
        return user
    secret = form.get("secret", "")
    if not BASE32.fullmatch(secret):
        return page.redirect("/account/two-factor")
    entered = re.sub(r"\s", "", form.get("code", ""))[:12]
    if not CODE.fullmatch(entered):
        return _setup_page(page, secret, status=422, error="Enter the 6 digits from the app.")
    try:
        await page.container.auth.enable_mfa(user, entered, page.client)
    except InvalidOtpError as exc:
        return _setup_page(page, secret, status=401, error=explain(exc))
    except AppError as exc:
        return page.redirect(f"/account?error={error_key(exc)}")
    return page.redirect("/account?notice=mfa_on")


@router.get("/account/export")
async def export(page: PageDep) -> Response:
    user = page.require_user()
    data = await page.container.account.export(user)
    return page.finish(
        Response(
            json.dumps(data, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={
                "Content-Disposition": 'attachment; filename="my-data.json"',
                "Cache-Control": "no-store",
            },
        )
    )


@router.post("/account/sign-out-everywhere")
async def sign_out_everywhere(page: PageDep) -> Response:
    await page.form()
    user = _signed_in(page)
    if isinstance(user, Response):
        return user
    await page.container.auth.logout_all(user, page.client)
    page.end_session()
    return page.redirect("/signin?notice=signed_out_everywhere")


@router.post("/account/delete")
async def delete_account(page: PageDep) -> Response:
    form = await page.form()
    user = _signed_in(page)
    if isinstance(user, Response):
        return user
    if form.get("confirm") != "yes":
        return await _account(
            page, status=422, delete_error="Tick the box to confirm that you want this."
        )
    try:
        await page.container.account.delete_account(
            user, form.get("password", "")[:MAX_LENGTH], page.client
        )
    except AppError as exc:
        message = "The password is wrong." if exc.code == "invalid_credentials" else explain(exc)
        return await _account(page, status=exc.status_code, delete_error=message)
    page.end_session()
    return page.redirect("/?notice=account_deleted")
