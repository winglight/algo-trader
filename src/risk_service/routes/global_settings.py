from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.risk_service.global_state import GlobalRiskSettings, GlobalRiskCache

router = APIRouter(tags=["risk-global"])
def _default_global_settings() -> GlobalRiskSettings:
    return GlobalRiskSettings(
        max_drawdown_ratio=0.05,
        max_loss_streak_trades=3,
        consecutive_loss_days_threshold=2,
        halt_duration_days=1,
    )


class AccountRiskSettingsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    max_drawdown_ratio: float = Field(ge=0, le=1)
    max_loss_streak_trades: int = Field(ge=1)
    consecutive_loss_days_threshold: int = Field(ge=1)
    halt_duration_days: int = Field(ge=1)
    single_trade_max_loss: float | None = Field(default=None, gt=0)
    daily_max_loss: float | None = Field(default=None, gt=0)
    weekend_force_close: bool = False


def _settings_response(settings: GlobalRiskSettings, broker_account_id: str | None, adapter_id: str | None) -> dict[str, Any]:
    return {
        "broker_account_id": broker_account_id,
        "adapter_id": adapter_id,
        "settings": asdict(settings),
        "defaults": asdict(_default_global_settings()),
        "defaultsVersion": "account-risk.v1",
    }


def _get_cache(request: Request) -> GlobalRiskCache:
    manager = getattr(request.app.state, "redis_manager", None)
    if manager is None:
        raise RuntimeError("Redis manager unavailable in risk service")
    runtime = getattr(request.app.state, 'global_runtime', None)
    return GlobalRiskCache(manager, signals=getattr(runtime, 'signals', None))


def _get_risk_service(request: Request) -> Any:
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise RuntimeError("Risk service unavailable in application state")
    return service


@router.get("/risk/global-settings", summary="Get global risk settings")
async def get_global_settings(
    request: Request,
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
) -> dict[str, Any]:
    cache = _get_cache(request)
    settings = await cache.load_settings(adapter_id, broker_account_id=broker_account_id)
    if settings is None:
        settings = _default_global_settings()
    return _settings_response(settings, broker_account_id, adapter_id)


@router.post("/risk/global-settings", summary="Update global risk settings")
async def update_global_settings(
    request: Request,
    payload: dict[str, Any],
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
) -> dict[str, Any]:
    cache = _get_cache(request)
    current = await cache.load_settings(adapter_id, broker_account_id=broker_account_id)
    if current is None:
        current = _default_global_settings()
    try:
        validated = AccountRiskSettingsPayload.model_validate({**asdict(current), **payload})
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    settings = GlobalRiskSettings(**validated.model_dump())
    await cache.save_settings(settings, adapter_id, broker_account_id=broker_account_id)
    return _settings_response(settings, broker_account_id, adapter_id)


@router.get("/risk/global-status", summary="Get global risk runtime status")
async def get_global_status(
    request: Request,
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
) -> dict[str, Any]:
    cache = _get_cache(request)
    if broker_account_id:
        await cache.bind_broker_account(broker_account_id)
    elif adapter_id:
        await cache.bind_adapter(adapter_id)
    daily_equity = await cache.load_daily_equity_ledger()
    return {
        "broker_account_id": broker_account_id,
        "adapter_id": adapter_id,
        "daily_halt": await cache.is_daily_halt(),
        "halt_until": await cache.get_halt_until(),
        "loss_streak_trades": await cache.get_loss_streak_trades(),
        "loss_streak_days": await cache.get_loss_streak_days(),
        "today_drawdown_ratio": await cache.get_drawdown_ratio(),
        "day_date": await cache.get_day_date(),
        "daily_equity": daily_equity,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/risk/global-halt/clear", summary="Clear global halt state")
async def clear_global_halt(
    request: Request,
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
) -> dict[str, Any]:
    cache = _get_cache(request)
    bound = (
        await cache.bind_broker_account(broker_account_id)
        if broker_account_id
        else await cache.bind_adapter(str(adapter_id or ""))
    )
    if bound is None:
        return {"broker_account_id": broker_account_id, "adapter_id": adapter_id, "cleared": False}
    await cache.set_halt_until(None)
    await cache.set_daily_halt(False)
    await cache.clear_halt_snapshot()
    return {"broker_account_id": broker_account_id, "adapter_id": adapter_id, "cleared": True}


@router.post(
    "/risk/account-state/reset",
    summary="Reset account-derived global risk state before a broker adapter switch",
)
async def reset_account_risk_state(
    request: Request, payload: dict[str, Any]
) -> dict[str, Any]:
    runtime = getattr(request.app.state, "global_runtime", None)
    if runtime is None:
        raise RuntimeError("Global risk runtime unavailable")
    target_adapter_id = str(payload.get("target_adapter_id") or "").strip()
    if not target_adapter_id:
        raise ValueError("target_adapter_id is required")
    await runtime.reset_account_risk_state(target_adapter_id=target_adapter_id)
    return {"reset": True}


@router.get("/risk/global-halt/diagnostics", summary="Get global halt diagnostics")
async def get_global_halt_diagnostics(
    request: Request,
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
) -> dict[str, Any]:
    runtime = getattr(request.app.state, "global_runtime", None)
    if runtime is not None:
        if broker_account_id:
            await runtime._cache.bind_broker_account(broker_account_id)
        return await runtime.describe_halt_status(adapter_id)
    cache = _get_cache(request)
    if broker_account_id:
        await cache.bind_broker_account(broker_account_id)
    elif adapter_id:
        await cache.bind_adapter(adapter_id)
    settings = await cache.load_settings(adapter_id, broker_account_id=broker_account_id)
    if settings is None:
        settings = _default_global_settings()
    drawdown_ratio = await cache.get_drawdown_ratio()
    loss_streak_trades = await cache.get_loss_streak_trades()
    loss_streak_days = await cache.get_loss_streak_days()
    return {
        "broker_account_id": broker_account_id,
        "adapter_id": adapter_id,
        "daily_halt": await cache.is_daily_halt(),
        "halt_until": await cache.get_halt_until(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "thresholds": {
            "max_drawdown_ratio": settings.max_drawdown_ratio,
            "max_loss_streak_trades": settings.max_loss_streak_trades,
            "consecutive_loss_days_threshold": settings.consecutive_loss_days_threshold,
            "daily_max_loss": settings.daily_max_loss,
            "single_trade_max_loss": settings.single_trade_max_loss,
        },
        "metrics": {
            "drawdown_ratio": drawdown_ratio,
            "daily_pnl": None,
            "loss_streak_trades": loss_streak_trades,
            "loss_streak_days": loss_streak_days,
        },
        "triggers": {
            "drawdown": drawdown_ratio >= settings.max_drawdown_ratio,
            "loss_streak_trades": loss_streak_trades >= settings.max_loss_streak_trades,
            "daily_max_loss": None,
            "loss_streak_days": loss_streak_days >= settings.consecutive_loss_days_threshold,
        },
    }
