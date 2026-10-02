"""Configuration-center routes for cross-service Order Flow Studio settings."""

from __future__ import annotations

import hashlib
import json
import random
from datetime import datetime, timezone
from statistics import mean
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/config", tags=["config-center"])
compat_router = APIRouter(prefix="/api", tags=["config-center"], include_in_schema=False)

_ORDER_FLOW_CONFIG_KEY = "server:config:order_flow_studio"
_ORDER_FLOW_SNAPSHOTS_KEY = "server:config:order_flow_studio:snapshots"
_ORDER_FLOW_REPORTS_KEY = "server:config:order_flow_studio:reports"


class OrderFlowNodeConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    params: dict[str, Any] = Field(default_factory=dict)


class OrderFlowConfigPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: int = 1
    updated_at: str | None = None
    updated_by: str | None = None
    config: dict[str, OrderFlowNodeConfig] = Field(default_factory=dict)


class OrderFlowValidateResponse(BaseModel):
    ok: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    validated_at: str


class OrderFlowConfigSnapshot(BaseModel):
    version: int
    updated_at: str | None = None
    updated_by: str | None = None
    config: dict[str, OrderFlowNodeConfig] = Field(default_factory=dict)


class OrderFlowDryRunRequest(BaseModel):
    symbol: str = "MNQ"
    side: str = "SELL"
    quantity: float = Field(default=1.0, gt=0)
    strategy_id: str = "order-flow"
    reason: str = "order-flow-dry-run"
    scenario_preset: str | None = None
    mark_price: float | None = None
    entry_price: float | None = None


class OrderFlowDryRunResponse(BaseModel):
    report_id: str | None = None
    mode: str
    highlighted_stage: str
    path_replay: list[dict[str, Any]] = Field(default_factory=list)
    scenario_matrix: list[dict[str, Any]] = Field(default_factory=list)
    execution_plan_preview: dict[str, Any] = Field(default_factory=dict)
    experiment_report: dict[str, Any] = Field(default_factory=dict)
    evaluated_at: str


def _round_metric(value: float) -> float:
    return round(float(value), 2)


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def _percentile(sorted_values: list[float], ratio: float) -> float:
    if not sorted_values:
        return 0.0
    index = int(round((len(sorted_values) - 1) * ratio))
    return sorted_values[max(0, min(len(sorted_values) - 1, index))]


def _build_distribution(values: list[float], labels: list[tuple[str, float, float]]) -> list[dict[str, Any]]:
    total = len(values) or 1
    buckets: list[dict[str, Any]] = []
    for label, lower, upper in labels:
        count = sum(1 for value in values if lower <= value < upper)
        buckets.append(
            {
                "label": label,
                "lower": _round_metric(lower),
                "upper": _round_metric(upper),
                "probability": _round_metric(count / total),
            }
        )
    return buckets


