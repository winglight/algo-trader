"""In-memory orchestration for the Simulation service."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from .config import SimulationServiceSettings
from .schemas import (
    SimEstimateRequest,
    SimEstimateResponse,
    SimRunCreateRequest,
    SimRunResultResponse,
    SimRunStatusResponse,
    SimTemplatePayload,
)

__all__ = ["SimulationService"]


@dataclass(slots=True)
class _StoredRun:
    status: str
    created_at: datetime
    updated_at: datetime
    result: SimEstimateResponse | None = None


class SimulationService:
    """Provide deterministic lightweight simulation estimates for Phase 0/1."""

    def __init__(self, settings: SimulationServiceSettings | None = None) -> None:
        self.settings = settings or SimulationServiceSettings()
        self._lock = asyncio.Lock()
        self._runs: dict[str, _StoredRun] = {}
        self._templates: dict[str, SimTemplatePayload] = {}

    async def estimate(self, payload: SimEstimateRequest) -> SimEstimateResponse:
        now = datetime.now(timezone.utc)
        sim_run_id = f"sr_{uuid4().hex[:12]}"
        quantity = self._to_float(payload.trade_candidate.get("quantity"), default=0.0)
        entry_price = self._to_float(payload.trade_candidate.get("entry_price"), default=0.0)
        mark_price = self._to_float(payload.trade_candidate.get("mark_price"), default=entry_price)
        horizon = self._to_float(payload.payoff_spec.get("horizon_s"), default=30.0)
        time_in_position = self._to_float(
            payload.trade_candidate.get("time_in_position_s"),
            default=0.0,
        )
        price_gap = abs(entry_price - mark_price)
        expected_slippage = max(1.0, round(0.25 + (quantity * 0.5) + price_gap, 2))
        p_loss = min(0.95, round(0.08 + min(quantity, 10.0) * 0.03 + price_gap * 0.01, 4))
        fill_prob = max(0.05, round(0.98 - min(quantity, 10.0) * 0.03, 4))
        ev_pnl = round((mark_price - entry_price) * quantity - expected_slippage, 2)
        urgency = "high" if p_loss >= 0.25 or time_in_position > max(60.0, horizon) else "normal"

        result = SimEstimateResponse(
            status="ok",
            sim_run_id=sim_run_id,
            cache_hit=False,
            summary={
                "ev_pnl": ev_pnl,
                "p_loss": p_loss,
                "var_95": round(ev_pnl - expected_slippage * 6.0, 2),
                "es_95": round(ev_pnl - expected_slippage * 8.0, 2),
                "expected_slippage": expected_slippage,
                "fill_prob_30s": fill_prob,
            },
            recommendations={
                "exit_urgency": urgency,
                "suggested_exec_plan": {
                    "plan_type": "time_sliced",
                    "slices": 1 if urgency == "high" else 3,
                    "slice_interval_s": 3 if urgency == "high" else 5,
                    "order_type": "MARKET" if urgency == "high" else "LIMIT",
                    "limit_offset_ticks": 0 if urgency == "high" else 1,
                    "fallback": {"order_type": "MARKET", "after_s": 8 if urgency == "high" else 12},
                },
            },
            diagnostics={
                "latency_ms": min(payload.timeout_ms or self.settings.default_timeout_ms, 20),
                "weights_effective_n": None,
                "warnings": [],
                "evaluated_at": now.isoformat(),
            },
        )
        async with self._lock:
            self._runs[sim_run_id] = _StoredRun(
                status="completed",
                created_at=now,
                updated_at=now,
                result=result,
            )
        return result

    async def create_run(self, payload: SimRunCreateRequest) -> SimRunStatusResponse:
        result = await self.estimate(payload.request)
        stored = self._runs[result.sim_run_id]
        return SimRunStatusResponse(
            sim_run_id=result.sim_run_id,
            status=stored.status,  # type: ignore[arg-type]
            created_at=stored.created_at,
            updated_at=stored.updated_at,
        )

    async def get_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        async with self._lock:
            stored = self._runs.get(sim_run_id)
            if stored is None:
                return None
            return SimRunStatusResponse(
                sim_run_id=sim_run_id,
                status=stored.status,  # type: ignore[arg-type]
                created_at=stored.created_at,
                updated_at=stored.updated_at,
            )

    async def get_run_result(self, sim_run_id: str) -> SimRunResultResponse | None:
        async with self._lock:
            stored = self._runs.get(sim_run_id)
            if stored is None:
                return None
            return SimRunResultResponse(
                sim_run_id=sim_run_id,
                status=stored.status if stored.status in {"completed", "cancelled", "failed"} else "failed",
                result=stored.result,
            )

    async def cancel_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        async with self._lock:
            stored = self._runs.get(sim_run_id)
            if stored is None:
                return None
            stored.status = "cancelled"
            stored.updated_at = datetime.now(timezone.utc)
            return SimRunStatusResponse(
                sim_run_id=sim_run_id,
                status="cancelled",
                created_at=stored.created_at,
                updated_at=stored.updated_at,
            )

    async def list_templates(self) -> list[SimTemplatePayload]:
        async with self._lock:
            return list(self._templates.values())

    async def upsert_template(self, payload: SimTemplatePayload) -> SimTemplatePayload:
        async with self._lock:
            self._templates[payload.template_id] = payload
            return payload

    @staticmethod
    def _to_float(value: Any, *, default: float) -> float:
        if isinstance(value, bool):
            return float(int(value))
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return default
            try:
                return float(text)
            except ValueError:
                return default
        return default
