from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.api.deps import AdminUser, ContainerDep, PathId
from app.api.v1.resources import ADMIN_ERRORS
from app.schemas.common import ErrorResponse

router = APIRouter(prefix="/slots", tags=["slots"])


@router.delete(
    "/{slot_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**ADMIN_ERRORS, 404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def delete_slot(slot_id: PathId, container: ContainerDep, _: AdminUser) -> Response:
    await container.catalog.delete_slot(slot_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
