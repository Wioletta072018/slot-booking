from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm

from app.api.deps import (
    Client,
    ContainerDep,
    CurrentUser,
    limit_account,
    limit_login,
    limit_register,
)
from app.schemas.auth import (
    Accepted,
    EmailVerify,
    MfaChallenge,
    MfaCode,
    MfaSetup,
    MfaVerify,
    PasswordChange,
    PasswordConfirm,
    PasswordForgot,
    PasswordReset,
    RefreshRequest,
    TokenPair,
    UserCreate,
    UserRead,
)
from app.schemas.common import ErrorResponse

router = APIRouter(tags=["auth"])

RATE_LIMITED: dict[int | str, dict[str, Any]] = {
    429: {"model": ErrorResponse, "description": "Rate limited (see Retry-After)"}
}
UNAUTHORIZED: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}}


@router.post(
    "/auth/register",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"model": ErrorResponse}, **RATE_LIMITED},
    dependencies=[Depends(limit_register)],
)
async def register(data: UserCreate, container: ContainerDep, client: Client) -> UserRead:
    return UserRead.model_validate(await container.auth.register(data, client))


@router.post(
    "/auth/login",
    response_model=TokenPair | MfaChallenge,
    responses={**UNAUTHORIZED, 403: {"model": ErrorResponse}, **RATE_LIMITED},
    dependencies=[Depends(limit_login)],
)
async def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    container: ContainerDep,
    client: Client,
) -> TokenPair | MfaChallenge:
    """OAuth2 password flow (`username` = e-mail). Accounts with 2FA get an
    `mfa_token` instead of tokens: finish at `POST /auth/login/mfa`."""
    return await container.auth.login(form.username, form.password, client)


@router.post(
    "/auth/login/mfa",
    response_model=TokenPair,
    responses={**UNAUTHORIZED, **RATE_LIMITED},
    dependencies=[Depends(limit_login)],
)
async def login_mfa(data: MfaVerify, container: ContainerDep, client: Client) -> TokenPair:
    return await container.auth.complete_mfa(data.mfa_token, data.code, client)


@router.post(
    "/auth/refresh",
    response_model=TokenPair,
    responses={**UNAUTHORIZED, **RATE_LIMITED},
    dependencies=[Depends(limit_login)],
)
async def refresh(data: RefreshRequest, container: ContainerDep, client: Client) -> TokenPair:
    """Single-use rotation; re-using a rotated token ends the whole session."""
    return await container.auth.refresh(data.refresh_token, client)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(data: RefreshRequest, container: ContainerDep) -> Response:
    """Ends this session: its refresh *and* access tokens stop working. Always 204."""
    await container.auth.logout(data.refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/auth/logout-all", status_code=status.HTTP_204_NO_CONTENT, responses=UNAUTHORIZED)
async def logout_all(user: CurrentUser, container: ContainerDep, client: Client) -> Response:
    await container.auth.logout_all(user, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/auth/mfa/setup",
    response_model=MfaSetup,
    responses={**UNAUTHORIZED, 409: {"model": ErrorResponse}},
)
async def mfa_setup(user: CurrentUser, container: ContainerDep) -> MfaSetup:
    """Generates a TOTP secret. Enable 2FA by confirming a code from the app."""
    return await container.auth.start_mfa_setup(user)


@router.post(
    "/auth/mfa/enable",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**UNAUTHORIZED, 409: {"model": ErrorResponse}},
)
async def mfa_enable(
    data: MfaCode, user: CurrentUser, container: ContainerDep, client: Client
) -> Response:
    """Turns 2FA on and ends all other sessions of the account."""
    await container.auth.enable_mfa(user, data.code, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/users/me", response_model=UserRead, responses=UNAUTHORIZED)
async def me(user: CurrentUser, container: ContainerDep) -> UserRead:
    return UserRead.model_validate(await container.auth.get_user(user.user_id))


@router.post(
    "/auth/password/forgot",
    response_model=Accepted,
    status_code=status.HTTP_202_ACCEPTED,
    responses=RATE_LIMITED,
    dependencies=[Depends(limit_account)],
)
async def forgot_password(
    data: PasswordForgot, container: ContainerDep, client: Client
) -> Accepted:
    """E-mails a reset link if the account exists. The answer is the same either way."""
    await container.account.request_password_reset(data.email, client)
    return Accepted(detail="If the account exists, a reset link has been sent")


@router.post(
    "/auth/password/reset",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={400: {"model": ErrorResponse}, **RATE_LIMITED},
    dependencies=[Depends(limit_account)],
)
async def reset_password(data: PasswordReset, container: ContainerDep, client: Client) -> Response:
    """Sets a new password with the token from the e-mail and ends every session."""
    await container.account.reset_password(data.token, data.new_password, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/auth/password/change",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**UNAUTHORIZED, **RATE_LIMITED},
)
async def change_password(
    data: PasswordChange, user: CurrentUser, container: ContainerDep, client: Client
) -> Response:
    """Ends every other session of the account."""
    await container.account.change_password(user, data.current_password, data.new_password, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/auth/email/verify",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={400: {"model": ErrorResponse}, **RATE_LIMITED},
    dependencies=[Depends(limit_account)],
)
async def verify_email(data: EmailVerify, container: ContainerDep, client: Client) -> Response:
    await container.account.verify_email(data.token, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/auth/email/resend",
    response_model=Accepted,
    status_code=status.HTTP_202_ACCEPTED,
    responses={**UNAUTHORIZED, 409: {"model": ErrorResponse}, **RATE_LIMITED},
)
async def resend_verification(user: CurrentUser, container: ContainerDep) -> Accepted:
    await container.account.resend_verification(user)
    return Accepted(detail="Verification e-mail sent")


@router.get("/users/me/export", responses=UNAUTHORIZED)
async def export_me(user: CurrentUser, container: ContainerDep) -> JSONResponse:
    """Everything stored about you, as a JSON download."""
    data = await container.account.export(user)
    return JSONResponse(
        data,
        headers={
            "Content-Disposition": 'attachment; filename="my-data.json"',
            "Cache-Control": "no-store",
        },
    )


@router.delete(
    "/users/me",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**UNAUTHORIZED, **RATE_LIMITED},
)
async def delete_me(
    data: PasswordConfirm, user: CurrentUser, container: ContainerDep, client: Client
) -> Response:
    """Deletes the account with its bookings and sessions. Needs the password."""
    await container.account.delete_account(user, data.password, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
