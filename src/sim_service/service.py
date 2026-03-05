"""Database-backed orchestration for the Simulation service."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from .config import SimulationServiceSettings
from .repository import SimulationRepository
from .schemas import (
    SimEstimateRequest,
    SimRunDetailResponse,
    SimEstimateResponse,
    SimRunCreateRequest,
    SimRunResultResponse,
    SimRunStatusResponse,
    SimTemplatePayload,
)

__all__ = ["SimulationService"]


class SimulationService:
    """Provide deterministic simulation estimates backed by persistent storage."""

    def __init__(
        self,
        settings: SimulationServiceSettings | None = None,
        repository: SimulationRepository | None = None,
    ) -> None:
        self.settings = settings or SimulationServiceSettings()
        if repository is None:
            raise RuntimeError("SimulationService requires a database-backed repository")
        self._repository = repository

    async def estimate(self, payload: SimEstimateRequest) -> SimEstimateResponse:
        return await self._estimate_with_priority(payload, priority=0)

    async def create_run(self, payload: SimRunCreateRequest) -> SimRunStatusResponse:
        result = await self._estimate_with_priority(
            payload.request,
            priority=payload.priority or 0,
        )
        status = await self._repository.get_run(result.sim_run_id)
        if status is None:
            raise RuntimeError("Simulation run was not persisted")
        return status

    async def _estimate_with_priority(
        self,
        payload: SimEstimateRequest,
        *,
        priority: int,
    ) -> SimEstimateResponse:
        now = datetime.now(timezone.utc)
        sim_run_id = f"sr_{uuid4().hex[:12]}"
        exec_plan_id = f"ep_{uuid4().hex[:12]}"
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
            exec_plan_id=exec_plan_id,
        )
        await self._repository.create_completed_run(
            request=payload,
            result=result,
            priority=priority,
        )
        return result

    async def get_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        return await self._repository.get_run(sim_run_id)

    async def list_runs(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunStatusResponse]:
        return await self._repository.list_runs(
            limit=limit,
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )

    async def list_run_details(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunDetailResponse]:
        return await self._repository.list_run_details(
            limit=limit,
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )

    async def get_run_result(self, sim_run_id: str) -> SimRunResultResponse | None:
        return await self._repository.get_run_result(sim_run_id)

    async def cancel_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        return await self._repository.cancel_run(sim_run_id)

    async def list_templates(self) -> list[SimTemplatePayload]:
        return await self._repository.list_templates()

    async def upsert_template(self, payload: SimTemplatePayload) -> SimTemplatePayload:
        return await self._repository.upsert_template(payload)

    async def delete_template(self, template_id: str) -> bool:
        return await self._repository.delete_template(template_id)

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