def _default_order_flow_config() -> OrderFlowConfigPayload:
    now = datetime.now(timezone.utc).isoformat()
    return OrderFlowConfigPayload(
        version=1,
        updated_at=now,
        updated_by="system-default",
        config={
            "intent_ingest": OrderFlowNodeConfig(
                params={
                    "strategy_whitelist": [],
                    "symbol_filter": [],
                    "urgency_default": "normal",
                    "input_mapping": {
                        "symbol": "symbol",
                        "side": "side",
                        "quantity": "quantity",
                        "reason": "reason",
                        "strategy_id": "strategy_id",
                    },
                }
            ),
            "risk_gate": OrderFlowNodeConfig(
                params={
                    "cooldown_seconds": 30,
                    "min_position_qty": 1,
                    "reduce_only": True,
                    "allow_market_fallback": True,
                    "block_reason_template": "guardrail_blocked",
                }
            ),
            "sim_estimate": OrderFlowNodeConfig(
                params={
                    "run_mode": "sync",
                    "timeout_ms": 80,
                    "mc_paths": 5000,
                    "cache_policy": "prefer_cache",
                    "degrade_action": "fallback_current_flow",
                    "model_version": "default",
                }
            ),
            "plan_builder": OrderFlowNodeConfig(
                params={
                    "slices": 3,
                    "slice_interval_s": 5,
                    "limit_offset_ticks": 1,
                    "urgency_to_order_type": {
                        "normal": "LIMIT",
                        "high": "MARKET",
                    },
                    "fallback_order_type": "MARKET",
                }
            ),
            "orders_emit": OrderFlowNodeConfig(
                params={
                    "tif": "DAY",
                    "venue": "SMART",
                    "max_slippage": 2.0,
                    "retry_count": 1,
                    "allow_market_fallback": True,
                }
            ),
            "audit_trace": OrderFlowNodeConfig(
                params={
                    "trace_level": "full",
                    "sample_rate": 1.0,
                    "write_counterfactual_candidate": True,
                    "tags": ["order-flow-studio"],
                }
            ),
            "symbol_overrides": OrderFlowNodeConfig(
                params={
                    "rules": {
                        "MNQ": {
                            "sim_timeout_ms": 80,
                            "plan_slices": 3,
                        }
                    }
                }
            ),
            "strategy_overrides": OrderFlowNodeConfig(
                params={
                    "rules": {
                        "order-flow": {
                            "reduce_only": True,
                            "max_slippage": 2.0,
                        }
                    }
                }
            ),
            "feature_flags": OrderFlowNodeConfig(
                params={
                    "symbol_allowlist": [],
                    "strategy_allowlist": [],
                    "template_allowlist": [],
                    "rollout_percent": 100,
                    "runtime_simulation_mode": "shadow",
                    "runtime_max_p_loss": 0.35,
                    "runtime_min_fill_probability": 0.55,
                    "runtime_max_expected_slippage": 4.0,
                    "runtime_degrade_quantity_multiplier": 0.5,
                    "runtime_degrade_order_type": "LIMIT",
                    "runtime_degrade_limit_offset_ticks": 1,
                }
            ),
        },
    )


async def _get_redis_client(request: Request) -> Any:
    client = getattr(request.app.state, "redis_client", None)
    if client is not None:
        return client
    manager = getattr(request.app.state, "redis_manager", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Redis manager is not configured",
        )
    try:
        return await manager.get_client()
    except Exception as exc:  # pragma: no cover - runtime guard
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Redis client is unavailable",
        ) from exc


async def _load_order_flow_payload(client: Any) -> OrderFlowConfigPayload:
    raw = await client.get(_ORDER_FLOW_CONFIG_KEY)
    if not raw:
        payload = _default_order_flow_config()
        await client.set(
            _ORDER_FLOW_CONFIG_KEY,
            json.dumps(payload.model_dump(mode="json"), ensure_ascii=False),
        )
        return payload
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)
    try:
        decoded = json.loads(text)
    except json.JSONDecodeError:
        payload = _default_order_flow_config()
        await client.set(
            _ORDER_FLOW_CONFIG_KEY,
            json.dumps(payload.model_dump(mode="json"), ensure_ascii=False),
        )
        return payload
    return OrderFlowConfigPayload.model_validate(decoded)


async def _load_order_flow_reports(client: Any) -> list[dict[str, Any]]:
    raw = await client.get(_ORDER_FLOW_REPORTS_KEY)
    if not raw:
        return []
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    try:
        decoded = json.loads(text)
    except Exception:
        return []
    if not isinstance(decoded, list):
        return []
    return [item for item in decoded if isinstance(item, dict)]


async def _save_order_flow_report(client: Any, payload: dict[str, Any]) -> None:
    reports = await _load_order_flow_reports(client)
    reports.insert(0, payload)
    await client.set(_ORDER_FLOW_REPORTS_KEY, json.dumps(reports[:30], ensure_ascii=False))


