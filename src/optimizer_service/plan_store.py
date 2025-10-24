"""In-memory plan and report management for the optimizer API."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Mapping, Sequence
from uuid import uuid4

from . import combinations_store
from .chunk_utils import extract_chunk_combinations, normalise_chunk_payload
from .report_utils import (
    TOP_COMBINATION_LIMIT,
    ensure_uri,
    normalise_fail_reasons,
    normalise_mapping,
    normalise_summary,
    normalise_top_combinations,
    sanitize_report_value,
    truncate_text,
)
from .streaming_sink import load_streamed_combinations

__all__ = [
    "OptimizerPlan",
    "OptimizerPlanReport",
    "OptimizerPlanStore",
]


_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class OptimizerPlan:
    """Represents a scheduled optimisation plan."""

    name: str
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
    id: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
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
    job_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    report: dict[str, Any] | None = None
    runtime: dict[str, Any] | None = None
    message: str | None = None
    last_progress: dict[str, Any] | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "state": self.state,
            "job_id": self.job_id,
            "created_at": self.created_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "report": dict(self.report) if self.report else None,
            "runtime": dict(self.runtime) if self.runtime else None,
            "message": self.message,
        }


if TYPE_CHECKING:  # pragma: no cover - typing only
    from .models import OptimizerJobSnapshot, OptimizerParameterSpace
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
        self._job_index: dict[str, OptimizerPlanReport] = {}
        self._lock = lock or asyncio.Lock()

    async def startup(self) -> None:
        async with self._lock:
            plans = await self._repository.list_plans()
            self._plans = {plan.id: plan for plan in plans}
            self._reports = {
                plan.id: list(self._reports.get(plan.id, [])) for plan in plans
            }
            self._job_index = {}
            for reports in self._reports.values():
                for report in reports:
                    if report.job_id:
                        self._job_index[report.job_id] = report

    async def list_plans(self) -> list[OptimizerPlan]:
        async with self._lock:
            plans = list(self._plans.values())
        plans.sort(key=lambda item: item.updated_at, reverse=True)
        return plans

    async def get_plan(self, plan_id: str) -> OptimizerPlan:
        async with self._lock:
            return self._require_plan(plan_id)

    async def create_plan(self, payload: dict[str, Any]) -> OptimizerPlan:
        now = datetime.now(UTC)
        if "frequency_minutes" in payload:
            frequency_minutes = self._normalise_int(payload.get("frequency_minutes"))
        else:
            frequency_minutes = 1440

        candidate = OptimizerPlan(
            id="",
            name=str(payload.get("name") or "未命名计划"),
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
                removed_reports = self._reports.pop(plan_id, [])
                for entry in list(self._job_index.items()):
                    if entry[1] in removed_reports:
                        self._job_index.pop(entry[0], None)
        if deleted:
            try:
                combinations_store.delete_plan_data(plan_id)
            except Exception:  # pragma: no cover - defensive logging
                _LOGGER.exception(
                    "Failed to remove optimizer data directory for plan %s", plan_id
                )
        return deleted

    async def set_active(self, plan_id: str, *, active: bool) -> OptimizerPlan:
        async with self._lock:
            plan = self._require_plan(plan_id)
            plan.is_active = active
            plan.updated_at = datetime.now(UTC)
            updated = await self._repository.update(plan)
            self._plans[plan_id] = updated
            return updated

    async def run_plan(
        self,
        plan_id: str,
        *,
        job_id: str | None = None,
        parameter_space: "OptimizerParameterSpace" | None = None,
    ) -> OptimizerPlanReport:
        async with self._lock:
            plan = self._require_plan(plan_id)
            task_id = str(uuid4())
            now = datetime.now(UTC)
            report = OptimizerPlanReport(
                plan_id=plan_id,
                task_id=task_id,
                state="running",
                job_id=job_id,
                created_at=now,
                report={
                    "summary": {
                        "best_sharpe": None,
                        "best_max_drawdown": None,
                        "successful_combinations": 0,
                        "tested_combinations": 0,
                    },
                    "top_combinations": [],
                    "results": [],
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
            if parameter_space is not None:
                try:
                    report.runtime = {
                        **(report.runtime or {}),
                        "estimated_total_combinations": parameter_space.combinations_count(),
                    }
                except Exception:
                    pass
            self._reports.setdefault(plan_id, []).insert(0, report)
            if job_id:
                self._job_index[job_id] = report
            plan.updated_at = now
            plan.last_run_at = now
            updated = await self._repository.update(plan)
            self._plans[plan_id] = updated
            return report

    async def list_reports(self, plan_id: str) -> list[OptimizerPlanReport]:
        async with self._lock:
            reports = list(self._reports.get(plan_id, []))
        return reports

    async def complete_task(
        self,
        task_id: str,
        *,
        state: str,
        job_id: str | None = None,
        result: Mapping[str, Any] | None = None,
        message: str | None = None,
        last_progress: Mapping[str, Any] | None = None,
    ) -> bool:
        async with self._lock:
            report = None
            if job_id and job_id in self._job_index:
                report = self._job_index.pop(job_id)
            if report is None:
                for reports in self._reports.values():
                    for candidate in reports:
                        if candidate.task_id == task_id:
                            report = candidate
                            break
                    if report is not None:
                        break
            if report is None:
                return False
            normalised_state = state.strip().lower() if isinstance(state, str) else ""
            report.state = state
            report.job_id = job_id or report.job_id
            report.completed_at = datetime.now(UTC)
            if last_progress is not None:
                report.last_progress = dict(last_progress)
            runtime = dict(report.runtime or {})
            runtime["status"] = state
            if last_progress is not None:
                total = _safe_int(last_progress.get("total")) or _safe_int(
                    last_progress.get("index")
                )
                if total is not None:
                    runtime["actual_total_combinations"] = total
            chunk_payload: dict[str, Any] | None = None
            if result is not None:
                (
                    summary,
                    combinations,
                    summary_combinations_uri,
                    top_combinations,
                ) = self._build_report_summary(result, report.last_progress)
                summary = dict(summary)
                details_payload = result.get("summary")
                if not isinstance(details_payload, Mapping):
                    details_payload = result.get("metrics")
                details = normalise_summary(details_payload)
                chunk_payload = normalise_chunk_payload(result.get("chunks"))
                best_parameters = normalise_mapping(result.get("best_parameters"))
                report_payload: dict[str, Any] = {
                    "best_parameters": best_parameters,
                }
                if top_combinations:
                    compact_combinations = [dict(entry) for entry in top_combinations]
                else:
                    compact_combinations = []
                report_payload["top_combinations"] = compact_combinations
                report_payload["results"] = list(compact_combinations)
                if details:
                    report_payload["details"] = details
                if chunk_payload:
                    report_payload["chunks"] = chunk_payload
                horizons_payload = result.get("horizons")
                if isinstance(horizons_payload, Mapping) and horizons_payload:
                    report_payload["horizons"] = normalise_mapping(horizons_payload)
                candidate_uris: list[str | None] = []
                selected_summary_uri = _select_combination_uri(summary_combinations_uri)
                if selected_summary_uri:
                    candidate_uris.append(selected_summary_uri)
                candidate_uris.extend(
                    _collect_candidate_combination_uris(
                        result,
                        details,
                        chunk_payload,
                    )
                )
                combinations_uri: str | None = None
                for candidate in candidate_uris:
                    if candidate:
                        normalised = ensure_uri(candidate)
                        if normalised:
                            combinations_uri = normalised
                            break
                if combinations_uri:
                    report_payload["combinations_uri"] = combinations_uri
                fail_reasons = normalise_fail_reasons(result.get("fail_reasons"))
                if not fail_reasons and details:
                    fail_reasons = normalise_fail_reasons(details.pop("fail_reasons", None))
                summary_failures = normalise_fail_reasons(summary.pop("fail_reasons", None))
                if summary_failures:
                    fail_reasons = fail_reasons or summary_failures
                if fail_reasons:
                    report_payload["fail_reasons"] = fail_reasons
                report_payload["summary"] = summary
                report.report = report_payload
                metrics = report_payload.get("details") or report_payload.get("summary", {})
                completed_at = result.get("completed_at")
                if isinstance(completed_at, datetime):
                    duration = (completed_at - report.created_at).total_seconds()
                else:
                    duration = runtime.get("actual_duration_seconds", 0)
                duration = max(0.0, float(duration))
                runtime["actual_duration_seconds"] = duration
                actual_total = runtime.get("actual_total_combinations")
                if actual_total is None:
                    actual_total = summary.get("tested_combinations")
                    runtime["actual_total_combinations"] = actual_total
                try:
                    total_combos = int(actual_total) if actual_total is not None else 0
                except (TypeError, ValueError):
                    total_combos = 0
                runtime["tests_per_second"] = (
                    total_combos / duration if duration > 0 else runtime.get("tests_per_second", 0.0)
                )
                if isinstance(metrics, Mapping) and "objective" in metrics:
                    runtime.setdefault("objective", metrics.get("objective"))
                completed_at_value = None
                completed_at_result = (
                    result.get("completed_at") if isinstance(result, Mapping) else None
                )
                if isinstance(completed_at_result, datetime):
                    completed_at_value = completed_at_result
                elif report.completed_at is not None:
                    completed_at_value = report.completed_at
                chunk_index = _safe_int(result.get("chunk_index"))
                if chunk_index is None:
                    chunk_index = _safe_int(result.get("chunk"))

                persisted = False
                if not combinations_store.is_pyarrow_available():
                    _LOGGER.warning(
                        "Skipping persistence of optimizer combinations for plan %s task %s: pyarrow is not available.",
                        report.plan_id,
                        report.task_id,
                    )
                else:
                    persist_kwargs = {
                        "plan_id": report.plan_id,
                        "task_id": report.task_id,
                        "result": result,
                        "job_id": report.job_id,
                        "summary": summary,
                        "score": summary.get("best_score") if summary else None,
                    }
                    if completed_at_value is not None:
                        persist_kwargs["completed_at"] = completed_at_value
                    persist_kwargs.setdefault(
                        "base_path", combinations_store.OPTIMIZER_DATA_ROOT
                    )
                    chunk_count = _safe_int(result.get("chunk_count"))
                    remaining = None
                    if (
                        chunk_index is not None
                        and chunk_count is not None
                        and chunk_count > 0
                    ):
                        remaining = chunk_count - chunk_index
                    try:
                        if (
                            chunk_index is not None
                            and remaining is not None
                            and remaining > 0
                            and combinations
                        ):
                            combinations_store.write_task_combinations(
                                combinations=combinations,
                                chunk_index=chunk_index,
                                **persist_kwargs,
                            )
                            persisted = True
                        elif combinations_uri:
                            combinations_store.write_task_combinations(
                                parquet_uri=combinations_uri,
                                **persist_kwargs,
                            )
                            persisted = True
                            if chunk_index is not None:
                                combinations_store.cleanup_task_chunk_files(
                                    report.plan_id,
                                    report.task_id,
                                    base_path=persist_kwargs.get("base_path"),
                                )
                        elif combinations:
                            if (
                                chunk_index is not None
                                and remaining is not None
                                and remaining <= 0
                            ):
                                combinations_store.write_task_combinations(
                                    combinations=combinations,
                                    chunk_index=chunk_index,
                                    **persist_kwargs,
                                )
                                merged = combinations_store.merge_task_combination_chunks(
                                    report.plan_id,
                                    report.task_id,
                                    base_path=persist_kwargs.get("base_path"),
                                )
                                if merged is not None:
                                    persisted = True
                                else:
                                    combinations_store.write_task_combinations(
                                        combinations=combinations,
                                        **persist_kwargs,
                                    )
                                    persisted = True
                            else:
                                combinations_store.write_task_combinations(
                                    combinations=combinations,
                                    **persist_kwargs,
                                )
                                persisted = True
                                if chunk_index is not None and normalised_state in {
                                    "completed",
                                    "stopped",
                                }:
                                    combinations_store.cleanup_task_chunk_files(
                                        report.plan_id,
                                        report.task_id,
                                        base_path=persist_kwargs.get("base_path"),
                                    )
                        elif (
                            chunk_index is not None
                            and normalised_state in {"completed", "stopped"}
                            and combinations_store.merge_task_combination_chunks(
                                report.plan_id,
                                report.task_id,
                                base_path=persist_kwargs.get("base_path"),
                            )
                            is not None
                        ):
                            persisted = True
                    except Exception:  # pragma: no cover - log unexpected errors
                        _LOGGER.exception(
                            "Failed to persist optimizer combinations for plan %s task %s",
                            report.plan_id,
                            report.task_id,
                        )

                if not persisted:
                    _LOGGER.warning(
                        "Skipping persistence of optimizer combinations for plan %s task %s: no combinations available in result.",
                        report.plan_id,
                        report.task_id,
                    )
            if message is not None:
                report.message = truncate_text(str(message))
            if chunk_payload:
                runtime["chunks"] = chunk_payload
            report.runtime = runtime
            if normalised_state == "deleted":
                try:
                    combinations_store.delete_task_data(report.plan_id, report.task_id)
                except Exception:  # pragma: no cover - defensive logging
                    _LOGGER.exception(
                        "Failed to remove optimizer combinations for plan %s task %s",
                        report.plan_id,
                        report.task_id,
                    )
            return True
        return False

    async def handle_job_result(
        self,
        snapshot: "OptimizerJobSnapshot",
        last_progress: Mapping[str, Any] | None = None,
    ) -> None:
        payload: Mapping[str, Any] | None
        if snapshot.result is not None:
            payload_dict: dict[str, Any] = {
                "best_parameters": dict(snapshot.result.best_parameters),
                "summary": dict(snapshot.result.summary),
                "samples": snapshot.result.samples,
                "completed_at": snapshot.result.completed_at,
            }
            if snapshot.result.horizons:
                payload_dict["horizons"] = {
                    str(horizon): dict(values)
                    for horizon, values in snapshot.result.horizons.items()
                }
            if snapshot.result.combinations:
                payload_dict["combinations"] = [
                    dict(entry) for entry in snapshot.result.combinations
                ]
            if snapshot.result.combinations_uri:
                payload_dict["combinations_uri"] = snapshot.result.combinations_uri
            chunk_meta = snapshot.metadata.get("_chunks")
            chunk_payload = normalise_chunk_payload(chunk_meta)
            if chunk_payload:
                payload_dict["chunks"] = chunk_payload
            payload = payload_dict
        else:
            payload = None
        await self.complete_task(
            snapshot.id,
            state=snapshot.status.value,
            job_id=snapshot.id,
            result=payload,
            message=snapshot.error,
            last_progress=last_progress,
        )

    def _require_plan(self, plan_id: str) -> OptimizerPlan:
        try:
            return self._plans[plan_id]
        except KeyError as exc:  # pragma: no cover - defensive guard
            raise KeyError(f"plan {plan_id} not found") from exc

    @staticmethod
    def _build_report_summary(
        result: Mapping[str, Any],
        last_progress: Mapping[str, Any] | None,
    ) -> tuple[dict[str, Any], list[Mapping[str, Any]], str | None, list[dict[str, Any]]]:
        summary_payload = result.get("summary")
        metrics_map = dict(summary_payload) if isinstance(summary_payload, Mapping) else {}
        if not metrics_map:
            legacy_metrics = result.get("metrics")
            if isinstance(legacy_metrics, Mapping):
                metrics_map = dict(legacy_metrics)
        combinations_payload = result.get("combinations")
        chunk_payload = normalise_chunk_payload(result.get("chunks"))
        if isinstance(combinations_payload, Sequence):
            combo_list = [
                dict(combo) if isinstance(combo, Mapping) else combo
                for combo in combinations_payload
            ]
        else:
            combo_list = []
        if not combo_list and chunk_payload:
            chunk_combos = extract_chunk_combinations(chunk_payload)
            if chunk_combos:
                combo_list = chunk_combos
        candidate_uris = _collect_candidate_combination_uris(result, metrics_map, chunk_payload)
        combination_uri = next((uri for uri in candidate_uris if uri), None)
        if not combo_list and combination_uri:
            try:
                combo_list = load_streamed_combinations(combination_uri)
            except Exception:  # pragma: no cover - defensive fallback
                combo_list = []
        top_source: Any = metrics_map.pop("top_combinations", None)
        if top_source is None:
            top_source = result.get("top_combinations")
        if top_source is None and combo_list:
            top_source = combo_list
        top_combinations = normalise_top_combinations(top_source, limit=TOP_COMBINATION_LIMIT)
        sharpe_value = metrics_map.get("sharpe_ratio")
        if sharpe_value is None:
            sharpe_value = metrics_map.get("best_sharpe")
        sharpe = _safe_float(sharpe_value)
        drawdown_value = metrics_map.get("max_drawdown")
        if drawdown_value is None:
            drawdown_value = metrics_map.get("best_max_drawdown")
        drawdown = _safe_float(drawdown_value)
        combo_count = _safe_int(metrics_map.get("combination_count"))
        if combo_count is None:
            combo_count = len(combo_list) if combo_list else _safe_int(result.get("samples"))
        tested = combo_count
        if last_progress is not None:
            tested = _safe_int(last_progress.get("index")) or tested
        summary = normalise_summary(metrics_map)
        summary["best_sharpe"] = sharpe
        summary["best_max_drawdown"] = drawdown
        summary["successful_combinations"] = combo_count
        summary["tested_combinations"] = tested
        best_score = _safe_float(metrics_map.get("best_score"))
        if best_score is not None:
            summary["best_score"] = best_score
        elif "best_score" in metrics_map:
            summary.setdefault("best_score", metrics_map["best_score"])
        if combo_count is not None:
            summary.setdefault("combination_count", combo_count)
        return summary, combo_list, combination_uri, top_combinations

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


def _safe_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _select_combination_uri(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, Sequence):
        for item in value:
            if isinstance(item, str) and item:
                return item
    return None


def _safe_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
def _collect_candidate_combination_uris(
    result: Mapping[str, Any],
    metrics: Mapping[str, Any],
    chunk_payload: Mapping[str, Any] | None,
) -> list[str | None]:
    candidates: list[str | None] = [result.get("combinations_uri"), metrics.get("combinations_uri")]
    if chunk_payload:
        staging = chunk_payload.get("staging")
        if isinstance(staging, Mapping):
            candidates.append(staging.get("combinations_uri"))
        results = chunk_payload.get("results")
        if isinstance(results, Mapping):
            for entry in results.values():
                if isinstance(entry, Mapping):
                    candidates.append(entry.get("combinations_uri"))
    return [
        _select_combination_uri(candidate)
        for candidate in candidates
        if candidate not in {None, ""}
    ]
