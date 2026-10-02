"""Authenticated, read-only access to archived local simulation evidence."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
from src.server.simulation_archive import ArchiveSource, SimulationArchiveRepository

router = APIRouter(prefix="/api/reports/simulation-history", tags=["reports"])


def _repository(request: Request) -> SimulationArchiveRepository:
    repository = getattr(request.app.state, "simulation_archive_repository", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="Historical evidence database is unavailable")
    return repository


@router.get("")
async def list_history(
    request: Request,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    source: ArchiveSource = "service",
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await _repository(request).list_runs(limit=limit, offset=offset, source=source)


@router.get("/{run_id}")
async def get_history(
    run_id: str,
    request: Request,
    source: ArchiveSource = "service",
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    result = await _repository(request).get_run(run_id, source=source)
    if result is None:
        raise HTTPException(status_code=404, detail="Historical simulation run not found")
    return result
