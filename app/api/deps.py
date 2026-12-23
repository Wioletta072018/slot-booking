from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Path, Request
from fastapi.security import OAuth2PasswordBearer

from app.container import Container
from app.core.errors import (
    EmailNotVerifiedError,
    InvalidTokenError,
    MfaRequiredError,
    PermissionDeniedError,
)
from app.core.logging import set_user_id
from app.core.ratelimit import Rate
from app.schemas.common import MAX_ID
from app.services.auth import ClientInfo, Principal

PathId = Annotated[int, Path(ge=1, le=MAX_ID)]

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


ContainerDep = Annotated[Container, Depends(get_container)]


def client_info(request: Request) -> ClientInfo:
    """Client address as resolved by ProxyHeadersMiddleware, and the user agent."""
    return ClientInfo(
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


Client = Annotated[ClientInfo, Depends(client_info)]


async def current_principal(
    container: ContainerDep, token: Annotated[str | None, Depends(oauth2_scheme)]
) -> Principal:
    if not token:
        raise InvalidTokenError("Not authenticated")
    principal = await container.auth.authenticate(token)
    set_user_id(principal.user_id)
    return principal


CurrentUser = Annotated[Principal, Depends(current_principal)]


async def verified_principal(principal: CurrentUser, container: ContainerDep) -> Principal:
    if container.settings.email_verification_required and not principal.email_verified:
        raise EmailNotVerifiedError()
    return principal


VerifiedUser = Annotated[Principal, Depends(verified_principal)]


async def current_admin(principal: CurrentUser, container: ContainerDep) -> Principal:
    if not principal.is_admin:
        raise PermissionDeniedError()
    if container.settings.admin_mfa_required and not principal.mfa:
        raise MfaRequiredError()
    return principal


AdminUser = Annotated[Principal, Depends(current_admin)]


async def limit_login(client: Client, container: ContainerDep) -> None:
    rate = Rate(container.settings.login_rate_per_minute, 60)
    await container.limiter.check("login", client.ip or "unknown", rate)


async def limit_account(client: Client, container: ContainerDep) -> None:
    """Password reset and e-mail links: shares the login budget of the address."""
    rate = Rate(container.settings.login_rate_per_minute, 60)
    await container.limiter.check("account", client.ip or "unknown", rate)


async def limit_register(client: Client, container: ContainerDep) -> None:
    rate = Rate(container.settings.register_rate_per_hour, 3600)
    await container.limiter.check("register", client.ip or "unknown", rate)


async def limit_booking(user: CurrentUser, container: ContainerDep) -> None:
    rate = Rate(container.settings.booking_rate_per_minute, 60)
    await container.limiter.check("booking", str(user.user_id), rate)
