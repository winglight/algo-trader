"""Strategy generation endpoints for the optimizer service."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from src.optimizer_service.generation import StrategyGenerationError
from src.optimizer_service.schemas import StrategyGenerationPayload, StrategyGenerationResponse
from .tasks import _get_service

__all__ = ["router"]

router = APIRouter(prefix="/optimizer/strategies", tags=["optimizer-strategies"])


@router.post("", status_code=status.HTTP_201_CREATED)
async def generate_strategy(
    payload: StrategyGenerationPayload, request: Request
) -> StrategyGenerationResponse:
    service = _get_service(request)
    try:
        result = await service.generate_strategy(payload.to_domain())
    except FileExistsError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except StrategyGenerationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StrategyGenerationResponse.from_domain(result)
