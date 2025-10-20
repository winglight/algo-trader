"""Optimizer job management endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from ..schemas import (
    OptimizerJobListResponse,
    OptimizerJobModel,
    OptimizerJobResponse,
    OptimizerJobResultResponse,
    OptimizerJobSubmission,
    OptimizerTaskDeleteResponse,
)

__all__ = ["router"]

router = APIRouter(prefix="/optimizer", tags=["optimizer-jobs"])


def _get_service(request: Request):
    service = getattr(request.app.state, "optimizer_service", None)
    if service is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Optimizer service unavailable",
        )
    return service


@router.post(
    "/tasks",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit a new optimizer job",
)
async def submit_job(payload: OptimizerJobSubmission, request: Request) -> OptimizerJobResponse:
    service = _get_service(request)
    try:
        snapshot = await service.submit_job(payload.to_request())
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return OptimizerJobResponse(job=OptimizerJobModel.from_snapshot(snapshot))


@router.get("/tasks", summary="List optimizer jobs")
async def list_jobs(request: Request) -> OptimizerJobListResponse:
    service = _get_service(request)
    snapshots = await service.list_jobs()
    return OptimizerJobListResponse(
        items=[OptimizerJobModel.from_snapshot(snapshot) for snapshot in snapshots]
    )


@router.get("/tasks/{job_id}", summary="Get a single optimizer job")
async def get_job(job_id: str, request: Request) -> OptimizerJobResponse:
    service = _get_service(request)
    snapshot = await service.get_job(job_id)
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Optimizer job not found")
    return OptimizerJobResponse(job=OptimizerJobModel.from_snapshot(snapshot))


@router.get(
    "/tasks/{job_id}/result",
    summary="Fetch the result for a completed optimizer job",
)
async def get_job_result(job_id: str, request: Request) -> OptimizerJobResultResponse:
    service = _get_service(request)
    snapshot = await service.get_job(job_id)
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Optimizer job not found")
    if snapshot.result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Result not available yet")
    return OptimizerJobResultResponse.from_snapshot(snapshot)


@router.delete("/tasks/{job_id}", response_model=OptimizerTaskDeleteResponse)
async def delete_job(job_id: str, request: Request) -> OptimizerTaskDeleteResponse:
    service = _get_service(request)
    try:
        deleted = await service.delete_job(job_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Optimizer job not found")
    return OptimizerTaskDeleteResponse(deleted=True, status="deleted")
