from fastapi import APIRouter

from app.api.v1.endpoints import analyze, sync

api_router = APIRouter()
api_router.include_router(analyze.router, prefix="/analyze", tags=["Spatial Analysis"])
api_router.include_router(sync.router, prefix="/sync", tags=["Auto Data Sync"])
