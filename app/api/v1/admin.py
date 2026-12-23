from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status

from app.api.deps import AdminUser, Client, ContainerDep, PathId
from app.api.v1.resources import ADMIN_ERRORS
from app.schemas.admin import AuditRead, Stats, UserAdminRead
from app.schemas.common import MAX_ID, MAX_OFFSET, ErrorResponse, Page

router = APIRouter(prefix="/admin", tags=["admin"], responses=ADMIN_ERRORS)

USER_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
}


@router.get("/stats", response_model=Stats)
async def stats(container: ContainerDep, _: AdminUser) -> Stats:
    return await container.admin.stats()


@router.get("/users", response_model=Page[UserAdminRead])
async def list_users(
    container: ContainerDep,
    _: AdminUser,
    q: Annotated[str | None, Query(max_length=320, description="Substring of e-mail")] = None,
    is_active: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
) -> Page[UserAdminRead]:
    return await container.admin.list_users(
        query=q, is_active=is_active, limit=limit, offset=offset
    )


@router.post("/users/{user_id}/ban", response_model=UserAdminRead, responses=USER_ERRORS)
async def ban_user(
    user_id: PathId, container: ContainerDep, admin: AdminUser, client: Client
) -> UserAdminRead:
    """Disables the account and ends all its sessions immediately."""
    return await container.admin.set_active(
        admin=admin, user_id=user_id, active=False, ip=client.ip
    )


@router.post("/users/{user_id}/unban", response_model=UserAdminRead, responses=USER_ERRORS)
async def unban_user(
    user_id: PathId, container: ContainerDep, admin: AdminUser, client: Client
) -> UserAdminRead:
    return await container.admin.set_active(admin=admin, user_id=user_id, active=True, ip=client.ip)


@router.post(
    "/users/{user_id}/verify-email",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=USER_ERRORS,
)
async def verify_user_email(
    user_id: PathId, container: ContainerDep, admin: AdminUser, client: Client
) -> Response:
    await container.admin.verify_email(admin=admin, user_id=user_id, ip=client.ip)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/users/{user_id}/reset-mfa",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=USER_ERRORS,
)
async def reset_user_mfa(
    user_id: PathId, container: ContainerDep, admin: AdminUser, client: Client
) -> Response:
    """For a user who lost the authenticator: turns 2FA off and ends all sessions.
    Check the person's identity out of band first."""
    await container.admin.reset_mfa(admin=admin, user_id=user_id, ip=client.ip)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT, responses=USER_ERRORS)
async def delete_user(
    user_id: PathId, container: ContainerDep, admin: AdminUser, client: Client
) -> Response:
    """Cancels the user's active bookings (seats go back), then deletes the user."""
    await container.admin.delete_user(admin=admin, user_id=user_id, ip=client.ip)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/audit-log", response_model=Page[AuditRead])
async def audit_log(
    container: ContainerDep,
    _: AdminUser,
    action: Annotated[str | None, Query(max_length=64)] = None,
    actor_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
) -> Page[AuditRead]:
    return await container.admin.audit_log(
        action=action, actor_id=actor_id, limit=limit, offset=offset
    )
