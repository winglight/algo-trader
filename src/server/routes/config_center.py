"""Configuration-center routes for cross-service Order Flow Studio settings."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from src.server.security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/config", tags=["config-center"])
compat_router = APIRouter(prefix="/api", tags=["config-center"], include_in_schema=False)

_ORDER_FLOW_CONFIG_KEY = "server:config:order_flow_studio"
_ORDER_FLOW_SNAPSHOTS_KEY = "server:config:order_flow_studio:snapshots"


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
    strategy_id: str = "workspace"
    reason: str = "workspace-dry-run"
    scenario_preset: str | None = None
    mark_price: float | None = None
    entry_price: float | None = None


class OrderFlowDryRunResponse(BaseModel):
    mode: str
    highlighted_stage: str
    path_replay: list[dict[str, Any]] = Field(default_factory=list)
    scenario_matrix: list[dict[str, Any]] = Field(default_factory=list)
    execution_plan_preview: dict[str, Any] = Field(default_factory=dict)
    evaluated_at: str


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
                        "workspace": {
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
    config = (await _load_order_flow_payload(client)).config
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
    scenario_matrix = [
        {"name": "sim_timeout", "active": sim_timeout, "outcome": "fallback current flow"},
        {"name": "p_loss_breach", "active": p_loss_breach, "outcome": "raise urgency / market fallback"},
        {"name": "cooldown_hit", "active": cooldown_hit, "outcome": "block downstream orders"},
        {"name": "orders_reject", "active": orders_reject, "outcome": "orders reject -> audit replay"},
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
    return OrderFlowDryRunResponse(
        mode="dry-run",
        highlighted_stage=highlighted_stage,
        path_replay=path_replay,
        scenario_matrix=scenario_matrix,
        execution_plan_preview=execution_plan_preview,
        evaluated_at=datetime.now(timezone.utc).isoformat(),
    )


compat_router.include_router(router)
