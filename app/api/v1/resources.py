from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status

from app.api.deps import AdminUser, ContainerDep, PathId
from app.schemas.common import MAX_OFFSET, ErrorResponse
from app.schemas.resource import ResourceCreate, ResourceRead
from app.schemas.slot import SlotCreate, SlotFilters, SlotRead

router = APIRouter(prefix="/resources", tags=["resources"])

ADMIN_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse, "description": "Not an admin, or session without 2FA"},
}


def _cache_header(response: Response, hit: bool) -> None:
    response.headers["X-Cache"] = "HIT" if hit else "MISS"


@router.get("", response_model=list[ResourceRead])
async def list_resources(
    response: Response,
    container: ContainerDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
) -> list[ResourceRead]:
    items, hit = await container.catalog.list_resources(limit=limit, offset=offset)
    _cache_header(response, hit)
    return items


@router.post(
    "",
    response_model=ResourceRead,
    status_code=status.HTTP_201_CREATED,
    responses={**ADMIN_ERRORS, 409: {"model": ErrorResponse}},
)
async def create_resource(
    data: ResourceCreate, container: ContainerDep, _: AdminUser
) -> ResourceRead:
    return await container.catalog.create_resource(data)


@router.get(
    "/{resource_id}", response_model=ResourceRead, responses={404: {"model": ErrorResponse}}
)
async def get_resource(resource_id: PathId, container: ContainerDep) -> ResourceRead:
    return await container.catalog.get_resource(resource_id)


@router.delete(
    "/{resource_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**ADMIN_ERRORS, 404: {"model": ErrorResponse}},
)
async def delete_resource(resource_id: PathId, container: ContainerDep, _: AdminUser) -> Response:
    """Deletes the resource with all its slots and bookings."""
    await container.catalog.delete_resource(resource_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{resource_id}/slots",
    response_model=list[SlotRead],
    responses={404: {"model": ErrorResponse}},
)
async def list_slots(
    resource_id: PathId,
    response: Response,
    container: ContainerDep,
    filters: Annotated[SlotFilters, Query()],
) -> list[SlotRead]:
    """Served from a read replica through the cache (`X-Cache`). Availability may be
    a few seconds stale; booking itself is always checked on the primary."""
    items, hit = await container.catalog.list_slots(resource_id, filters)
    _cache_header(response, hit)
    return items


@router.post(
    "/{resource_id}/slots",
    response_model=SlotRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        **ADMIN_ERRORS,
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse, "description": "Overlaps an existing slot"},
    },
)
async def create_slot(
    resource_id: PathId, data: SlotCreate, container: ContainerDep, _: AdminUser
) -> SlotRead:
    return await container.catalog.create_slot(resource_id, data)
