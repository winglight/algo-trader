from __future__ import annotations

from dataclasses import asdict
import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError
from redis.exceptions import RedisError
from ati_shared_sdk.common.account_risk_scope import parse_account_risk_halt
from src.risk_service.account_execution_settings import (
    BASELINE_REVISION_KEY, KEYSPACE_MARKER, ExecutionValues, RiskExecutionBaseline,
)
from src.risk_service.account_settings_schema import AccountRiskSettingsPayload

from src.risk_service.global_state import (
    GlobalRiskSettings, GlobalRiskCache, default_account_risk_settings,
)
from src.risk_service.legacy_settings_diagnostics import retired_settings_reference

router = APIRouter(tags=["risk-global"])
def _default_global_settings() -> GlobalRiskSettings:
    return default_account_risk_settings()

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


@router.get("/internal/risk/account-execution-baseline", response_model=RiskExecutionBaseline, include_in_schema=False)
async def account_execution_baseline(request: Request) -> RiskExecutionBaseline:
    """Only effective startup values and a non-secret namespace marker; no write route."""
    manager = getattr(request.app.state, "redis_manager", None)
    if manager is None:
        raise HTTPException(503, detail="ACCOUNT_RISK_EXECUTION_STORE_UNAVAILABLE")
    try:
        marker, revision = await (await manager.get_client()).mget(KEYSPACE_MARKER, BASELINE_REVISION_KEY)
        if isinstance(marker, bytes):
            marker = marker.decode("ascii")
        settings = ExecutionValues.from_engine(_get_risk_service(request).engine.settings)
        baseline = RiskExecutionBaseline(keyspace_marker=marker, settings=settings)
        if revision not in (baseline.revision, baseline.revision.encode()):
            raise RuntimeError("risk baseline revision mismatch")
        return baseline
    except (RedisError, RuntimeError, UnicodeError, ValidationError) as exc:
        raise HTTPException(503, detail="ACCOUNT_RISK_EXECUTION_STORE_UNAVAILABLE") from exc


@router.get("/risk/global-settings", summary="Get global risk settings")
async def get_global_settings(
    request: Request,
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
) -> dict[str, Any]:
    cache = _get_cache(request)
    settings = await cache.load_settings(adapter_id, broker_account_id=broker_account_id)
    if settings is None:
        problem = getattr(cache, "settings_problem", None) or {"reason": "missing", "fields": []}
        _, resolved_adapter = await cache._settings_target(adapter_id, broker_account_id)
        reference = await retired_settings_reference(await cache._client(), resolved_adapter) if resolved_adapter else {}
        raise HTTPException(status_code=409, detail=(
            "ACCOUNT_RISK_SETTINGS_REQUIRED: Account risk configuration is missing or invalid; "
            "configuration-dependent checks are NOT_EVALUATED. No fallback policy is used, "
            "and no new entry block is added. Save all account risk fields explicitly. "
            f"Problem: {json.dumps(problem)}. Legacy values (reference only, not effective): {json.dumps(reference)}"
        ))
    return _settings_response(settings, broker_account_id, adapter_id)


@router.post("/risk/global-settings", summary="Update global risk settings")
async def update_global_settings(
    request: Request,
    payload: dict[str, Any],
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
) -> dict[str, Any]:
    cache = _get_cache(request)
    if not str(broker_account_id or "").strip():
        raise HTTPException(status_code=422, detail="broker_account_id is required for account risk settings")
    # Reject invalid updates before first-use initialization can write anything.
    try:
        AccountRiskSettingsPayload.model_validate({**asdict(_default_global_settings()), **payload})
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    current = await cache.load_settings(adapter_id, broker_account_id=broker_account_id)
    if current is None:
        required = {key for key, field in AccountRiskSettingsPayload.model_fields.items() if field.is_required()}
        if not required.issubset(payload):
            raise HTTPException(status_code=409, detail=(
                "ACCOUNT_RISK_SETTINGS_REQUIRED: Supply all account risk fields explicitly; "
                "missing or invalid account configuration is not replaced by defaults or legacy settings."
            ))
    base = asdict(current) if current is not None else {}
    try:
        validated = AccountRiskSettingsPayload.model_validate({**base, **payload})
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    settings = GlobalRiskSettings(**validated.model_dump())
    await cache.save_settings(settings, adapter_id, broker_account_id=broker_account_id)
    if current is None or settings.stop_loss_execution != current.stop_loss_execution:
        service = getattr(request.app.state, "risk_service", None)
        if service is not None and service._state_store is not None:
            service._position_protection.invalidate_policy()
            service._position_protection.refresh_positions(await service._state_store.list_positions())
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
        "haltRelease": await cache.halt_release_status(),
        "halt_until": await cache.get_halt_until(),
        "loss_streak_trades": await cache.get_loss_streak_trades(),
        "loss_streak_days": await cache.get_loss_streak_days(),
        "today_drawdown_ratio": await cache.get_drawdown_ratio(),
        "day_date": await cache.get_day_date(),
        "daily_equity": daily_equity,
        "riskIdentity": await cache.identity_diagnostics(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/risk/global-halt/clear", summary="Clear global halt state")
async def clear_global_halt(
    request: Request,
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
    acknowledge_legacy_identity_unverified: bool = False,
    expected_scope_hash: str | None = None,
    reset_request_id: str | None = None,
    expected_halt_state_hash: str | None = None,
) -> dict[str, Any]:
    cache = _get_cache(request)
    bound = (
        await cache.bind_broker_account(broker_account_id)
        if broker_account_id
        else await cache.bind_adapter(str(adapter_id or ""))
    )
    if bound is None:
        return {"broker_account_id": broker_account_id, "adapter_id": adapter_id, "cleared": False}
    identity = await cache.identity_diagnostics()
    if expected_scope_hash and expected_scope_hash != identity["scopeHash"]:
        raise HTTPException(status_code=409, detail="Account risk target changed; refresh diagnostics")
    if acknowledge_legacy_identity_unverified:
        if not expected_scope_hash or expected_scope_hash != identity["scopeHash"]:
            raise HTTPException(status_code=409, detail="Account risk target changed; refresh diagnostics")
        # This explicit acknowledgement is limited to the legacy hold. Current
        # account halts and every historical ledger/snapshot remain untouched.
        try:
            await cache.acknowledge_legacy_halt()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        runtime = getattr(request.app.state, "global_runtime", None)
        if runtime is not None:
            await runtime.publish_halt_status(broker_account_id)
        return {"broker_account_id": broker_account_id, "adapter_id": adapter_id,
                "cleared": False, "legacyCleared": True,
                "riskIdentity": await cache.identity_diagnostics(),
                "currentAccountRiskStillApplies": True}
    replayed = False
    if reset_request_id is not None or expected_halt_state_hash is not None:
        try:
            reset_request_id = str(UUID(reset_request_id)) if reset_request_id is not None else str(uuid4())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="reset_request_id must be a UUID") from exc
        try:
            replayed = await cache.clear_bound_halt_once(reset_request_id, expected_state_hash=expected_halt_state_hash)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    else:
        try:
            await cache.clear_bound_halt()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    reset_scope_hash = identity["scopeHash"]
    current_bound = (await cache.bind_broker_account(broker_account_id) if broker_account_id
                     else await cache.bind_adapter(str(adapter_id or "")))
    target_changed = current_bound != bound
    current_halt = parse_account_risk_halt(
        "1" if await cache.is_stored_daily_halt() else "0", await cache.get_halt_until()
    )
    still_applies = current_halt.blocked(datetime.now(timezone.utc))
    identity = await cache.identity_diagnostics()
    runtime = getattr(request.app.state, "global_runtime", None)
    if runtime is not None:
        await runtime.publish_halt_status(broker_account_id)
    return {"broker_account_id": broker_account_id, "adapter_id": adapter_id,
            "cleared": not still_applies and not target_changed, "riskIdentity": identity,
            "currentAccountRiskStillApplies": still_applies,
            "resetScopeHash": reset_scope_hash, "targetChanged": target_changed,
            "resetRequestId": reset_request_id, "replayed": replayed,
            "haltRelease": await cache.halt_release_status(),
            "haltStateHash": await cache.halt_state_hash()}


