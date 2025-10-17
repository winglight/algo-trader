"""In-memory plan and report management for the optimizer API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

__all__ = [
    "OptimizerPlan",
    "OptimizerPlanReport",
    "OptimizerPlanStore",
]


@dataclass(slots=True)
class OptimizerPlan:
    """Represents a scheduled optimisation plan."""

    id: str
    name: str
    strategy: str
    symbol: str
    algorithm: str
    base_metrics: list[str] = field(default_factory=list)
    feature_metrics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)
    start_date: str | None = None
    end_date: str | None = None
    frequency_minutes: int | None = None
    iterations: int | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    is_active: bool = False
    last_run_at: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "strategy": self.strategy,
            "symbol": self.symbol,
            "algorithm": self.algorithm,
            "base_metrics": list(self.base_metrics),
            "feature_metrics": list(self.feature_metrics),
            "parameters": dict(self.parameters),
            "start_date": self.start_date,
            "end_date": self.end_date,
            "frequency_minutes": self.frequency_minutes,
            "iterations": self.iterations,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "is_active": self.is_active,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
        }


@dataclass(slots=True)
class OptimizerPlanReport:
    """Metadata describing a plan execution task."""

    plan_id: str
    task_id: str
    state: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    report: dict[str, Any] | None = None
    runtime: dict[str, Any] | None = None
    message: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "state": self.state,
            "created_at": self.created_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "report": dict(self.report) if self.report else None,
            "runtime": dict(self.runtime) if self.runtime else None,
            "message": self.message,
        }


if TYPE_CHECKING:  # pragma: no cover - typing only
    from .plan_repository import OptimizerPlanRepository


class OptimizerPlanStore:
    """Lightweight repository for plans and their execution history."""

    def __init__(
        self,
        repository: "OptimizerPlanRepository",
        *,
        lock: asyncio.Lock | None = None,
    ) -> None:
        self._repository: OptimizerPlanRepository = repository
        self._plans: dict[str, OptimizerPlan] = {}
        self._reports: dict[str, list[OptimizerPlanReport]] = {}
        self._lock = lock or asyncio.Lock()

    async def startup(self) -> None:
        async with self._lock:
            plans = await self._repository.list_plans()
            self._plans = {plan.id: plan for plan in plans}
            self._reports = {
                plan.id: list(self._reports.get(plan.id, [])) for plan in plans
            }

    async def list_plans(self) -> list[OptimizerPlan]:
        async with self._lock:
            plans = list(self._plans.values())
        plans.sort(key=lambda item: item.updated_at, reverse=True)
        return plans

    async def get_plan(self, plan_id: str) -> OptimizerPlan:
        async with self._lock:
            return self._require_plan(plan_id)

    async def create_plan(self, payload: dict[str, Any]) -> OptimizerPlan:
        plan_id = str(uuid4())
        now = datetime.now(UTC)
        if "frequency_minutes" in payload:
            frequency_minutes = self._normalise_int(payload.get("frequency_minutes"))
        else:
            frequency_minutes = 1440

        candidate = OptimizerPlan(
            id=plan_id,
            name=str(payload.get("name") or "未命名计划"),
            strategy=str(payload.get("strategy") or ""),
            symbol=str(payload.get("symbol") or "").upper(),
            algorithm=str(payload.get("algorithm") or "grid"),
            base_metrics=list(payload.get("base_metrics") or []),
            feature_metrics=list(payload.get("feature_metrics") or []),
            parameters=dict(payload.get("parameters") or {}),
            start_date=self._normalise_date(payload.get("start_date")),
            end_date=self._normalise_date(payload.get("end_date")),
            frequency_minutes=frequency_minutes,
            iterations=self._normalise_int(payload.get("iterations")),
            created_at=now,
            updated_at=now,
        )
        async with self._lock:
            stored = await self._repository.create(candidate)
            self._plans[stored.id] = stored
            self._reports.setdefault(stored.id, [])
            return stored

    async def update_plan(self, plan_id: str, payload: dict[str, Any]) -> OptimizerPlan:
        async with self._lock:
            plan = self._require_plan(plan_id)
            plan.name = str(payload.get("name") or plan.name)
            plan.strategy = str(payload.get("strategy") or plan.strategy)
            if "symbol" in payload and payload["symbol"]:
                plan.symbol = str(payload["symbol"]).upper()
            if "algorithm" in payload and payload["algorithm"]:
                plan.algorithm = str(payload["algorithm"])
            if "base_metrics" in payload:
                plan.base_metrics = list(payload.get("base_metrics") or [])
            if "feature_metrics" in payload:
                plan.feature_metrics = list(payload.get("feature_metrics") or [])
            if "parameters" in payload and isinstance(payload["parameters"], dict):
                plan.parameters = dict(payload["parameters"])
            if "start_date" in payload:
                plan.start_date = self._normalise_date(payload.get("start_date"))
            if "end_date" in payload:
                plan.end_date = self._normalise_date(payload.get("end_date"))
            if "frequency_minutes" in payload:
                plan.frequency_minutes = self._normalise_int(payload.get("frequency_minutes"))
            if "iterations" in payload:
                plan.iterations = self._normalise_int(payload.get("iterations"))
            plan.updated_at = datetime.now(UTC)
            updated = await self._repository.update(plan)
            self._plans[plan_id] = updated
            return updated

    async def delete_plan(self, plan_id: str) -> bool:
        async with self._lock:
            deleted = await self._repository.delete(plan_id)
            if deleted:
                self._plans.pop(plan_id, None)
                self._reports.pop(plan_id, None)
            return deleted

    async def set_active(self, plan_id: str, *, active: bool) -> OptimizerPlan:
        async with self._lock:
            plan = self._require_plan(plan_id)
            plan.is_active = active
            plan.updated_at = datetime.now(UTC)
            updated = await self._repository.update(plan)
            self._plans[plan_id] = updated
            return updated

    async def run_plan(self, plan_id: str) -> OptimizerPlanReport:
        async with self._lock:
            plan = self._require_plan(plan_id)
            task_id = str(uuid4())
            now = datetime.now(UTC)
            report = OptimizerPlanReport(
                plan_id=plan_id,
                task_id=task_id,
                state="running",
                created_at=now,
                report={
                    "summary": {
                        "best_sharpe": None,
                        "best_max_drawdown": None,
                        "successful_combinations": 0,
                        "tested_combinations": 0,
                    }
                },
                runtime={
                    "status": "running",
                    "expected_duration_seconds": None,
                    "actual_duration_seconds": 0,
                    "tests_per_second": 0.0,
                    "estimated_total_combinations": None,
                    "actual_total_combinations": 0,
                },
            )
            self._reports.setdefault(plan_id, []).insert(0, report)
            plan.updated_at = now
            plan.last_run_at = now
            updated = await self._repository.update(plan)
            self._plans[plan_id] = updated
            return report

    async def list_reports(self, plan_id: str) -> list[OptimizerPlanReport]:
        async with self._lock:
            reports = list(self._reports.get(plan_id, []))
        return reports

    async def complete_task(self, task_id: str, *, state: str) -> bool:
        async with self._lock:
            for reports in self._reports.values():
                for report in reports:
                    if report.task_id == task_id:
                        report.state = state
                        report.completed_at = datetime.now(UTC)
                        if report.runtime is not None:
                            report.runtime = {
                                **report.runtime,
                                "status": state,
                                "actual_duration_seconds": report.runtime.get("actual_duration_seconds", 0),
                            }
                        return True
        return False

    def _require_plan(self, plan_id: str) -> OptimizerPlan:
        try:
            return self._plans[plan_id]
        except KeyError as exc:  # pragma: no cover - defensive guard
            raise KeyError(f"plan {plan_id} not found") from exc

    @staticmethod
    def _normalise_date(value: Any) -> str | None:
        if value in {None, ""}:
            return None
        if isinstance(value, datetime):
            return value.date().isoformat()
        text = str(value).strip()
        if not text:
            return None
        try:
            datetime.strptime(text, "%Y-%m-%d")
            return text
        except ValueError:
            return text

    @staticmethod
    def _normalise_int(value: Any) -> int | None:
        if value in {None, ""}:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
