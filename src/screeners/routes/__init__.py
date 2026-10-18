"""Screeners route package."""

from fastapi import APIRouter

from .catalog import router as catalog_router
from .definitions import router as definitions_router
from .previews import router as previews_router
from .presets import router as presets_router
from .runtime import router as runtime_router
from .report_scans import router as report_scans_router
from .system import router as system_router


router = APIRouter()
router.include_router(system_router)
router.include_router(catalog_router)
router.include_router(definitions_router)
router.include_router(previews_router)
router.include_router(presets_router)
router.include_router(runtime_router)
router.include_router(report_scans_router)

__all__ = ["router"]
