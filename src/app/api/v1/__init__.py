"""API v1 路由聚合。"""

from fastapi import APIRouter

from app.api.v1 import backup, control, cpe, data, favorites, maps, sectors, session, syslog

router = APIRouter()
router.include_router(backup.router)
router.include_router(control.router)
router.include_router(cpe.router)
router.include_router(data.router)
router.include_router(favorites.router)
router.include_router(maps.router)
router.include_router(sectors.router)
router.include_router(session.router)
router.include_router(syslog.router)

__all__ = ["router"]
