from __future__ import annotations

from pydantic import TypeAdapter

from app.core.cache import RESOURCES_NS, Cache, slots_ns
from app.core.errors import ResourceNotFoundError, SlotHasBookingsError, SlotNotFoundError
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork
from app.schemas.resource import ResourceCreate, ResourceRead
from app.schemas.slot import SlotCreate, SlotFilters, SlotRead

_resources = TypeAdapter(list[ResourceRead])
_slots = TypeAdapter(list[SlotRead])


class CatalogService:
    def __init__(
        self,
        *,
        tx: TransactionRunner,
        reads: TransactionRunner,
        cache: Cache,
        fresh_reads: TransactionRunner | None = None,
    ) -> None:
        self._tx = tx
        self._reads = reads  # replicas: a few seconds of staleness is acceptable
        self._fresh_reads = fresh_reads or reads  # primary, right after a write
        self._cache = cache

    async def create_resource(self, data: ResourceCreate) -> ResourceRead:
        async def work(uow: UnitOfWork) -> ResourceRead:
            resource = await uow.resources.add(data.name, data.description)
            uow.after_commit(lambda: self._cache.invalidate(RESOURCES_NS))
            return ResourceRead.model_validate(resource)

        return await self._tx(work)

    async def get_resource(self, resource_id: int) -> ResourceRead:
        resource = await self._reads(lambda uow: uow.resources.get(resource_id))
        if resource is None:
            raise ResourceNotFoundError()
        return ResourceRead.model_validate(resource)

    async def delete_resource(self, resource_id: int) -> None:
        """Deletes the resource with its slots and their bookings."""

        async def work(uow: UnitOfWork) -> None:
            if not await uow.resources.delete(resource_id):
                raise ResourceNotFoundError()
            uow.after_commit(lambda: self._cache.invalidate(RESOURCES_NS, slots_ns(resource_id)))

        await self._tx(work)

    async def list_resources(self, *, limit: int, offset: int) -> tuple[list[ResourceRead], bool]:
        async def work(uow: UnitOfWork) -> list[ResourceRead]:
            rows = await uow.resources.page(limit=limit, offset=offset)
            return [ResourceRead.model_validate(r) for r in rows]

        async def load() -> list[ResourceRead]:
            return await self._reads(work)

        async def load_fresh() -> list[ResourceRead]:
            return await self._fresh_reads(work)

        return await self._cache.get_or_load(
            RESOURCES_NS,
            {"limit": limit, "offset": offset},
            _resources,
            load,
            fresh_loader=load_fresh,
        )

    async def create_slot(self, resource_id: int, data: SlotCreate) -> SlotRead:
        """Overlapping slots are rejected by the database's exclusion constraint."""

        async def work(uow: UnitOfWork) -> SlotRead:
            slot = await uow.slots.add(
                resource_id=resource_id,
                starts_at=data.starts_at,
                ends_at=data.ends_at,
                capacity=data.capacity,
            )
            uow.after_commit(lambda: self._cache.invalidate(slots_ns(resource_id)))
            return SlotRead.model_validate(slot)

        return await self._tx(work)

    async def list_slots(
        self, resource_id: int, filters: SlotFilters
    ) -> tuple[list[SlotRead], bool]:
        async def work(uow: UnitOfWork) -> list[SlotRead]:
            rows = await uow.slots.for_resource(
                resource_id,
                date_from=filters.date_from,
                date_to=filters.date_to,
                only_available=filters.only_available,
                include_past=filters.include_past,
                limit=filters.limit,
                offset=filters.offset,
            )
            if not rows and not await uow.resources.exists(resource_id):
                raise ResourceNotFoundError()
            return [SlotRead.model_validate(s) for s in rows]

        async def load() -> list[SlotRead]:
            return await self._reads(work)

        async def load_fresh() -> list[SlotRead]:
            return await self._fresh_reads(work)

        return await self._cache.get_or_load(
            slots_ns(resource_id),
            filters.model_dump(mode="json"),
            _slots,
            load,
            fresh_loader=load_fresh,
        )

    async def delete_slot(self, slot_id: int) -> None:
        async def work(uow: UnitOfWork) -> None:
            resource_id = await uow.slots.delete_if_empty(slot_id)
            if resource_id is None:
                raise (
                    SlotHasBookingsError()
                    if await uow.slots.exists(slot_id)
                    else SlotNotFoundError()
                )
            uow.after_commit(lambda: self._cache.invalidate(slots_ns(resource_id)))

        await self._tx(work)
