"""Unified risk Spec summary endpoints."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Mapping

from fastapi import APIRouter, HTTPException, Query, Request, status

from ati_shared_sdk.common.risk.models import RiskRule
from src.risk_service.global_state import GlobalRiskCache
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


async def _load_global_settings(cache: GlobalRiskCache | None) -> dict[str, Any]:
    if cache is None:
        return {}
    settings = await cache.load_settings()
    # UI reset suggestions and retired settings are never effective policies.
    return asdict(settings) if settings is not None else {}


async def _load_global_status(cache: GlobalRiskCache | None) -> dict[str, Any]:
    if cache is None:
        return {}
    return {
        "daily_halt": await cache.is_daily_halt(),
        "halt_until": await cache.get_halt_until(),
        "loss_streak_trades": await cache.get_loss_streak_trades(),
        "loss_streak_days": await cache.get_loss_streak_days(),
        "today_drawdown_ratio": await cache.get_drawdown_ratio(),
        "day_date": await cache.get_day_date(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


async def _load_halt_diagnostics(
    request: Request,
    settings: Mapping[str, Any],
    status_payload: Mapping[str, Any],
    settings_problem: Mapping[str, Any] | None,
) -> dict[str, Any]:
    runtime = getattr(request.app.state, "global_runtime", None)
    if runtime is not None:
        payload = await runtime.describe_halt_status()
        return dict(payload) if isinstance(payload, Mapping) else {}
    return {
        "settings_status": "CONFIGURED" if settings else "ACCOUNT_RISK_SETTINGS_REQUIRED",
        "evaluation_status": "EVALUATED" if settings else "NOT_EVALUATED",
        "settings_problem": settings_problem,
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
        "triggers": {} if settings else {
            "drawdown": None,
            "loss_streak_trades": None,
            "daily_max_loss": None,
            "loss_streak_days": None,
        },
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
    manager = getattr(request.app.state, "redis_manager", None)
    # Pin a single cache for policy and status reads so an account switch cannot
    # turn a missing-policy summary into another account's effective settings.
    cache = GlobalRiskCache(manager) if manager is not None else None
    global_settings = await _load_global_settings(cache)
    global_status = await _load_global_status(cache)
    return RiskSpecSummaryResponse(
        generatedAt=datetime.now(timezone.utc).isoformat(),
        symbol=normalized_symbol,
        strategyRules=tuple(strategy_rules),
        assetRules=tuple(asset_rules),
        globalRules=tuple(global_rules),
        exitTemplates=tuple(exit_templates),
        globalSettings=global_settings,
        globalStatus=global_status,
        haltDiagnostics=await _load_halt_diagnostics(
            request, global_settings, global_status,
            cache.settings_problem if cache is not None else {"reason": "unavailable", "fields": []},
        ),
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