@router.get(
    "/order-flow",
    response_model=OrderFlowConfigPayload,
    summary="Fetch the Order Flow Studio configuration",
)
async def get_order_flow_config(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderFlowConfigPayload:
    client = await _get_redis_client(request)
    return await _load_order_flow_payload(client)


@router.put(
    "/order-flow",
    response_model=OrderFlowConfigPayload,
    summary="Persist the Order Flow Studio configuration",
)
async def update_order_flow_config(
    payload: OrderFlowConfigPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderFlowConfigPayload:
    client = await _get_redis_client(request)
    current_raw = await client.get(_ORDER_FLOW_CONFIG_KEY)
    current_version = 0
    if current_raw:
        text = (
            current_raw.decode("utf-8", errors="replace")
            if isinstance(current_raw, bytes)
            else str(current_raw)
        )
        try:
            current = json.loads(text)
            current_version = int(current.get("version") or 0)
        except Exception:
            current_version = 0
    next_payload = payload.model_copy(
        update={
            "version": max(current_version + 1, int(payload.version or 1)),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "updated_by": getattr(user, "username", None) or getattr(user, "subject", None) or "anonymous",
        }
    )
    await client.set(
        _ORDER_FLOW_CONFIG_KEY,
        json.dumps(next_payload.model_dump(mode="json"), ensure_ascii=False),
    )
    snapshots_raw = await client.get(_ORDER_FLOW_SNAPSHOTS_KEY)
    snapshots: list[dict[str, Any]] = []
    if snapshots_raw:
        snapshot_text = (
            snapshots_raw.decode("utf-8", errors="replace")
            if isinstance(snapshots_raw, bytes)
            else str(snapshots_raw)
        )
        try:
            decoded_snapshots = json.loads(snapshot_text)
            if isinstance(decoded_snapshots, list):
                snapshots = [item for item in decoded_snapshots if isinstance(item, dict)]
        except Exception:
            snapshots = []
    snapshots.insert(
        0,
        {
            "version": next_payload.version,
            "updated_at": next_payload.updated_at,
            "updated_by": next_payload.updated_by,
            "config": next_payload.model_dump(mode="json")["config"],
        },
    )
    snapshots = snapshots[:20]
    await client.set(
        _ORDER_FLOW_SNAPSHOTS_KEY,
        json.dumps(snapshots, ensure_ascii=False),
    )
    return next_payload


@router.get(
    "/order-flow/snapshots",
    response_model=list[OrderFlowConfigSnapshot],
    summary="List recent Order Flow Studio configuration snapshots",
)
async def list_order_flow_snapshots(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[OrderFlowConfigSnapshot]:
    client = await _get_redis_client(request)
    raw = await client.get(_ORDER_FLOW_SNAPSHOTS_KEY)
    if not raw:
        payload = await _load_order_flow_payload(client)
        return [
            OrderFlowConfigSnapshot(
                version=payload.version,
                updated_at=payload.updated_at,
                updated_by=payload.updated_by,
                config=payload.config,
            )
        ]
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    try:
        decoded = json.loads(text)
    except Exception:
        decoded = []
    if not isinstance(decoded, list):
        decoded = []
    return [OrderFlowConfigSnapshot.model_validate(item) for item in decoded if isinstance(item, dict)]


@router.post(
    "/order-flow/validate",
    response_model=OrderFlowValidateResponse,
    summary="Validate the current Order Flow Studio configuration",
)
async def validate_order_flow_config(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderFlowValidateResponse:
    client = await _get_redis_client(request)
    payload = await _load_order_flow_payload(client)
    config = payload.config
    errors: list[str] = []
    warnings: list[str] = []
    required_nodes = (
        "intent_ingest",
        "risk_gate",
        "sim_estimate",
        "plan_builder",
        "orders_emit",
        "audit_trace",
    )
    for node_name in required_nodes:
        if node_name not in config:
            errors.append(f"missing node: {node_name}")
    sim_params = config.get("sim_estimate", OrderFlowNodeConfig()).params
    timeout_ms = int(sim_params.get("timeout_ms") or 0)
    mc_paths = int(sim_params.get("mc_paths") or 0)
    if timeout_ms <= 0:
        errors.append("sim_estimate.timeout_ms must be > 0")
    elif timeout_ms > 250:
        warnings.append("sim_estimate.timeout_ms is high for Phase 1 dry-run")
    if mc_paths <= 0:
        errors.append("sim_estimate.mc_paths must be > 0")
    elif mc_paths < 1000:
        warnings.append("sim_estimate.mc_paths is below the recommended baseline")
    plan_params = config.get("plan_builder", OrderFlowNodeConfig()).params
    slices = int(plan_params.get("slices") or 0)
    if slices <= 0:
        errors.append("plan_builder.slices must be > 0")
    elif slices > 8:
        warnings.append("plan_builder.slices is high and may reduce fill probability")
    orders_params = config.get("orders_emit", OrderFlowNodeConfig()).params
    max_slippage = float(orders_params.get("max_slippage") or 0)
    if max_slippage <= 0:
        warnings.append("orders_emit.max_slippage should be positive")
    for override_node in ("symbol_overrides", "strategy_overrides"):
        override_params = config.get(override_node, OrderFlowNodeConfig()).params
        rules = override_params.get("rules")
        if rules is not None and not isinstance(rules, dict):
            errors.append(f"{override_node}.rules must be an object")
    return OrderFlowValidateResponse(
        ok=not errors,
        errors=errors,
        warnings=warnings,
        validated_at=datetime.now(timezone.utc).isoformat(),
    )


@router.post(
    "/order-flow/dry-run",
    response_model=OrderFlowDryRunResponse,
    summary="Run a configuration-center dry-run preview for the current order flow",
)
async def dry_run_order_flow(
    payload: OrderFlowDryRunRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderFlowDryRunResponse:
    client = await _get_redis_client(request)
    current_payload = await _load_order_flow_payload(client)
    config = current_payload.config
    risk_params = config.get("risk_gate", OrderFlowNodeConfig()).params
    sim_params = config.get("sim_estimate", OrderFlowNodeConfig()).params
    plan_params = config.get("plan_builder", OrderFlowNodeConfig()).params
    orders_params = config.get("orders_emit", OrderFlowNodeConfig()).params
    cooldown_hit = False
    scenario_preset = (payload.scenario_preset or "").strip().lower()
    effective_entry_price = float(payload.entry_price or 0.0)
    effective_mark_price = float(payload.mark_price or payload.entry_price or 0.0)
    if scenario_preset == "p_loss_breach":
        if effective_entry_price <= 0:
            effective_entry_price = 21000.0
        effective_mark_price = max(0.0, effective_entry_price - 18.0)
    if scenario_preset == "cooldown_hit":
        cooldown_hit = True
    p_loss = min(
        0.95,
        round(
            0.08
            + min(float(payload.quantity), 10.0) * 0.03
            + max(
                0.0,
                abs(effective_mark_price - effective_entry_price),
            )
            * 0.01,
            4,
        ),
    )
    sim_timeout = int(sim_params.get("timeout_ms") or 0) > 200 or scenario_preset == "sim_timeout"
    p_loss_breach = p_loss >= 0.25
    orders_reject = scenario_preset == "orders_reject"
    order_type = "MARKET" if p_loss_breach else str(plan_params.get("fallback_order_type") or "LIMIT")
    highlighted_stage = "Audit Trace" if sim_timeout else "Plan Builder"
    if cooldown_hit:
        highlighted_stage = "Risk Gate"
    elif orders_reject:
        highlighted_stage = "Orders Emit"
    path_replay = [
        {
            "stage": "Intent Ingest",
            "status": "hit",
            "input": f"{payload.symbol} / {payload.side} / qty={payload.quantity}",
            "output": f"strategy_id={payload.strategy_id}",
        },
        {
            "stage": "Risk Gate",
            "status": "hit",
            "input": f"cooldown={risk_params.get('cooldown_seconds')} / reduce_only={risk_params.get('reduce_only')}",
            "output": "continue" if not cooldown_hit else "blocked",
        },
        {
            "stage": "Sim Estimate",
            "status": "degraded" if sim_timeout else "hit",
            "input": f"timeout={sim_params.get('timeout_ms')} / mc_paths={sim_params.get('mc_paths')}",
            "output": f"p_loss={p_loss}",
        },
        {
            "stage": "Plan Builder",
            "status": "hit",
            "input": f"slices={plan_params.get('slices')} / interval={plan_params.get('slice_interval_s')}",
            "output": f"order_type={order_type}",
        },
        {
            "stage": "Orders Emit",
            "status": "rejected" if orders_reject else "dry-run",
            "input": f"tif={orders_params.get('tif')} / retry={orders_params.get('retry_count')}",
            "output": "simulated reject" if orders_reject else "skip submit",
        },
        {
            "stage": "Audit Trace",
            "status": "hit",
            "input": f"sample_rate={config.get('audit_trace', OrderFlowNodeConfig()).params.get('sample_rate')}",
            "output": "counterfactual candidate recorded",
        },
    ]
    quantity = max(float(payload.quantity), 1.0)
    sample_size = max(1000, min(int(sim_params.get("mc_paths") or 5000), 100000))
    seed_source = json.dumps(
        {
            "symbol": payload.symbol,
            "side": payload.side,
            "quantity": payload.quantity,
            "strategy_id": payload.strategy_id,
            "reason": payload.reason,
            "scenario_preset": scenario_preset,
            "entry_price": effective_entry_price,
            "mark_price": effective_mark_price,
            "sim_params": sim_params,
            "plan_params": plan_params,
            "orders_params": orders_params,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    seed = int(hashlib.sha256(seed_source.encode("utf-8")).hexdigest()[:16], 16)
    rng = random.Random(seed)
    price_gap = abs(effective_mark_price - effective_entry_price)
    base_edge = max(0.5, price_gap * 0.4 + quantity * 0.35)
    base_fill_probability = _clamp(0.88 - (float(plan_params.get("slices") or 3) - 1.0) * 0.035, 0.35, 0.96)
    base_slippage = max(0.1, float(plan_params.get("limit_offset_ticks") or 1) * 0.28)
    scenario_specs = [
        {
            "name": "baseline",
            "label": "当前参数基线",
            "force_active": scenario_preset in {"", "none"},
            "outcome": "按当前配置进行概率实验",
            "p_loss_shift": 0.0,
            "fill_shift": 0.0,
            "slippage_shift": 0.0,
            "pnl_shift": 0.0,
            "timeout_rate": 0.02,
            "reject_rate": 0.01,
            "block_rate": 0.0,
        },
        {
            "name": "sim_timeout",
            "label": "仿真超时",
            "force_active": sim_timeout,
            "outcome": "降级到当前 order flow / fallback",
            "p_loss_shift": 0.08,
            "fill_shift": -0.07,
            "slippage_shift": 0.42,
            "pnl_shift": -0.85,
            "timeout_rate": 0.72,
            "reject_rate": 0.03,
            "block_rate": 0.0,
        },
        {
            "name": "p_loss_breach",
            "label": "高亏损概率",
            "force_active": p_loss_breach or scenario_preset == "p_loss_breach",
            "outcome": "提高 urgency，优先更快退出",
            "p_loss_shift": 0.16,
            "fill_shift": -0.04,
            "slippage_shift": 0.24,
            "pnl_shift": -1.35,
            "timeout_rate": 0.03,
            "reject_rate": 0.02,
            "block_rate": 0.0,
        },
        {
            "name": "cooldown_hit",
            "label": "风控冷却命中",
            "force_active": cooldown_hit,
            "outcome": "Risk Gate 阻断后续执行",
            "p_loss_shift": -0.03,
            "fill_shift": -0.86,
            "slippage_shift": 0.02,
            "pnl_shift": -0.25,
            "timeout_rate": 0.0,
            "reject_rate": 0.0,
            "block_rate": 0.94,
        },
        {
            "name": "orders_reject",
            "label": "订单拒绝",
            "force_active": orders_reject,
            "outcome": "下游拒单，进入审计与回放",
            "p_loss_shift": 0.1,
            "fill_shift": -0.23,
            "slippage_shift": 0.36,
            "pnl_shift": -0.92,
            "timeout_rate": 0.01,
            "reject_rate": 0.68,
            "block_rate": 0.0,
        },
    ]
    scenario_results: list[dict[str, Any]] = []
    baseline_summary: dict[str, Any] | None = None
    baseline_pnl_samples: list[float] = []
    baseline_p_loss_samples: list[float] = []
    for spec in scenario_specs:
        pnl_samples: list[float] = []
        p_loss_samples: list[float] = []
        fill_samples: list[float] = []
        slippage_samples: list[float] = []
        timeout_hits = 0
        reject_hits = 0
        block_hits = 0
        breach_hits = 0
        pass_count = 0
        for _ in range(sample_size):
            simulated_p_loss = _clamp(
                p_loss + spec["p_loss_shift"] + rng.gauss(0.0, 0.045),
                0.01,
                0.99,
            )
            if simulated_p_loss >= 0.25:
                breach_hits += 1
            blocked = rng.random() < spec["block_rate"]
            timeout_event = rng.random() < spec["timeout_rate"]
            reject_event = rng.random() < spec["reject_rate"]
            if blocked:
                simulated_fill = 0.0
                simulated_slippage = 0.0
                simulated_pnl = 0.0
                block_hits += 1
            else:
                simulated_fill = _clamp(
                    base_fill_probability + spec["fill_shift"] + rng.gauss(0.0, 0.06),
                    0.0,
                    0.99,
                )
                simulated_slippage = max(
                    0.0,
                    base_slippage + spec["slippage_shift"] + rng.gauss(0.0, 0.18),
                )
                simulated_pnl = (
                    base_edge * quantity * (1.0 - simulated_p_loss * 1.8)
                    + spec["pnl_shift"]
                    - simulated_slippage * quantity
                )
                if timeout_event:
                    timeout_hits += 1
                    simulated_pnl -= base_edge * 0.42
                    simulated_fill = _clamp(simulated_fill - 0.08, 0.0, 1.0)
                if reject_event:
                    reject_hits += 1
                    simulated_pnl -= base_edge * 0.56
                    simulated_fill = _clamp(simulated_fill - 0.14, 0.0, 1.0)
            if simulated_p_loss < 0.25 and simulated_fill >= 0.55 and not blocked:
                pass_count += 1
            pnl_samples.append(simulated_pnl)
            p_loss_samples.append(simulated_p_loss)
            fill_samples.append(simulated_fill)
            slippage_samples.append(simulated_slippage)
        sorted_pnl = sorted(pnl_samples)
        summary = {
            "name": spec["name"],
            "label": spec["label"],
            "selected": scenario_preset == spec["name"] or (spec["name"] == "baseline" and scenario_preset in {"", "none"}),
            "active": bool(spec["force_active"]),
            "outcome": spec["outcome"],
            "sample_size": sample_size,
            "mean_expected_pnl": _round_metric(mean(pnl_samples)),
            "median_expected_pnl": _round_metric(_percentile(sorted_pnl, 0.5)),
            "worst_case_pnl_p05": _round_metric(_percentile(sorted_pnl, 0.05)),
            "best_case_pnl_p95": _round_metric(_percentile(sorted_pnl, 0.95)),
            "p_loss_mean": _round_metric(mean(p_loss_samples)),
            "fill_probability_mean": _round_metric(mean(fill_samples)),
            "expected_slippage_mean": _round_metric(mean(slippage_samples)),
            "timeout_hit_rate": _round_metric(timeout_hits / sample_size),
            "reject_hit_rate": _round_metric(reject_hits / sample_size),
            "block_hit_rate": _round_metric(block_hits / sample_size),
            "breach_hit_rate": _round_metric(breach_hits / sample_size),
            "pass_rate": _round_metric(pass_count / sample_size),
            "verdict": (
                "建议阻断"
                if block_hits / sample_size >= 0.5
                else "建议快速退出"
                if mean(p_loss_samples) >= 0.35
                else "建议保留限价分片"
            ),
        }
        scenario_results.append(summary)
        if spec["name"] == "baseline":
            baseline_summary = summary
            baseline_pnl_samples = pnl_samples[:]
            baseline_p_loss_samples = p_loss_samples[:]
    baseline_summary = baseline_summary or scenario_results[0]
    scenario_matrix = [
        {
            "name": item["name"],
            "label": item["label"],
            "active": item["active"],
            "selected": item["selected"],
            "outcome": item["outcome"],
            "hit_rate": item["block_hit_rate"]
            if item["name"] == "cooldown_hit"
            else item["reject_hit_rate"]
            if item["name"] == "orders_reject"
            else item["timeout_hit_rate"]
            if item["name"] == "sim_timeout"
            else item["pass_rate"]
            if item["name"] == "baseline"
            else item["breach_hit_rate"],
            "mean_expected_pnl": item["mean_expected_pnl"],
            "p_loss_mean": item["p_loss_mean"],
            "verdict": item["verdict"],
        }
        for item in scenario_results
        if item["name"] != "baseline"
    ]
    execution_plan_preview = {
        "run_mode": sim_params.get("run_mode"),
        "timeout_ms": sim_params.get("timeout_ms"),
        "mc_paths": sim_params.get("mc_paths"),
        "slices": plan_params.get("slices"),
        "slice_interval_s": plan_params.get("slice_interval_s"),
        "order_type": order_type,
        "limit_offset_ticks": plan_params.get("limit_offset_ticks"),
        "fallback": plan_params.get("fallback_order_type"),
    }
    baseline_pnl_center = max(abs(float(baseline_summary["median_expected_pnl"] or 0.0)), 1.0)
    experiment_report = {
        "title": "Order Flow 参数实验报告",
        "sample_size": sample_size,
        "confidence_level": 0.95,
        "selected_scenario": scenario_preset or "none",
        "summary": {
            "expected_pnl_mean": baseline_summary["mean_expected_pnl"],
            "expected_pnl_median": baseline_summary["median_expected_pnl"],
            "p_loss_mean": baseline_summary["p_loss_mean"],
            "fill_probability_mean": baseline_summary["fill_probability_mean"],
            "expected_slippage_mean": baseline_summary["expected_slippage_mean"],
            "pass_rate": baseline_summary["pass_rate"],
            "worst_case_pnl_p05": baseline_summary["worst_case_pnl_p05"],
            "best_case_pnl_p95": baseline_summary["best_case_pnl_p95"],
            "recommended_action": baseline_summary["verdict"],
        },
        "distributions": {
            "expected_pnl": _build_distribution(
                baseline_pnl_samples,
                [
                    ("明显亏损", -baseline_pnl_center * 4.0, -baseline_pnl_center * 0.4),
                    ("轻微亏损", -baseline_pnl_center * 0.4, 0.0),
                    ("小幅盈利", 0.0, baseline_pnl_center * 0.5),
                    ("较好盈利", baseline_pnl_center * 0.5, baseline_pnl_center * 4.0),
                ],
            ),
            "p_loss": _build_distribution(
                baseline_p_loss_samples,
                [
                    ("低于 15%", 0.0, 0.15),
                    ("15% - 25%", 0.15, 0.25),
                    ("25% - 40%", 0.25, 0.40),
                    ("高于 40%", 0.40, 1.0),
                ],
            ),
        },
        "scenario_results": scenario_results,
        "evidence": {
            "dry_run_mode": True,
            "current_mode": "dry-run",
            "config_version": current_payload.version,
            "counterfactual_candidates": int(round(sample_size * float(config.get("audit_trace", OrderFlowNodeConfig()).params.get("sample_rate") or 1.0))),
            "related_sim_runs": 0,
            "related_live_runs": 0,
        },
        "recommendations": [
            "先看基线场景的通过率、P(loss) 与 P05 盈亏，再决定是否切换到 live。",
            "若高亏损概率场景下仍偏向 MARKET，优先收紧 slices、timeout 与 limit offset。",
            "若冷却命中或拒单场景通过率过低，应先修正风控阈值或 fallback，而不是继续调模板。",
        ],
    }
    response = OrderFlowDryRunResponse(
        report_id=f"ofr_{uuid4().hex[:12]}",
        mode="dry-run",
        highlighted_stage=highlighted_stage,
        path_replay=path_replay,
        scenario_matrix=scenario_matrix,
        execution_plan_preview=execution_plan_preview,
        experiment_report=experiment_report,
        evaluated_at=datetime.now(timezone.utc).isoformat(),
    )
    await _save_order_flow_report(
        client,
        {
            "report_id": response.report_id,
            "symbol": payload.symbol,
            "side": payload.side,
            "quantity": payload.quantity,
            "strategy_id": payload.strategy_id,
            "scenario_preset": scenario_preset or "none",
            "response": response.model_dump(mode="json"),
        },
    )
    return response


@router.get("/order-flow/reports", summary="List recent Order Flow experiment reports")
async def list_order_flow_reports(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict[str, Any]]:
    client = await _get_redis_client(request)
    reports = await _load_order_flow_reports(client)
    items: list[dict[str, Any]] = []
    for item in reports:
        response = item.get("response") if isinstance(item.get("response"), dict) else {}
        experiment_report = response.get("experiment_report") if isinstance(response, dict) else {}
        summary = experiment_report.get("summary") if isinstance(experiment_report, dict) else {}
        items.append(
            {
                "report_id": item.get("report_id"),
                "symbol": item.get("symbol"),
                "side": item.get("side"),
                "quantity": item.get("quantity"),
                "strategy_id": item.get("strategy_id"),
                "scenario_preset": item.get("scenario_preset"),
                "evaluated_at": response.get("evaluated_at"),
                "expected_pnl_mean": summary.get("expected_pnl_mean"),
                "p_loss_mean": summary.get("p_loss_mean"),
                "fill_probability_mean": summary.get("fill_probability_mean"),
                "recommended_action": summary.get("recommended_action"),
            }
        )
    return items


@router.get(
    "/order-flow/reports/{report_id}",
    response_model=OrderFlowDryRunResponse,
    summary="Fetch one Order Flow experiment report",
)
async def get_order_flow_report(
    report_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderFlowDryRunResponse:
    client = await _get_redis_client(request)
    reports = await _load_order_flow_reports(client)
    for item in reports:
        if str(item.get("report_id")) != report_id:
            continue
        response = item.get("response")
        if isinstance(response, dict):
            return OrderFlowDryRunResponse.model_validate(response)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order Flow report not found")


compat_router.include_router(router)
