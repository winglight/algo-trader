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


class OrderFlowNodeConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    params: dict[str, Any] = Field(default_factory=dict)


class OrderFlowConfigPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: int = 1
    updated_at: str | None = None
    updated_by: str | None = None
    config: dict[str, OrderFlowNodeConfig] = Field(default_factory=dict)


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
    return next_payload


compat_router.include_router(router)
