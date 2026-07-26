"""Unified risk Spec summary endpoints."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Mapping

from fastapi import APIRouter, HTTPException, Query, Request, status

from src.risk.models import RiskRule
from src.risk_service.global_state import GlobalRiskCache
from src.risk_service.routes.global_settings import (
    _default_global_settings,
    _get_risk_service,
    _get_sim_runtime_repository,
    _resolve_execution_mode,
    _resolve_sim_flags,
)
from src.risk_service.schemas import (
    RiskRulePayload,
    RiskSpecRuleSummary,
    RiskSpecSummaryResponse,
)

__all__ = ["router"]

router = APIRouter(prefix="/risk", tags=["risk-spec"])


def _extract_exit_config(notes: str | None) -> dict[str, Any]:
    if not isinstance(notes, str):
        return {}
    text = notes.strip()
    if not text.startswith("exit_config:"):
        return {}
    raw = text.split(":", 1)[1].strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _scope_for_rule(rule: RiskRule) -> str:
    rule_type = (rule.rule_type or "").strip().lower()
    if rule_type == "strategy_exit":
        return "asset"
    if rule_type in {"strategy_spec", "strategy"}:
        return "strategy"
    if rule.symbol is None:
        return "global"
    return "asset"


def _build_rule_summary(rule: RiskRule) -> RiskSpecRuleSummary:
    payload = RiskRulePayload.from_domain(rule).model_dump(exclude_none=True, mode="json")
    rule_type = str(payload.get("rule_type") or rule.rule_type or "fixed")
    config: dict[str, Any] = dict(payload)
    config.pop("id", None)
    config.pop("db_id", None)
    exit_config = _extract_exit_config(rule.notes)
    if exit_config:
        config["exit_config"] = exit_config
    return RiskSpecRuleSummary(
        ruleId=rule.id,
        scope=_scope_for_rule(rule),
        symbol=rule.symbol,
        enabled=rule.enabled,
        ruleType=rule_type,
        config=config,
        notes=rule.notes,
    )


async def _load_global_settings(request: Request) -> dict[str, Any]:
    manager = getattr(request.app.state, "redis_manager", None)
    if manager is None:
        return asdict(_default_global_settings())
    cache = GlobalRiskCache(manager)
    settings = await cache.load_settings()
    if settings is None:
        settings = _default_global_settings()
    return asdict(settings)


async def _load_global_status(request: Request) -> dict[str, Any]:
    manager = getattr(request.app.state, "redis_manager", None)
    if manager is None:
        return {}
    cache = GlobalRiskCache(manager)
    return {
        "daily_halt": await cache.is_daily_halt(),
        "halt_until": await cache.get_halt_until(),
        "loss_streak_trades": await cache.get_loss_streak_trades(),
        "loss_streak_days": await cache.get_loss_streak_days(),
        "today_drawdown_ratio": await cache.get_drawdown_ratio(),
        "day_date": await cache.get_day_date(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


async def _load_halt_diagnostics(request: Request) -> dict[str, Any]:
    runtime = getattr(request.app.state, "global_runtime", None)
    if runtime is not None:
        payload = await runtime.describe_halt_status()
        return dict(payload) if isinstance(payload, Mapping) else {}
    settings = await _load_global_settings(request)
    status_payload = await _load_global_status(request)
    return {
        "daily_halt": bool(status_payload.get("daily_halt")),
        "halt_until": status_payload.get("halt_until"),
        "timestamp": status_payload.get("timestamp") or datetime.now(timezone.utc).isoformat(),
        "thresholds": {
            "max_drawdown_ratio": settings.get("max_drawdown_ratio"),
            "max_loss_streak_trades": settings.get("max_loss_streak_trades"),
            "consecutive_loss_days_threshold": settings.get("consecutive_loss_days_threshold"),
            "daily_max_loss": settings.get("daily_max_loss"),
            "single_trade_max_loss": settings.get("single_trade_max_loss"),
        },
        "metrics": {
            "drawdown_ratio": status_payload.get("today_drawdown_ratio"),
            "daily_pnl": None,
            "loss_streak_trades": status_payload.get("loss_streak_trades"),
            "loss_streak_days": status_payload.get("loss_streak_days"),
        },
        "triggers": {},
    }


async def _load_simulation_settings(request: Request) -> dict[str, Any]:
    risk_service = _get_risk_service(request)
    settings = risk_service.settings
    repository = _get_sim_runtime_repository(request)
    updated_at = datetime.now(timezone.utc).isoformat()
    execution_mode: str | None = None
    if repository is not None:
        persisted = await repository.load()
        if persisted is not None:
            payload, persisted_updated_at = persisted
            execution_mode = str(payload.get("execution_mode") or "").strip().lower() or None
            updated_at = str(persisted_updated_at or updated_at)
    if execution_mode:
        enabled, dry_run = _resolve_sim_flags(execution_mode)
    else:
        enabled = bool(getattr(settings, "sim_service_enabled", False))
        dry_run = bool(getattr(settings, "sim_service_dry_run", True))
        execution_mode = _resolve_execution_mode(enabled, dry_run)
    return {
        "enabled": enabled,
        "dry_run": dry_run,
        "execution_mode": execution_mode,
        "effective_mode": execution_mode,
        "simulation_active": bool(enabled or dry_run),
        "updated_at": updated_at,
    }


@router.get("/spec-summary", response_model=RiskSpecSummaryResponse, summary="Get unified risk Spec summary")
async def get_risk_spec_summary(
    request: Request,
    symbol: str | None = Query(None, description="Optional symbol used to scope mounted asset rules"),
) -> RiskSpecSummaryResponse:
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Risk service unavailable",
        )
    normalized_symbol = str(symbol or "").strip().upper() or None
    rules = await service.list_rules()
    strategy_rules: list[RiskSpecRuleSummary] = []
    asset_rules: list[RiskSpecRuleSummary] = []
    global_rules: list[RiskSpecRuleSummary] = []
    exit_templates: list[RiskSpecRuleSummary] = []
    for rule in rules:
        if normalized_symbol and rule.symbol and str(rule.symbol).strip().upper() != normalized_symbol:
            if (rule.rule_type or "").strip().lower() != "exit_template":
                continue
        summary = _build_rule_summary(rule)
        rule_type = (rule.rule_type or "").strip().lower()
        if rule_type == "exit_template":
            exit_templates.append(summary)
        elif summary.scope == "strategy":
            strategy_rules.append(summary)
        elif summary.scope == "global":
            global_rules.append(summary)
        else:
            asset_rules.append(summary)
    return RiskSpecSummaryResponse(
        generatedAt=datetime.now(timezone.utc).isoformat(),
        symbol=normalized_symbol,
        strategyRules=tuple(strategy_rules),
        assetRules=tuple(asset_rules),
        globalRules=tuple(global_rules),
        exitTemplates=tuple(exit_templates),
        globalSettings=await _load_global_settings(request),
        globalStatus=await _load_global_status(request),
        haltDiagnostics=await _load_halt_diagnostics(request),
        simulationSettings=await _load_simulation_settings(request),
    )


@router.get("/spec-counts", summary="Get compact risk Spec rule counts")
async def get_risk_spec_counts(request: Request) -> dict[str, object]:
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Risk service unavailable",
        )
    counts = {
        "strategy_rules": 0,
        "asset_rules": 0,
        "global_rules": 0,
        "exit_templates": 0,
    }
    for rule in await service.list_rules():
        rule_type = (rule.rule_type or "").strip().lower()
        if rule_type == "exit_template":
            counts["exit_templates"] += 1
        else:
            counts[f"{_scope_for_rule(rule)}_rules"] += 1
    return {
        "spec_version": "risk-spec/v0",
        **counts,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
