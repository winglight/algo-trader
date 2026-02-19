"""Exit Engine observability and settings endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status

from src.risk.models import RiskRule
from src.risk_service.schemas import (
    ExitEngineSummaryResponse,
    ExitIntentPayload,
    ExitIntentRecord,
    ExitSettingsPayload,
)

__all__ = ["router"]

router = APIRouter(prefix="/risk/exit", tags=["exit_engine"])


def _get_service(request: Request):
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Risk service unavailable",
        )
    return service


@router.get("/summary", summary="Get per-symbol Exit Engine status and metrics")
async def summary(
    request: Request,
    symbol: str | None = Query(None, description="Optional symbol filter"),
    limit: int = Query(100, ge=1, le=500),
) -> ExitEngineSummaryResponse:
    service = _get_service(request)
    payload = await service.exit_engine_summary(symbol=symbol, limit=limit)
    return ExitEngineSummaryResponse.model_validate(payload)


@router.get("/intents", summary="List recently received strategy exit intents")
async def list_intents(
    request: Request,
    symbol: str | None = Query(None, description="Optional symbol filter"),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, object]:
    service = _get_service(request)
    items = await service.list_strategy_intents(symbol=symbol, limit=limit)
    return {"items": [ExitIntentRecord.model_validate(item) for item in items]}


@router.post("/intents", summary="Record a strategy exit intent")
async def create_intent(payload: ExitIntentPayload, request: Request) -> ExitIntentRecord:
    service = _get_service(request)
    item = await service.record_strategy_intent(payload.model_dump(mode="json", exclude_none=True))
    return ExitIntentRecord.model_validate(item)


@router.post("/settings", summary="Upsert per-asset Exit Engine settings")
async def upsert_settings(payload: ExitSettingsPayload, request: Request) -> dict[str, object]:
    service = _get_service(request)
    symbol = payload.symbol.strip().upper()
    existing = None
    for rule in await service.list_rules():
        if (rule.symbol or "").strip().upper() != symbol:
            continue
        if (rule.rule_type or "").strip().lower() == "strategy_exit":
            existing = rule
            break
    rule_id = existing.id if existing is not None else f"{symbol}:strategy_exit"
    rule = RiskRule(
        id=rule_id,
        symbol=symbol,
        enabled=payload.enabled,
        stop_loss_price=payload.stop_loss_price,
        take_profit_price=payload.take_profit_price,
        stop_loss_offset=payload.stop_loss_offset,
        take_profit_offset=payload.take_profit_offset,
        rule_type=(payload.rule_type or "strategy_exit"),
        notes=payload.notes,
    )
    stored = await service.upsert_rule(rule)
    return {
        "rule": {
            "id": stored.id,
            "symbol": stored.symbol,
            "enabled": stored.enabled,
            "stop_loss_price": stored.stop_loss_price,
            "take_profit_price": stored.take_profit_price,
            "stop_loss_offset": stored.stop_loss_offset,
            "take_profit_offset": stored.take_profit_offset,
            "rule_type": stored.rule_type,
            "notes": stored.notes,
        }
    }
