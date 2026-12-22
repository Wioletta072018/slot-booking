from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Resource


class ResourceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, name: str, description: str | None) -> Resource:
        resource = Resource(name=name, description=description)
        self._s.add(resource)
        await self._s.flush()
        return resource

    async def get(self, resource_id: int) -> Resource | None:
        return await self._s.get(Resource, resource_id)

    async def exists(self, resource_id: int) -> bool:
        return (
            await self._s.scalar(select(Resource.id).where(Resource.id == resource_id)) is not None
        )

    async def delete(self, resource_id: int) -> bool:
        deleted = await self._s.scalar(
            delete(Resource).where(Resource.id == resource_id).returning(Resource.id)
        )
        return deleted is not None

    async def page(self, *, limit: int, offset: int) -> list[Resource]:
        rows = await self._s.scalars(
            select(Resource).order_by(Resource.id).limit(limit).offset(offset)
        )
        return list(rows)
