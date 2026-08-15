"""Phase 5 perpetual risk route."""

from fastapi import APIRouter

from src.risk_service.perpetual import PerpetualRiskEvaluationRequest

router = APIRouter(prefix="/risk/perpetual", tags=["risk-perpetual"])


@router.post("/evaluate")
async def evaluate_perpetual_order(
    payload: PerpetualRiskEvaluationRequest,
) -> dict[str, object]:
    return payload.evaluate().model_dump(by_alias=True, mode="json")