@router.post(
    "/risk/global-halt/acknowledge-legacy",
    summary="Acknowledge an unverified legacy halt for the diagnosed account scope",
)
async def acknowledge_legacy_global_halt(
    request: Request,
    broker_account_id: str | None = None,
    adapter_id: str | None = None,
    acknowledge_legacy_identity_unverified: bool = False,
    expected_scope_hash: str | None = None,
) -> dict[str, Any]:
    # A distinct route is essential during mixed-version rollout: an old server
    # returns 404 instead of ignoring new query fields on its broad clear route.
    if not acknowledge_legacy_identity_unverified:
        raise HTTPException(status_code=409, detail="Explicit legacy identity acknowledgement is required")
    return await clear_global_halt(
        request, broker_account_id, adapter_id,
        acknowledge_legacy_identity_unverified=True,
        expected_scope_hash=expected_scope_hash,
    )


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
        return await runtime.describe_halt_status(adapter_id, broker_account_id=broker_account_id)
    cache = _get_cache(request)
    if broker_account_id:
        await cache.bind_broker_account(broker_account_id)
    elif adapter_id:
        await cache.bind_adapter(adapter_id)
    settings = await cache.load_settings(adapter_id, broker_account_id=broker_account_id)
    drawdown_ratio = await cache.get_drawdown_ratio()
    loss_streak_trades = await cache.get_loss_streak_trades()
    loss_streak_days = await cache.get_loss_streak_days()
    return {
        "settings_status": "CONFIGURED" if settings else "ACCOUNT_RISK_SETTINGS_REQUIRED",
        "haltRelease": await cache.halt_release_status(),
        "haltStateHash": await cache.halt_state_hash(),
        "evaluation_status": "EVALUATED" if settings else "NOT_EVALUATED",
        "settings_problem": getattr(cache, "settings_problem", None),
        "broker_account_id": broker_account_id,
        "adapter_id": adapter_id,
        "daily_halt": await cache.is_daily_halt(),
        "halt_until": await cache.get_halt_until(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "riskIdentity": await cache.identity_diagnostics(),
        "thresholds": {
            "max_drawdown_ratio": settings.max_drawdown_ratio if settings else None,
            "max_loss_streak_trades": settings.max_loss_streak_trades if settings else None,
            "consecutive_loss_days_threshold": settings.consecutive_loss_days_threshold if settings else None,
            "daily_max_loss": settings.daily_max_loss if settings else None,
            "single_trade_max_loss": settings.single_trade_max_loss if settings else None,
        },
        "metrics": {
            "drawdown_ratio": drawdown_ratio,
            "daily_pnl": None,
            "loss_streak_trades": loss_streak_trades,
            "loss_streak_days": loss_streak_days,
        },
        "triggers": {
            "drawdown": drawdown_ratio >= settings.max_drawdown_ratio if settings else None,
            "loss_streak_trades": loss_streak_trades >= settings.max_loss_streak_trades if settings else None,
            "daily_max_loss": None,
            "loss_streak_days": loss_streak_days >= settings.consecutive_loss_days_threshold if settings else None,
        },
    }

