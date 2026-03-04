from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request

from src.risk_service.global_state import GlobalRiskSettings, GlobalRiskCache

router = APIRouter(tags=["risk-global"])


def _default_global_settings() -> GlobalRiskSettings:
    return GlobalRiskSettings(
        max_drawdown_ratio=0.05,
        max_loss_streak_trades=3,
        consecutive_loss_days_threshold=2,
        halt_duration_days=1,
    )


def _get_cache(request: Request) -> GlobalRiskCache:
    manager = getattr(request.app.state, "redis_manager", None)
    if manager is None:
        raise RuntimeError("Redis manager unavailable in risk service")
    return GlobalRiskCache(manager)


def _get_risk_service(request: Request) -> Any:
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise RuntimeError("Risk service unavailable in application state")
    return service


@router.get("/risk/global-settings", summary="Get global risk settings")
async def get_global_settings(request: Request) -> dict[str, Any]:
    cache = _get_cache(request)
    settings = await cache.load_settings()
    if settings is None:
        settings = _default_global_settings()
    return {"settings": asdict(settings)}


@router.post("/risk/global-settings", summary="Update global risk settings")
async def update_global_settings(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    cache = _get_cache(request)
    current = await cache.load_settings()
    if current is None:
        current = _default_global_settings()
    try:
        single_trade = payload.get("single_trade_max_loss")
        daily_max = payload.get("daily_max_loss")
        weekend = payload.get("weekend_force_close")

        settings = GlobalRiskSettings(
            max_drawdown_ratio=float(payload.get("max_drawdown_ratio", current.max_drawdown_ratio)),
            max_loss_streak_trades=int(payload.get("max_loss_streak_trades", current.max_loss_streak_trades)),
            consecutive_loss_days_threshold=int(
                payload.get("consecutive_loss_days_threshold", current.consecutive_loss_days_threshold)
            ),
            halt_duration_days=int(payload.get("halt_duration_days", current.halt_duration_days)),
            single_trade_max_loss=(
                float(single_trade)
                if single_trade is not None and str(single_trade).strip() != ""
                else current.single_trade_max_loss
            ),
            daily_max_loss=(
                float(daily_max) if daily_max is not None and str(daily_max).strip() != "" else current.daily_max_loss
            ),
            weekend_force_close=bool(weekend) if weekend is not None else current.weekend_force_close,
        )
    except Exception:
        settings = current
    await cache.save_settings(settings)
    return {"settings": asdict(settings)}


@router.get("/risk/global-status", summary="Get global risk runtime status")
async def get_global_status(request: Request) -> dict[str, Any]:
    cache = _get_cache(request)
    return {
        "daily_halt": await cache.is_daily_halt(),
        "halt_until": await cache.get_halt_until(),
        "loss_streak_trades": await cache.get_loss_streak_trades(),
        "loss_streak_days": await cache.get_loss_streak_days(),
        "today_drawdown_ratio": await cache.get_drawdown_ratio(),
        "day_date": await cache.get_day_date(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/risk/global-halt/clear", summary="Clear global halt state")
async def clear_global_halt(request: Request) -> dict[str, Any]:
    cache = _get_cache(request)
    await cache.set_halt_until(None)
    await cache.set_daily_halt(False)
    return {"cleared": True}


@router.get("/risk/global-halt/diagnostics", summary="Get global halt diagnostics")
async def get_global_halt_diagnostics(request: Request) -> dict[str, Any]:
    runtime = getattr(request.app.state, "global_runtime", None)
    if runtime is not None:
        return await runtime.describe_halt_status()
    cache = _get_cache(request)
    settings = await cache.load_settings()
    if settings is None:
        settings = _default_global_settings()
    drawdown_ratio = await cache.get_drawdown_ratio()
    loss_streak_trades = await cache.get_loss_streak_trades()
    loss_streak_days = await cache.get_loss_streak_days()
    return {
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


@router.get("/risk/sim-settings", summary="Get simulation integration runtime settings")
async def get_sim_settings(request: Request) -> dict[str, Any]:
    risk_service = _get_risk_service(request)
    settings = risk_service.settings
    enabled = bool(getattr(settings, "sim_service_enabled", False))
    dry_run = bool(getattr(settings, "sim_service_dry_run", True))
    return {
        "enabled": enabled,
        "dry_run": dry_run,
        "effective_mode": "dry-run" if dry_run else ("live" if enabled else "disabled"),
        "simulation_active": bool(enabled or dry_run),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/risk/sim-settings", summary="Update simulation integration runtime settings")
async def update_sim_settings(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    risk_service = _get_risk_service(request)
    settings = risk_service.settings
    current_enabled = bool(getattr(settings, "sim_service_enabled", False))
    current_dry_run = bool(getattr(settings, "sim_service_dry_run", True))

    enabled = payload.get("enabled", current_enabled)
    dry_run = payload.get("dry_run", current_dry_run)

    object.__setattr__(settings, "sim_service_enabled", bool(enabled))
    object.__setattr__(settings, "sim_service_dry_run", bool(dry_run))

    return await get_sim_settings(request)
