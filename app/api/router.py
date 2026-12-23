from fastapi import APIRouter

from app.api.v1 import admin, auth, bookings, resources, slots

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth.router)
api_router.include_router(resources.router)
api_router.include_router(slots.router)
api_router.include_router(bookings.router)
api_router.include_router(admin.router)
