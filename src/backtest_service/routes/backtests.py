"""REST and WebSocket routes for backtest lifecycle management."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi import WebSocket
from fastapi import WebSocketDisconnect
from fastapi import WebSocketException
from starlette.websockets import WebSocketState

from ..exceptions import InvalidRunTransition, RunNotFoundError
from ..models import (
    BacktestArtifactsResponse,
    BacktestCreateRequest,
    BacktestRun,
    BacktestRunUpdateRequest,
)
from ..service import BacktestService
from ..state import RunStatus

__all__ = ["router", "get_backtest_service_dependency"]


router = APIRouter(prefix="/api/backtests", tags=["backtests"])


def get_backtest_service_dependency(request: Request) -> BacktestService:
    service = getattr(request.app.state, "backtest_service", None)
    if service is None:
        raise RuntimeError("Backtest service has not been initialised")
    return service


@router.post("", response_model=BacktestRun, status_code=status.HTTP_202_ACCEPTED)
async def create_backtest(
    request: BacktestCreateRequest,
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> BacktestRun:
    try:
        return await service.create_run(request)
    except InvalidRunTransition as exc:  # pragma: no cover - defensive
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("", response_model=list[BacktestRun])
async def list_backtests(
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> list[BacktestRun]:
    return await service.list_runs()


@router.get("/{run_id}", response_model=BacktestRun)
async def get_backtest(
    run_id: str,
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> BacktestRun:
    try:
        return await service.get_run(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch("/{run_id}", response_model=BacktestRun)
async def update_backtest(
    run_id: str,
    update: BacktestRunUpdateRequest,
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> BacktestRun:
    try:
        if update.status is RunStatus.CANCELLED:
            return await service.cancel_run(run_id)
        return await service.update_run_status(run_id, update.status)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidRunTransition as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{run_id}/start", response_model=BacktestRun)
async def start_backtest(
    run_id: str,
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> BacktestRun:
    try:
        return await service.start_run(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidRunTransition as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{run_id}/artifacts", response_model=BacktestArtifactsResponse)
async def list_backtest_artifacts(
    run_id: str,
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> BacktestArtifactsResponse:
    try:
        return await service.list_artifacts(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.delete("/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_backtest(
    run_id: str,
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> None:
    try:
        await service.delete_run(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.websocket("/{run_id}/stream")
async def stream_backtest(
    websocket: WebSocket,
    run_id: str,
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> None:
    await websocket.accept()
    try:
        async for event in service.iter_run_events(run_id):
            if websocket.application_state != WebSocketState.CONNECTED:
                break
            await websocket.send_json(event)
    except RunNotFoundError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
    except WebSocketDisconnect:  # pragma: no cover - client disconnects are expected
        return
    except WebSocketException:  # pragma: no cover - forwarded by Starlette
        raise
    except Exception:  # noqa: BLE001
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
