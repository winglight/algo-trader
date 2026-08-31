from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any
import json

from fastapi import APIRouter, Request
from ati_shared_sdk.database import BaseRepository

from src.risk_service.global_state import GlobalRiskSettings, GlobalRiskCache

router = APIRouter(tags=["risk-global"])
_SIM_RUNTIME_CONFIG_KEY = "risk.sim.runtime"
_SIM_RUNTIME_CONFIG_DESCRIPTION = "Risk simulation runtime mode"


class RiskSimRuntimeRepository(BaseRepository):
    async def load(self) -> tuple[dict[str, Any], str | None] | None:
        row = await self.fetch_one(
            "SELECT config_value, updated_at FROM config WHERE config_key = ?",
            (_SIM_RUNTIME_CONFIG_KEY,),
        )
        if row is None:
            return None
        raw_value = row.get("config_value")
        if isinstance(raw_value, (bytes, bytearray)):
            raw_value = raw_value.decode("utf-8")
        payload: dict[str, Any] = {}
        if raw_value not in (None, ""):
            try:
                parsed = json.loads(str(raw_value))
                if isinstance(parsed, dict):
                    payload = parsed
            except Exception:
                payload = {}
        return payload, row.get("updated_at")

    async def save(self, payload: dict[str, Any]) -> str:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, _SIM_RUNTIME_CONFIG_DESCRIPTION, _SIM_RUNTIME_CONFIG_KEY),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (_SIM_RUNTIME_CONFIG_KEY, serialized, _SIM_RUNTIME_CONFIG_DESCRIPTION),
            )
        row = await self.fetch_one(
            "SELECT updated_at FROM config WHERE config_key = ?",
            (_SIM_RUNTIME_CONFIG_KEY,),
        )
        return str(row.get("updated_at")) if row and row.get("updated_at") is not None else datetime.now(timezone.utc).isoformat()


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


def _get_sim_runtime_repository(request: Request) -> RiskSimRuntimeRepository | None:
    engine = getattr(request.app.state, "database_engine", None)
    if engine is None:
        return None
    return RiskSimRuntimeRepository(engine.session_factory())


def _resolve_sim_flags(execution_mode: str) -> tuple[bool, bool]:
    normalized = str(execution_mode or "dry-run").strip().lower()
    if normalized == "disabled":
        return False, False
    if normalized == "live":
        return True, False
    return False, True


def _resolve_execution_mode(enabled: bool, dry_run: bool) -> str:
    if dry_run:
        return "dry-run"
    if enabled:
        return "live"
    return "disabled"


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
    return {"broker_account_id": broker_account_id, "adapter_id": adapter_id, "settings": asdict(settings)}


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
                current.single_trade_max_loss
                if "single_trade_max_loss" not in payload
                else float(single_trade)
                if single_trade is not None and str(single_trade).strip() != ""
                else None
            ),
            daily_max_loss=(
                current.daily_max_loss
                if "daily_max_loss" not in payload
                else float(daily_max)
                if daily_max is not None and str(daily_max).strip() != ""
                else None
            ),
            weekend_force_close=bool(weekend) if weekend is not None else current.weekend_force_close,
        )
    except Exception:
        settings = current
    await cache.save_settings(settings, adapter_id, broker_account_id=broker_account_id)
    return {"broker_account_id": broker_account_id, "adapter_id": adapter_id, "settings": asdict(settings)}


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


@router.get("/risk/sim-settings", summary="Get simulation integration runtime settings")
async def get_sim_settings(request: Request) -> dict[str, Any]:
    risk_service = _get_risk_service(request)
    settings = risk_service.settings
    repository = _get_sim_runtime_repository(request)
    updated_at = datetime.now(timezone.utc).isoformat()
    persisted_mode: str | None = None
    if repository is not None:
        persisted = await repository.load()
        if persisted is not None:
            payload, persisted_updated_at = persisted
            persisted_mode = str(payload.get("execution_mode") or "").strip().lower() or None
            updated_at = str(persisted_updated_at or updated_at)
    if persisted_mode:
        enabled, dry_run = _resolve_sim_flags(persisted_mode)
        object.__setattr__(settings, "sim_service_enabled", enabled)
        object.__setattr__(settings, "sim_service_dry_run", dry_run)
    else:
        enabled = bool(getattr(settings, "sim_service_enabled", False))
        dry_run = bool(getattr(settings, "sim_service_dry_run", True))
        persisted_mode = _resolve_execution_mode(enabled, dry_run)
    return {
        "enabled": enabled,
        "dry_run": dry_run,
        "execution_mode": persisted_mode,
        "effective_mode": persisted_mode,
        "simulation_active": bool(enabled or dry_run),
        "updated_at": updated_at,
    }


@router.post("/risk/sim-settings", summary="Update simulation integration runtime settings")
async def update_sim_settings(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    risk_service = _get_risk_service(request)
    settings = risk_service.settings
    current_enabled = bool(getattr(settings, "sim_service_enabled", False))
    current_dry_run = bool(getattr(settings, "sim_service_dry_run", True))
    execution_mode = payload.get("execution_mode")
    if execution_mode is not None:
        enabled, dry_run = _resolve_sim_flags(str(execution_mode))
    else:
        enabled = payload.get("enabled", current_enabled)
        dry_run = payload.get("dry_run", current_dry_run)
        enabled = bool(enabled)
        dry_run = bool(dry_run)
        execution_mode = _resolve_execution_mode(enabled, dry_run)

    object.__setattr__(settings, "sim_service_enabled", bool(enabled))
    object.__setattr__(settings, "sim_service_dry_run", bool(dry_run))
    repository = _get_sim_runtime_repository(request)
    if repository is not None:
        await repository.save({"execution_mode": execution_mode})

    return await get_sim_settings(request)
