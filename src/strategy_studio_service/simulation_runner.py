"""MariaDB-backed runner for Strategy Studio workflow simulations."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import os
import re
import resource
import signal
import subprocess
import sys
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence
from uuid import uuid4

from src.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, ee_signal_context_from_action, estimate_ee_atr_series, evaluate_ee
from src.common.monte_carlo import MonteCarloAnalysisConfig, MonteCarloInputSet, run_monte_carlo
from src.common.node_semantics_registry import TRENDTRACKER_SIGNAL_STRATEGY_TYPES
from src.common.order_runner import ExecutionQuote, ExitExecutionIntent, build_exit_execution_plan
from src.common.runtime_baseline import build_simulation_runtime_baseline_artifact
from src.common.risk_runtime import evaluate_runtime_risk_rule, order_quantity
from src.common.schemas.strategy_spec import ExitEngineSpec
from src.common.strategy_semantics import (
    compute_trend_bias_series as _shared_compute_trend_bias_series,
    emit_trendtracker_state_machine_signals,
    evaluate_ae_smf_liquidity_sweep,
    evaluate_quadratic_projection_signals,
    evaluate_tension_flow_bos_signals,
    supports_ae_smf_semantics,
    supports_quadratic_projection_semantics,
    supports_tension_flow_bos_semantics,
    trend_bias_context_at as _shared_trend_bias_context_at,
)
from src.market_data.storage import DataUnavailableError, HistoricalDataProvider
from src.risk.pre_entry import evaluate_pre_entry_trend_risk
from src.sim_service.schemas import SimEstimateRequest
from src.sim_service.service import SimulationService

from .notification_channels import STUDIO_NOTIFICATIONS_REDIS_CHANNEL
from .monte_carlo_repository import StudioMonteCarloRepository
from .monte_carlo_schemas import StudioMonteCarloAnalysisCreateRequest
from .simulation_repository import StudioSimulationRepository
from .simulation_schemas import (
    StudioSimulationRecommendationPatchResponse,
    StudioSimulationReportResponse,
    StudioSimulationRunCreateRequest,
    StudioSimulationRunSummary,
)
from .schemas import StrategyStudioWorkflowDefinition
from .workflow_engine import (
    StrategyStudioWorkflowEngine,
    _adx_series,
    _atr_series,
    _hma_series,
    _rsi_series,
)

_ALL_TEMPLATE_IDS = ["deployment_readiness", "signal_diagnostics", "execution_readiness"]

_TEMPLATE_STAGES: dict[str, list[str]] = {
    "deployment_readiness": [
        "historical_data_load",
        "signal_replay",
        "risk_policy_replay",
        "exit_engine_replay",
        "order_spec_replay",
        "asset_execution_simulation",
    ],
    "signal_diagnostics": [
        "historical_data_load",
        "signal_replay",
        "signal_spacing_audit",
        "multi_timeframe_alignment",
        "parameter_sweep",
    ],
    "execution_readiness": [
        "historical_data_load",
        "signal_replay",
        "exit_engine_replay",
        "order_spec_replay",
        "asset_execution_simulation",
    ],
}

_STAGE_SCOPES: dict[str, list[str]] = {
    "historical_data_load": ["market_data"],
    "signal_replay": ["signals"],
    "signal_spacing_audit": ["signals", "runtime_spacing"],
    "multi_timeframe_alignment": ["signals", "market_regime"],
    "risk_policy_replay": ["signals", "risk"],
    "exit_engine_replay": ["signals", "exit_engine"],
    "order_spec_replay": ["signals", "orders"],
    "asset_execution_simulation": ["orders", "asset_simulation"],
    "parameter_sweep": ["signals", "parameters", "counterfactual"],
    "monte_carlo_stress": ["simulation", "monte_carlo", "stress"],
    "consolidated_report": ["simulation", "recommendations"],
}

_SIGNAL_ACTIONS = {"BUY", "SELL", "LONG", "SHORT"}
_EXPERIMENT_HEARTBEAT_SECONDS = 20.0
_ASSET_ESTIMATE_TIMEOUT_SECONDS = 10.0
_CALENDAR_DAYS_PER_YEAR = 365.25
_TRADING_DAYS_PER_YEAR = 250.0
_SIGNAL_EMBEDDED_EXIT_KEYS = frozenset(
    {
        "stopLoss",
        "stop_loss",
        "stopPrice",
        "stop_price",
        "takeProfits",
        "take_profit_targets",
        "takeProfit",
        "take_profit",
        "targetPrice",
        "target_price",
        "atrMultiple",
        "atr_multiple",
        "stopDistancePoints",
        "stop_distance_points",
        "hardStopPoints",
        "initialRiskPoints",
    }
)


def _truthy_env(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _effective_worker_coded_signal_execution_mode() -> str | None:
    mode = str(os.getenv("STRATEGY_STUDIO_CODED_SIGNAL_EXECUTION_MODE") or "").strip().lower()
    if _truthy_env(os.getenv("STUDIO_SIMULATION_WORKER_MODE")) and mode == "disabled":
        return "in_process"
    return mode or None


def _signal_timestamp_value(row: Mapping[str, Any]) -> Any:
    return row.get("barTime") or row.get("bar_time") or row.get("time") or row.get("ts") or row.get("timestamp")


def _worker_context_value(context: Mapping[str, Any], *keys: str, default: str) -> str:
    for key in keys:
        value = context.get(key)
        if value not in (None, ""):
            return str(value)
    return default


def _run_workflow_replay_in_subprocess(
    workflow_payload: Mapping[str, Any],
    request_payload: Mapping[str, Any],
    replay_payload: Mapping[str, Any],
) -> Any:
    workflow = StrategyStudioWorkflowDefinition.model_validate(workflow_payload)
    request = StudioSimulationRunCreateRequest.model_validate(request_payload)
    primary_bars = list(replay_payload.get("primaryBars") or [])
    primary_symbol = str(replay_payload.get("primarySymbol") or (request.symbols[0] if request.symbols else ""))
    primary_timeframe = str(replay_payload.get("primaryTimeframe") or request.timeframe)
    bars_by_key = {
        (str(item.get("symbol") or ""), str(item.get("timeframe") or "")): list(item.get("bars") or [])
        for item in replay_payload.get("barsByKey") or []
        if isinstance(item, Mapping)
    }
    bars_by_node = {
        str(node_id): list(bars)
        for node_id, bars in dict(replay_payload.get("barsByNode") or {}).items()
    }
    subscriptions = [
        {
            "nodeId": item.get("nodeId"),
            "symbol": str(item.get("symbol") or primary_symbol),
            "timeframe": str(item.get("timeframe") or primary_timeframe),
        }
        for item in replay_payload.get("subscriptions") or []
        if isinstance(item, Mapping)
    ]
    inputs: dict[str, Any] = {
        "bars": primary_bars,
        "bar": primary_bars[-1] if primary_bars else None,
        "symbol": primary_symbol,
        "timeframe": primary_timeframe,
        "barsBySubscription": {
            f"{symbol}|{timeframe}": bars
            for (symbol, timeframe), bars in bars_by_key.items()
        },
    }
    for node_id, bars in bars_by_node.items():
        subscription = next((item for item in subscriptions if item.get("nodeId") == node_id), None)
        inputs[node_id] = {
            "symbol": subscription.get("symbol") if subscription else primary_symbol,
            "timeframe": subscription.get("timeframe") if subscription else primary_timeframe,
            "bars": bars,
        }
    engine = StrategyStudioWorkflowEngine(
        coded_signal_execution_mode=_effective_worker_coded_signal_execution_mode()
    )
    run = asyncio.run(
        engine.run(
            workflow,
            inputs=inputs,
            variables={
                "runtimeMode": "backtest",
                "simulationReplay": True,
                "symbol": primary_symbol,
                "timeframe": primary_timeframe,
                "timezone": "America/New_York",
            },
        )
    )
    if getattr(run, "status", None) != "completed":
        raise RuntimeError(f"Workflow replay failed with status {getattr(run, 'status', None)}")
    return run.output


@dataclass(frozen=True)
class _BarSubscription:
    node_id: str | None
    symbol: str
    timeframe: str
    history_lookback: str | None = None


@dataclass
class _ReplayData:
    primary_symbol: str
    primary_timeframe: str
    primary_bars: list[dict[str, Any]]
    subscriptions: list[_BarSubscription]
    bars_by_key: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    bars_by_node: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


@dataclass
class _ExperimentResult:
    experiment_id: str
    label: str
    kind: str
    workflow: Any
    signals: list[dict[str, Any]]
    signal_metrics: dict[str, Any]
    risk_events: list[dict[str, Any]]
    risk_metrics: dict[str, Any]
    exit_events: list[dict[str, Any]]
    exit_metrics: dict[str, Any]
    order_events: list[dict[str, Any]]
    order_metrics: dict[str, Any]
    trade_events: list[dict[str, Any]]
    trade_metrics: dict[str, Any]
    warnings: list[str] = field(default_factory=list)


@dataclass
class _TradeLedgerPosition:
    symbol: str
    side: str
    quantity: float
    entry_price: float
    entry_time: str
    entry_bar_index: int
    point_value: float
    entry_order: dict[str, Any]
    ee_context: EEContext | None = None
    mfe_points: float = 0.0
    mae_points: float = 0.0
    stop_loss: float | None = None
    take_profit: float | None = None


@dataclass(frozen=True)
class _TrendBiasLookup:
    timestamps: list[datetime]
    biases: list[str | None]
    has_bars: bool


class StudioSimulationRunner:
    def __init__(
        self,
        studio_service: Any,
        repository: StudioSimulationRepository,
        *,
        asset_simulation_service: SimulationService | None = None,
        backtest_runner: Any | None = None,
        monte_carlo_repository: StudioMonteCarloRepository | None = None,
        notification_manager: Any | None = None,
        publisher: Any | None = None,
    ) -> None:
        self._studio_service = studio_service
        self._repository = repository
        self._asset_simulation_service = asset_simulation_service
        self._backtest_runner = backtest_runner
        self._monte_carlo_repository = monte_carlo_repository
        self._notification_manager = notification_manager
        self._publisher = publisher
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._worker_processes: dict[str, subprocess.Popen[Any]] = {}
        self._worker_container_names: dict[str, str] = {}
        self._worker_monitor_tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_requested: set[str] = set()
        self._conditions: dict[str, asyncio.Condition] = {}
        self._stream_versions: dict[str, int] = {}
        self._backtest_signal_target_cache: dict[tuple[str, tuple[str, ...], str, int | None, str], tuple[float, str]] = {}
        self._run_lock = asyncio.Lock()
        self._execution_mode = self._resolve_execution_mode(os.getenv("STUDIO_SIM_EXECUTION_MODE"))
        self._replay_workers = self._coerce_positive_int(os.getenv("STUDIO_SIM_REPLAY_PROCESS_WORKERS"), 1) or 1
        self._replay_executor = self._new_replay_executor()
        self._completion_callback: Callable[[str, StudioSimulationRunCreateRequest], Awaitable[None]] | None = None
        self._credit_terminal_callback: Callable[[str, StudioSimulationRunCreateRequest, str, str | None], Awaitable[None]] | None = None

    def set_completion_callback(
        self,
        callback: Callable[[str, StudioSimulationRunCreateRequest], Awaitable[None]] | None,
    ) -> None:
        self._completion_callback = callback

    def set_credit_terminal_callback(
        self,
        callback: Callable[[str, StudioSimulationRunCreateRequest, str, str | None], Awaitable[None]] | None,
    ) -> None:
        self._credit_terminal_callback = callback

    @property
    def repository(self) -> StudioSimulationRepository:
        return self._repository

    async def aclose(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        for task in list(getattr(self, "_worker_monitor_tasks", {}).values()):
            if not task.done():
                task.cancel()
        for run_id in list(self._worker_processes):
            self._terminate_worker(run_id)
        self._shutdown_replay_executor(terminate=True)

    async def list_runs(
        self,
        workflow_id: str | None = None,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> list[StudioSimulationRunSummary]:
        return await self._repository.list_runs(workflow_id=workflow_id, tenant_id=tenant_id, user_id=user_id)

    async def get_run(self, run_id: str) -> StudioSimulationRunSummary:
        run = await self._repository.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        return run

    async def create_run(self, request: StudioSimulationRunCreateRequest) -> StudioSimulationRunSummary:
        if not self._studio_service.are_user_workers_enabled():
            raise ValueError("Strategy Studio workers are disabled")
        workflow = await self._resolve_workflow_for_new_run(request)
        workflow_version = request.workflow_version
        request.workflow_snapshot = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
        template_ids = self._template_ids(request)
        request.template.template_ids = template_ids
        request.template.template_id = "all_templates" if len(template_ids) > 1 else template_ids[0]
        run_id = f"ssim_{uuid4().hex[:12]}"
        now = datetime.now(UTC)
        run = await self._repository.create_run(
            run_id=run_id,
            request=request,
            strategy_name=request.name or workflow.name,
            workflow_version=workflow_version,
            now=now,
        )
        self._condition(run_id)
        if self._execution_mode == "subprocess":
            self._tasks[run_id] = asyncio.create_task(self._spawn_run_worker_via_user_queue(run_id, request))
        else:
            self._tasks[run_id] = asyncio.create_task(self._run_via_user_worker_queue(run_id, request))
        await self._notify(run_id)
        return run

    async def _run_via_user_worker_queue(
        self,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
    ) -> None:
        user_key = self._studio_service.resolve_worker_user_key(context=request.worker_context)

        async def _run() -> None:
            await self._run(run_id)

        await self._studio_service.enqueue_user_worker_job(
            user_key=user_key,
            job_id=run_id,
            job_type="simulation_run",
            run=_run,
            context=request.worker_context,
        )

    async def _spawn_run_worker_via_user_queue(
        self,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
    ) -> None:
        user_key = self._studio_service.resolve_worker_user_key(context=request.worker_context)

        async def _run() -> None:
            try:
                self._spawn_run_worker(run_id)
                await self._wait_for_terminal_run(run_id)
            except Exception as exc:  # noqa: BLE001
                await self._repository.mark_run_failed(
                    run_id,
                    status_message="Simulation worker failed to start.",
                    error_message=str(exc),
                )
                await self._log(run_id, "error", f"Simulation worker failed to start: {exc}", {})
                await self._notify(run_id)
                await self._push_result_notification(run_id, error=str(exc))

        await self._studio_service.enqueue_user_worker_job(
            user_key=user_key,
            job_id=run_id,
            job_type="simulation_run",
            run=_run,
            context=request.worker_context,
        )

    async def _wait_for_terminal_run(self, run_id: str) -> None:
        while True:
            run = await self._repository.get_run(run_id)
            if run is None or run.status in {"completed", "failed", "cancelled"}:
                return
            await self.wait_for_update(
                run_id,
                last_version=self._stream_versions.get(run_id, 0),
                timeout=5.0,
            )

    async def recover_interrupted_runs(self) -> list[str]:
        interrupted = await self._repository.mark_interrupted_runs()
        return [f"interrupted:{interrupted}"] if interrupted else []

    async def rerun(self, run_id: str) -> StudioSimulationRunSummary:
        request = await self._repository.get_request(run_id)
        if request is None:
            raise KeyError(run_id)
        self._enable_legacy_default_monte_carlo_stress(request)
        return await self.create_run(request)

    async def rerun_with_suggested_sweep(self, run_id: str) -> StudioSimulationRunSummary:
        request = await self._repository.get_request(run_id)
        if request is None:
            raise KeyError(run_id)
        report = await self._repository.get_report(run_id)
        if report is None:
            raise ValueError("Simulation report is not ready; complete the current run before generating a suggested sweep.")
        workflow = await self._resolve_workflow_for_request(request)
        sweep_depth = await self._suggested_sweep_depth(run_id, request)
        if sweep_depth >= 2 and self._has_improving_applicable_candidate(request, workflow, report):
            raise ValueError(
                "Automatic suggested sweep limit reached: apply the verified workflow patch or adjust strategy structure instead of running another mechanical parameter sweep."
            )
        candidates = self._suggested_next_sweep_candidates(request, workflow, report=report)
        if not candidates:
            raise ValueError("No applicable suggested sweep candidates could be generated for this workflow.")
        next_request = request.model_copy(deep=True)
        self._enable_legacy_default_monte_carlo_stress(next_request)
        sweep = dict(next_request.template.parameter_sweep or {})
        sweep.update(
            {
                "enabled": True,
                "mode": "suggested_next_sweep",
                "sourceRunId": run_id,
                "selectionPolicy": self._selection_policy(request),
                "candidates": candidates,
            }
        )
        metrics = dict(report.signal_diagnostics or {}).get("metrics")
        if isinstance(metrics, Mapping) and metrics.get("targetSignalsPerDay") is not None:
            sweep["targetSignalsPerDay"] = metrics.get("targetSignalsPerDay")
        next_request.template.parameter_sweep = sweep
        self._assert_suggested_sweep_preserves_run_parameters(request, next_request)
        return await self.create_run(next_request)

    @staticmethod
    def _enable_legacy_default_monte_carlo_stress(request: StudioSimulationRunCreateRequest) -> None:
        config = getattr(getattr(request, "post_run_analyses", None), "monte_carlo_stress", None)
        if config is None or getattr(config, "enabled", True):
            return
        extra = getattr(config, "model_extra", None)
        if isinstance(extra, Mapping) and bool(extra.get("disabledByUser")):
            return
        config.enabled = True

    async def build_suggested_sweep_preview(self, run_id: str) -> dict[str, Any]:
        request = await self._repository.get_request(run_id)
        if request is None:
            raise KeyError(run_id)
        report = await self._repository.get_report(run_id)
        if report is None:
            raise ValueError("Simulation report is not ready; complete the current run before previewing a suggested sweep.")
        workflow = await self._resolve_workflow_for_request(request)
        sweep_depth = await self._suggested_sweep_depth(run_id, request)
        if sweep_depth >= 2 and self._has_improving_applicable_candidate(request, workflow, report):
            return {
                "runId": run_id,
                "workflowId": request.workflow_id,
                "workflowVersion": request.workflow_version,
                "available": False,
                "selectionPolicy": self._selection_policy(request),
                "source": "simulation_runner",
                "candidateCount": 0,
                "candidates": [],
                "reason": "automatic_sweep_limit_reached",
                "summary": (
                    "Automatic suggested sweep stops after two comparable rounds once a verified workflow patch is available. "
                    "Apply the verified candidate or adjust the strategy structure; continuing to generate larger parameter values is not a useful automated validation step."
                ),
                "templatePatch": {"parameterSweep": {"enabled": False, "mode": "suggested_next_sweep", "sourceRunId": run_id, "candidates": []}},
            }
        candidates = self._suggested_next_sweep_candidates(request, workflow, report=report)
        return {
            "runId": run_id,
            "workflowId": request.workflow_id,
            "workflowVersion": request.workflow_version,
            "available": bool(candidates),
            "selectionPolicy": self._selection_policy(request),
            "source": "simulation_runner",
            "candidateCount": len(candidates),
            "candidates": candidates,
            "templatePatch": {
                "parameterSweep": {
                    "enabled": True,
                    "mode": "suggested_next_sweep",
                    "sourceRunId": run_id,
                    "selectionPolicy": self._selection_policy(request),
                    "candidates": candidates,
                },
            },
        }

    async def _suggested_sweep_depth(self, run_id: str, request: StudioSimulationRunCreateRequest) -> int:
        depth = 0
        current_request = request
        seen = {run_id}
        while True:
            sweep = current_request.template.parameter_sweep if isinstance(current_request.template.parameter_sweep, Mapping) else {}
            source_run_id = str(sweep.get("sourceRunId") or "").strip()
            mode = str(sweep.get("mode") or "").strip()
            if mode != "suggested_next_sweep" or not source_run_id or source_run_id in seen:
                return depth
            depth += 1
            seen.add(source_run_id)
            parent_request = await self._repository.get_request(source_run_id)
            if parent_request is None:
                return depth
            current_request = parent_request

    async def cancel_run(self, run_id: str) -> StudioSimulationRunSummary:
        run = await self.get_run(run_id)
        self._cancel_requested.add(run_id)
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            self._restart_replay_executor()
        monitor_task = getattr(self, "_worker_monitor_tasks", {}).pop(run_id, None)
        if monitor_task is not None and not monitor_task.done():
            monitor_task.cancel()
        self._terminate_worker(run_id)
        if run.status not in {"completed", "failed", "cancelled"}:
            run = await self._repository.update_run(
                run_id,
                status="cancelled",
                progress=1.0,
                status_message="Simulation cancelled.",
                finished_at=datetime.now(UTC),
            )
            await self._log(run_id, "info", "Simulation cancelled", {})
            await self._notify(run_id)
        return run

    async def delete_run(self, run_id: str) -> bool:
        return bool(await self.delete_runs([run_id]))

    async def delete_runs(
        self,
        run_ids: list[str],
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> list[str]:
        normalized = [run_id for run_id in dict.fromkeys(str(item).strip() for item in run_ids if str(item).strip())]
        if tenant_id or user_id:
            allowed: list[str] = []
            for run_id in normalized:
                request = await self._repository.get_request(run_id)
                if request is None:
                    continue
                context = request.worker_context or {}
                if tenant_id and _worker_context_value(context, "__cloudTenantId__", "cloudTenantId", default="") != tenant_id:
                    continue
                if user_id and _worker_context_value(context, "__cloudUserId__", "cloudUserId", default="") != user_id:
                    continue
                allowed.append(run_id)
            normalized = allowed
        for run_id in normalized:
            task = self._tasks.pop(run_id, None)
            if task is not None and not task.done():
                task.cancel()
            monitor_task = getattr(self, "_worker_monitor_tasks", {}).pop(run_id, None)
            if monitor_task is not None and not monitor_task.done():
                monitor_task.cancel()
            self._terminate_worker(run_id)
            self._cancel_requested.discard(run_id)
            self._conditions.pop(run_id, None)
            self._stream_versions.pop(run_id, None)
        return await self._repository.delete_runs(normalized, tenant_id=tenant_id, user_id=user_id)

    async def get_logs(self, run_id: str):
        await self.get_run(run_id)
        return await self._repository.get_logs(run_id)

    async def get_stages(self, run_id: str):
        await self.get_run(run_id)
        return await self._repository.get_stages(run_id)

    async def get_report(self, run_id: str) -> StudioSimulationReportResponse:
        await self.get_run(run_id)
        report = await self._repository.get_report(run_id)
        if report is None:
            raise KeyError("report_not_ready")
        return report

    async def _resolve_workflow_for_request(self, request: StudioSimulationRunCreateRequest) -> Any:
        if request.workflow_snapshot is not None:
            workflow = request.workflow_snapshot
            if hasattr(workflow, "model_copy"):
                return workflow.model_copy(deep=True)
            return copy.deepcopy(workflow)
        if request.workflow_version is not None:
            get_version_detail = getattr(self._studio_service, "get_workflow_version_detail", None)
            if callable(get_version_detail):
                detail = await get_version_detail(request.workflow_id, int(request.workflow_version))
                workflow = detail.workflow
                if hasattr(workflow, "model_copy"):
                    return workflow.model_copy(deep=True)
                return copy.deepcopy(workflow)
        return self._studio_service._resolve_workflow_definition(
            workspace=None,
            workflow_id=request.workflow_id,
            inline_workflow=None,
        )

    async def _resolve_workflow_for_new_run(self, request: StudioSimulationRunCreateRequest) -> Any:
        if request.workflow_snapshot is not None:
            return await self._resolve_workflow_for_request(request)
        get_workflow_detail = getattr(self._studio_service, "get_workflow_detail", None)
        if callable(get_workflow_detail):
            with contextlib.suppress(Exception):
                detail = await get_workflow_detail(request.workflow_id)
                active_version = getattr(detail, "version_number", None)
                if request.workflow_version is None or request.workflow_version == active_version:
                    request.workflow_version = active_version
                    workflow = detail.workflow
                    if hasattr(workflow, "model_copy"):
                        return workflow.model_copy(deep=True)
                    return copy.deepcopy(workflow)
        return await self._resolve_workflow_for_request(request)

    async def build_recommendation_patch(self, run_id: str) -> StudioSimulationRecommendationPatchResponse:
        run = await self.get_run(run_id)
        report = await self.get_report(run_id)
        request = await self._repository.get_request(run_id)
        if request is None:
            raise KeyError(run_id)
        if run.status != "completed":
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason="Simulation run is not completed.",
                summary="Wait for the simulation to complete before applying recommendations.",
            )
        try:
            workflow = await self._resolve_workflow_for_request(request)
        except KeyError:
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason=(
                    f"Workflow version {run.workflow_version} used by this simulation run is no longer available."
                    if run.workflow_version is not None
                    else "Workflow used by this simulation run is no longer available."
                ),
                summary="The simulation recommendation cannot be applied to a different workflow version.",
            )
        signal_diagnostics = report.signal_diagnostics if isinstance(report.signal_diagnostics, Mapping) else {}
        metrics = signal_diagnostics.get("metrics") if isinstance(signal_diagnostics.get("metrics"), Mapping) else {}
        comparisons = signal_diagnostics.get("candidateComparisons")
        comparison_items = (
            [dict(item) for item in comparisons if isinstance(item, Mapping)]
            if isinstance(comparisons, Sequence) and not isinstance(comparisons, (str, bytes))
            else []
        )
        if not comparison_items:
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason="No verified parameter candidate comparisons are available.",
                summary="Run Phase 3 parameter sweep before applying workflow changes from simulation.",
            )
        activity_diagnostics = report.model_extra.get("activityDiagnostics") if isinstance(report.model_extra, Mapping) else None
        activity = activity_diagnostics if isinstance(activity_diagnostics, Mapping) else {}
        order_activity = activity.get("orderActivity") if isinstance(activity.get("orderActivity"), Mapping) else {}
        target = self._coerce_optional_float(order_activity.get("referenceOrdersPerDay"))
        if target is None or target <= 0:
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason="No backtest-derived order-frequency reference is available.",
                summary="Workflow draft patches are only generated after the simulation report has a valid backtest orders/day baseline.",
            )
        baseline_avg = self._coerce_float(order_activity.get("avgOrdersPerDay"), 0.0)
        baseline_gap = abs(baseline_avg - target)
        objective = self._optimization_objective(request)
        best_comparison = self._select_best_comparison_for_objective(
            comparison_items,
            baseline_avg=baseline_avg,
            target=target,
            objective=objective,
        )
        if best_comparison is None:
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason=f"No verified candidate matched optimization objective '{objective}'.",
                summary="Run a targeted parameter sweep for the selected simulation objective before applying workflow changes.",
            )
        best_avg = self._coerce_float(best_comparison.get("avgOrdersPerDay"), 0.0)
        best_gap = abs(best_avg - target)
        improved = (
            best_avg > baseline_avg
            if objective == "increase_trade_count"
            else best_avg < baseline_avg
            if objective == "decrease_trade_count"
            else best_gap < baseline_gap
        )
        if not improved:
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason=f"No verified candidate improved optimization objective '{objective}' versus baseline.",
                summary=(
                    f"Baseline averaged {round(baseline_avg, 4)} simulated orders/day against backtest reference {round(target, 4)}. "
                    f"Best candidate averaged {round(best_avg, 4)} simulated orders/day."
                ),
                candidate=best_comparison,
            )
        candidate_id = str(best_comparison.get("experimentId") or "").strip()
        candidates = [dict(item) for item in self._parameter_candidates(request, workflow) if isinstance(item, Mapping)]
        candidate_config = next((item for item in candidates if str(item.get("id") or "").strip() == candidate_id), None)
        if candidate_config is None:
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason=f"Verified candidate '{candidate_id}' no longer has an available nodeOverrides patch.",
                summary="The simulation result cannot be safely applied because the candidate definition is unavailable.",
                candidate=best_comparison,
            )
        node_overrides = candidate_config.get("nodeOverrides")
        runtime_spec_overrides = candidate_config.get("runtimeSpecOverrides")
        has_node_overrides = isinstance(node_overrides, Mapping) and bool(node_overrides)
        has_runtime_spec_overrides = isinstance(runtime_spec_overrides, Mapping) and bool(runtime_spec_overrides)
        if not has_node_overrides and not has_runtime_spec_overrides:
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason=f"Verified candidate '{candidate_id}' does not contain nodeOverrides or runtimeSpecOverrides.",
                summary="The simulation result has no workflow config patch to apply.",
                candidate=best_comparison,
            )
        workflow_node_ids = {
            str(getattr(node, "node_id", "") or getattr(node, "nodeId", "") or "")
            for node in getattr(workflow, "nodes", []) or []
        }
        operations: list[dict[str, Any]] = []
        valid_overrides: dict[str, dict[str, Any]] = {}
        if isinstance(node_overrides, Mapping):
            for node_id, config_patch in node_overrides.items():
                normalized_node_id = str(node_id).strip()
                if not normalized_node_id or normalized_node_id not in workflow_node_ids or not isinstance(config_patch, Mapping):
                    continue
                valid_overrides[normalized_node_id] = dict(config_patch)
                operations.append(
                    {
                        "type": "merge_node_config",
                        "nodeId": normalized_node_id,
                        "configPatch": dict(config_patch),
                        "source": "simulation_parameter_candidate",
                        "candidateId": candidate_id,
                    }
                )
        valid_runtime_spec_overrides: dict[str, dict[str, Any]] = {}
        if isinstance(runtime_spec_overrides, Mapping):
            for spec_key, config_patch in runtime_spec_overrides.items():
                normalized_key = str(spec_key).strip()
                if normalized_key not in {"riskSpec", "eeSpec", "orderSpec"} or not isinstance(config_patch, Mapping):
                    continue
                valid_runtime_spec_overrides[normalized_key] = dict(config_patch)
                operations.append(
                    {
                        "type": "merge_runtime_spec",
                        "specKey": normalized_key,
                        "configPatch": dict(config_patch),
                        "source": "simulation_parameter_candidate",
                        "candidateId": candidate_id,
                    }
                )
        if not operations:
            return StudioSimulationRecommendationPatchResponse(
                runId=run_id,
                workflowId=run.workflow_id,
                workflowVersion=run.workflow_version,
                applicable=False,
                reason=f"Verified candidate '{candidate_id}' has no applicable nodeOverrides or runtimeSpecOverrides for the current workflow.",
                summary="The workflow may have changed since the simulation was run.",
                candidate=best_comparison,
            )
        summary = (
            f"Apply verified candidate {candidate_id}: baseline {round(baseline_avg, 4)} simulated orders/day, "
            f"candidate {round(best_avg, 4)} simulated orders/day, backtest reference {round(target, 4)}, "
            f"objective {objective}."
        )
        candidate_payload = dict(candidate_config)
        candidate_payload.update(best_comparison)
        return StudioSimulationRecommendationPatchResponse(
            runId=run_id,
            workflowId=run.workflow_id,
            workflowVersion=run.workflow_version,
            applicable=True,
            reason=f"Verified candidate improved optimization objective '{objective}' versus baseline.",
            summary=summary,
            candidate=candidate_payload,
            patch={"nodeOverrides": valid_overrides, "runtimeSpecOverrides": valid_runtime_spec_overrides},
            operations=operations,
        )

    def _has_improving_applicable_candidate(
        self,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
        report: StudioSimulationReportResponse,
    ) -> bool:
        signal_diagnostics = report.signal_diagnostics if isinstance(report.signal_diagnostics, Mapping) else {}
        metrics = signal_diagnostics.get("metrics") if isinstance(signal_diagnostics.get("metrics"), Mapping) else {}
        raw_comparisons = signal_diagnostics.get("candidateComparisons")
        comparisons = (
            [dict(item) for item in raw_comparisons if isinstance(item, Mapping)]
            if isinstance(raw_comparisons, Sequence) and not isinstance(raw_comparisons, (str, bytes))
            else []
        )
        if not comparisons:
            return False
        activity_diagnostics = report.model_extra.get("activityDiagnostics") if isinstance(report.model_extra, Mapping) else None
        activity = activity_diagnostics if isinstance(activity_diagnostics, Mapping) else {}
        order_activity = activity.get("orderActivity") if isinstance(activity.get("orderActivity"), Mapping) else {}
        target = self._coerce_optional_float(order_activity.get("referenceOrdersPerDay"))
        if target is None or target <= 0:
            return False
        baseline_avg = self._coerce_float(order_activity.get("avgOrdersPerDay"), 0.0)
        baseline_gap = abs(baseline_avg - target)
        candidates = [dict(item) for item in self._parameter_candidates(request, workflow) if isinstance(item, Mapping)]
        candidates_by_id = {
            str(item.get("id") or "").strip(): item
            for item in candidates
            if str(item.get("id") or "").strip()
        }
        workflow_node_ids = {
            str(getattr(node, "node_id", "") or getattr(node, "nodeId", "") or "")
            for node in getattr(workflow, "nodes", []) or []
        }
        for comparison in comparisons:
            avg = self._coerce_float(comparison.get("avgOrdersPerDay"), 0.0)
            objective = self._optimization_objective(request)
            if objective == "increase_trade_count":
                if avg <= baseline_avg:
                    continue
            elif objective == "decrease_trade_count":
                if avg >= baseline_avg:
                    continue
            elif abs(avg - target) >= baseline_gap:
                continue
            candidate = candidates_by_id.get(str(comparison.get("experimentId") or "").strip())
            if not candidate:
                continue
            node_overrides = candidate.get("nodeOverrides")
            if isinstance(node_overrides, Mapping):
                for node_id, config_patch in node_overrides.items():
                    if str(node_id).strip() in workflow_node_ids and isinstance(config_patch, Mapping) and bool(config_patch):
                        return True
            runtime_spec_overrides = candidate.get("runtimeSpecOverrides")
            if isinstance(runtime_spec_overrides, Mapping):
                for spec_key, config_patch in runtime_spec_overrides.items():
                    if str(spec_key).strip() in {"riskSpec", "eeSpec", "orderSpec"} and isinstance(config_patch, Mapping) and bool(config_patch):
                        return True
        return False

    async def progress_payload(self, run_id: str) -> dict[str, Any]:
        run = await self.get_run(run_id)
        logs = await self._repository.get_logs(run_id)
        stages = await self._repository.get_stages(run_id)
        stream_version = max(
            self._stream_versions.get(run_id, 0),
            self._version_from_timestamp(run.updated_at),
            max((self._version_from_timestamp(item.updated_at) for item in stages), default=0),
        )
        self._stream_versions[run_id] = stream_version
        return {
            "streamVersion": stream_version,
            "run": run.model_dump(mode="json", by_alias=True),
            "recentLogs": [item.model_dump(mode="json", by_alias=True) for item in logs[-20:]],
            "stages": [item.model_dump(mode="json", by_alias=True) for item in stages],
        }

    async def wait_for_update(self, run_id: str, *, last_version: int, timeout: float = 30.0) -> dict[str, Any] | None:
        payload = await self.progress_payload(run_id)
        if int(payload.get("streamVersion") or 0) > last_version:
            return payload
        condition = self._condition(run_id)
        async with condition:
            if self._stream_versions.get(run_id, 0) <= last_version:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(condition.wait(), timeout=timeout)
        payload = await self.progress_payload(run_id)
        if int(payload.get("streamVersion") or 0) > last_version:
            return payload
        return None

    async def notify_run_updated(self, run_id: str) -> None:
        await self._notify(run_id)

    async def _run(self, run_id: str) -> None:
        async with self._run_lock:
            await self._run_locked(run_id)

    async def _run_locked(self, run_id: str) -> None:
        try:
            request = await self._repository.get_request(run_id)
            if request is None:
                raise KeyError(run_id)
            workflow = await self._resolve_workflow_for_request(request)
            await self._prime_backtest_signal_target(request, workflow)
            template_ids = self._template_ids(request)
            await self._repository.update_run(
                run_id,
                status="running",
                progress=0.03,
                status_message="Simulation started.",
                started_at=datetime.now(UTC),
            )
            await self._log(run_id, "info", "Simulation started", {"templateIds": template_ids})
            await self._notify(run_id)

            replay_data = await self._stage_load_market_data(run_id, request, workflow, template_ids)
            baseline = await self._run_experiment(
                run_id=run_id,
                request=request,
                workflow=workflow,
                replay_data=replay_data,
                experiment_id="baseline",
                label="Current configuration baseline",
                kind="baseline",
                experiment_index=1,
                experiment_total=1,
                progress_start=0.18,
                progress_end=0.62,
            )
            candidates = self._parameter_candidates(request, workflow, baseline=baseline)
            experiment_total = 1 + len(candidates)
            candidate_results: list[_ExperimentResult] = []
            if candidates:
                for index, candidate in enumerate(candidates):
                    candidate_workflow = self._apply_candidate_patch(workflow, candidate)
                    candidate_results.append(
                        await self._run_experiment(
                            run_id=run_id,
                            request=request,
                            workflow=candidate_workflow,
                            replay_data=replay_data,
                            experiment_id=str(candidate.get("id") or f"candidate_{index + 1}"),
                            label=str(candidate.get("description") or candidate.get("id") or f"Candidate {index + 1}"),
                            kind="candidate",
                            experiment_index=index + 2,
                            experiment_total=experiment_total,
                            progress_start=0.62 + (0.24 * index / max(len(candidates), 1)),
                            progress_end=0.62 + (0.24 * (index + 1) / max(len(candidates), 1)),
                        )
                    )
            await self._save_parameter_stage(run_id, request, template_ids, baseline, candidate_results, candidates)
            await self._save_template_stages(run_id, request, template_ids, baseline, candidate_results)
            await self._persist_baseline_events(run_id, baseline)

            report = self._build_report(run_id, request, workflow, template_ids, replay_data, baseline, candidate_results)
            await self._repository.save_report(report)
            baseline_artifact = build_simulation_runtime_baseline_artifact(report, run_id=run_id)
            await self._studio_service.update_workflow_runtime_baseline(
                request.workflow_id,
                baseline_artifact,
            )
            await self._repository.save_stage(
                run_id=run_id,
                stage_id="consolidated_report",
                status="completed",
                progress=1.0,
                summary={
                    "stageId": "consolidated_report",
                    "templateIds": template_ids,
                    "experimentId": "consolidated",
                    "scope": _STAGE_SCOPES["consolidated_report"],
                },
                diagnostics={
                    "verdict": report.verdict,
                    "confidenceScore": report.confidence_score,
                    "recommendations": len(report.recommendations),
                    "note": "Built one consolidated report from baseline replay, template coverage, and configured parameter candidates.",
                },
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
            )
            await self._run_inline_monte_carlo_stress(run_id, request, report, baseline)
            run = await self._repository.update_run(
                run_id,
                status="completed",
                progress=1.0,
                status_message="Simulation completed.",
                verdict=report.verdict,
                confidence_score=report.confidence_score,
                finished_at=datetime.now(UTC),
            )
            await self._log(
                run_id,
                "info",
                "Simulation completed",
                {"verdict": run.verdict, "confidenceScore": run.confidence_score},
            )
            await self._run_completion_callback(run_id, request)
            await self._notify(run_id)
            await self._push_result_notification(run_id)
        except asyncio.CancelledError:
            await self._repository.update_run(
                run_id,
                status="cancelled",
                progress=1.0,
                status_message="Simulation cancelled.",
                finished_at=datetime.now(UTC),
            )
            await self._notify(run_id)
            await self._credit_terminal_report(run_id, request, "cancelled", None)
            await self._push_result_notification(run_id)
        except Exception as exc:
            await self._repository.update_run(
                run_id,
                status="failed",
                progress=1.0,
                status_message="Simulation failed.",
                error=str(exc),
                finished_at=datetime.now(UTC),
            )
            await self._log(run_id, "error", str(exc), {})
            await self._notify(run_id)
            await self._credit_terminal_report(run_id, request, "failed", str(exc))
            await self._push_result_notification(run_id, error=str(exc))

    async def _run_completion_callback(self, run_id: str, request: StudioSimulationRunCreateRequest) -> None:
        if self._completion_callback is None:
            return
        try:
            await self._completion_callback(run_id, request)
        except Exception as exc:  # noqa: BLE001
            await self._log(
                run_id,
                "warning",
                "Post-run analysis scheduling failed",
                {"error": str(exc), "analysis": "monte_carlo_stress"},
            )

    async def _credit_terminal_report(
        self,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        status: str,
        error: str | None,
    ) -> None:
        if self._credit_terminal_callback is None:
            return
        try:
            await self._credit_terminal_callback(run_id, request, status, error)
        except Exception as exc:  # noqa: BLE001
            await self._log(
                run_id,
                "warning",
                "Cloud credit terminal refund report failed",
                {"error": str(exc)},
            )

    async def _persist_baseline_events(self, run_id: str, baseline: _ExperimentResult) -> None:
        order_count = max(len(baseline.order_events), 1)
        commission_per_order = self._coerce_float(baseline.trade_metrics.get("commission"), 0.0) / order_count

        def rows_for(
            items: Sequence[Mapping[str, Any]],
            *,
            prefix: str,
            event_key: str,
            stage_id: str,
            extra_payload: Mapping[str, Any] | None = None,
        ) -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            for index, item in enumerate(items[:5000], start=1):
                event = self._mc_event_row(item, prefix=prefix, index=index, extra_payload=extra_payload)
                event_time = self._parse_dt(event.get("eventTime"))
                rows.append(
                    {
                        event_key: f"{run_id}_{event['id']}",
                        "run_id": run_id,
                        "stage_id": stage_id,
                        "event_time": event_time,
                        "symbol": event.get("symbol"),
                        "side": event.get("side"),
                        "payload": event.get("payload") if isinstance(event.get("payload"), Mapping) else {},
                    }
                )
            return rows

        await self._repository.append_signal_events(
            rows_for(baseline.signals, prefix="signal", event_key="signal_id", stage_id="signal_replay")
        )
        await self._repository.append_risk_events(
            rows_for(baseline.risk_events, prefix="risk", event_key="event_id", stage_id="risk_policy_replay")
        )
        await self._repository.append_exit_events(
            rows_for(baseline.exit_events, prefix="exit", event_key="event_id", stage_id="exit_engine_replay")
        )
        await self._repository.append_order_events(
            rows_for(
                baseline.order_events,
                prefix="order",
                event_key="event_id",
                stage_id="order_spec_replay",
                extra_payload={"commission": commission_per_order},
            )
        )

    async def _run_inline_monte_carlo_stress(
        self,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        report: StudioSimulationReportResponse,
        baseline: _ExperimentResult,
    ) -> None:
        config = getattr(getattr(request, "post_run_analyses", None), "monte_carlo_stress", None)
        if config is None or not getattr(config, "enabled", False):
            return
        stage_started_at = datetime.now(UTC)
        await self._repository.update_run(
            run_id,
            progress=0.94,
            status_message="Running inline Monte Carlo stress analysis.",
        )
        await self._repository.save_stage(
            run_id=run_id,
            stage_id="monte_carlo_stress",
            status="running",
            progress=0.05,
            summary={
                "stageId": "monte_carlo_stress",
                "phaseLabel": "Analysis",
                "experimentId": "baseline",
                "scope": _STAGE_SCOPES["monte_carlo_stress"],
            },
            diagnostics={
                "source": "simulation_runtime_details",
                "methods": list(getattr(config, "methods", []) or []),
                "iterationCount": getattr(config, "iteration_count", 1000),
                "note": "Running Monte Carlo stress while simulation runtime details remain in memory.",
            },
            started_at=stage_started_at,
            finished_at=None,
        )
        await self._notify(run_id)
        if self._monte_carlo_repository is None:
            await self._repository.save_stage(
                run_id=run_id,
                stage_id="monte_carlo_stress",
                status="failed",
                progress=1.0,
                summary={
                    "stageId": "monte_carlo_stress",
                    "phaseLabel": "Analysis",
                    "experimentId": "baseline",
                    "scope": _STAGE_SCOPES["monte_carlo_stress"],
                },
                diagnostics={
                    "source": "simulation_runtime_details",
                    "reason": "monte_carlo_repository_unavailable",
                    "note": "Inline Monte Carlo stress could not start because the repository is unavailable.",
                },
                started_at=stage_started_at,
                finished_at=datetime.now(UTC),
            )
            await self._log(
                run_id,
                "warning",
                "Inline Monte Carlo stress skipped: repository unavailable",
                {"analysis": "monte_carlo_stress"},
            )
            await self._notify(run_id)
            return
        analysis_id = f"mc_{uuid4().hex[:12]}"
        stress = dict(getattr(config, "stress", {}) or {})
        if not stress:
            stress = {
                "slippageTicks": [0, 1, 2, 4],
                "fillFailureRates": [0, 0.02, 0.05],
                "latencySeconds": [0, 5, 30],
                "commissionMultipliers": [1, 1.5, 2],
            }
        self._augment_order_runner_stress(stress, baseline.order_events)
        request_payload = StudioMonteCarloAnalysisCreateRequest(
            sourceType="studio_simulation",
            sourceRunId=run_id,
            profile=getattr(config, "profile", "execution_readiness"),
            seed=getattr(config, "seed", 20260613),
            iterationCount=getattr(config, "iteration_count", 1000),
            methods=list(getattr(config, "methods", []) or []),
            constraints=dict(getattr(config, "constraints", {}) or {}),
            stress=stress,
        )
        now = datetime.now(UTC)
        await self._monte_carlo_repository.create_analysis(
            analysis_id=analysis_id,
            request_payload=request_payload.model_dump(mode="json", by_alias=True),
            source_type=request_payload.source_type,
            source_run_id=run_id,
            seed=request_payload.seed,
            iteration_count=request_payload.iteration_count,
            now=now,
        )
        try:
            await self._monte_carlo_repository.mark_running(analysis_id, now=datetime.now(UTC))
            await self._repository.update_run(
                run_id,
                progress=0.96,
                status_message="Monte Carlo stress is using in-memory simulation details.",
            )
            await self._repository.save_stage(
                run_id=run_id,
                stage_id="monte_carlo_stress",
                status="running",
                progress=0.35,
                summary={
                    "stageId": "monte_carlo_stress",
                    "phaseLabel": "Analysis",
                    "experimentId": "baseline",
                    "scope": _STAGE_SCOPES["monte_carlo_stress"],
                },
                diagnostics={
                    "analysisId": analysis_id,
                    "source": "simulation_runtime_details",
                    "signalEvents": len(baseline.signals),
                    "riskEvents": len(baseline.risk_events),
                    "orderEvents": len(baseline.order_events),
                    "note": "Built Monte Carlo input from in-memory baseline runtime details.",
                },
                started_at=stage_started_at,
                finished_at=None,
            )
            await self._notify(run_id)
            input_set = self._monte_carlo_input_from_runtime_details(
                run_id=run_id,
                request=request,
                report=report,
                baseline=baseline,
            )
            mc_report = run_monte_carlo(
                analysis_id=analysis_id,
                input_set=input_set,
                config=MonteCarloAnalysisConfig(
                    seed=request_payload.seed,
                    iterationCount=request_payload.iteration_count,
                    methods=request_payload.methods,
                    constraints=request_payload.constraints,
                    stress=request_payload.stress,
                    positionSizing=request_payload.position_sizing,
                ),
            )
            await self._monte_carlo_repository.save_report(
                analysis_id,
                mc_report.model_dump(mode="json", by_alias=True),
                now=datetime.now(UTC),
            )
            await self._repository.save_stage(
                run_id=run_id,
                stage_id="monte_carlo_stress",
                status="completed",
                progress=1.0,
                summary={
                    "stageId": "monte_carlo_stress",
                    "phaseLabel": "Analysis",
                    "experimentId": "baseline",
                    "scope": _STAGE_SCOPES["monte_carlo_stress"],
                },
                diagnostics={
                    "analysisId": analysis_id,
                    "source": "simulation_runtime_details",
                    "verdict": mc_report.verdict,
                    "reliabilityScore": mc_report.reliability_score,
                    "sampleQuality": mc_report.sample_quality,
                    "note": "Monte Carlo stress completed from in-memory simulation runtime details.",
                },
                started_at=stage_started_at,
                finished_at=datetime.now(UTC),
            )
            await self._repository.update_run(
                run_id,
                progress=0.99,
                status_message="Inline Monte Carlo stress completed.",
            )
            await self._log(
                run_id,
                "info",
                "Inline Monte Carlo stress completed",
                {
                    "analysisId": analysis_id,
                    "verdict": mc_report.verdict,
                    "reliabilityScore": mc_report.reliability_score,
                    "source": "simulation_runtime_details",
                },
            )
        except Exception as exc:  # noqa: BLE001
            await self._monte_carlo_repository.mark_failed(analysis_id, str(exc), now=datetime.now(UTC))
            await self._repository.save_stage(
                run_id=run_id,
                stage_id="monte_carlo_stress",
                status="failed",
                progress=1.0,
                summary={
                    "stageId": "monte_carlo_stress",
                    "phaseLabel": "Analysis",
                    "experimentId": "baseline",
                    "scope": _STAGE_SCOPES["monte_carlo_stress"],
                },
                diagnostics={
                    "analysisId": analysis_id,
                    "source": "simulation_runtime_details",
                    "error": str(exc),
                    "note": "Inline Monte Carlo stress failed.",
                },
                started_at=stage_started_at,
                finished_at=datetime.now(UTC),
            )
            await self._log(
                run_id,
                "warning",
                "Inline Monte Carlo stress failed",
                {"analysisId": analysis_id, "error": str(exc)},
            )
        finally:
            await self._notify(run_id)

    def _monte_carlo_input_from_runtime_details(
        self,
        *,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        report: StudioSimulationReportResponse,
        baseline: _ExperimentResult,
    ) -> MonteCarloInputSet:
        order_count = max(len(baseline.order_events), 1)
        commission_per_order = self._coerce_float(baseline.trade_metrics.get("commission"), 0.0) / order_count
        return MonteCarloInputSet(
            sourceType="studio_simulation",
            sourceRunId=run_id,
            workflowId=request.workflow_id,
            workflowVersion=request.workflow_version,
            initialCash=float(request.execution.initial_cash or 100000.0),
            currentQuantity=float(request.execution.default_quantity or 1.0),
            commission=0.0,
            signalEvents=[self._mc_event_row(item, prefix="signal", index=index) for index, item in enumerate(baseline.signals[:5000], start=1)],
            riskEvents=[self._mc_event_row(item, prefix="risk", index=index) for index, item in enumerate(baseline.risk_events[:5000], start=1)],
            exitEvents=[self._mc_event_row(item, prefix="exit", index=index) for index, item in enumerate(baseline.exit_events[:5000], start=1)],
            orderEvents=[
                self._mc_event_row(item, prefix="order", index=index, extra_payload={"commission": commission_per_order})
                for index, item in enumerate(baseline.order_events[:5000], start=1)
            ],
            simulationReport=report.model_dump(mode="json", by_alias=True),
            metadata={
                "strategyName": getattr(report, "workflow", {}).get("name") if isinstance(getattr(report, "workflow", {}), Mapping) else None,
                "symbols": request.symbols,
                "timeframe": request.timeframe,
                "timeframes": request.timeframes,
                "startTime": request.start_time,
                "endTime": request.end_time,
                "templateId": request.template.template_id,
                "commissionModel": request.execution.commission_model,
                "fillModel": request.execution.fill_model,
                "slippageTicks": request.execution.slippage_ticks,
                "source": "simulation_runtime_details",
                "orderRunnerExitProtection": self._order_runner_event_summary(baseline.order_events),
            },
        )

    def _augment_order_runner_stress(self, stress: dict[str, Any], order_events: list[Mapping[str, Any]]) -> None:
        configs = [self._order_runner_config_from_event(item) for item in order_events]
        configs = [item for item in configs if item]
        if not configs:
            return
        max_initial = [self._coerce_float(item.get("maxInitialSlippageTicks"), 0.0) for item in configs]
        retry_attempts = [int(self._coerce_float(item.get("retryMaxAttempts"), 1.0)) for item in configs]
        widen_ticks = [self._coerce_float(item.get("widenTicksPerAttempt"), 0.0) for item in configs]
        fallback_enabled = [bool(item.get("marketFallbackEnabled")) for item in configs]
        if "maxInitialSlippageTicks" not in stress:
            base = max(max_initial, default=0.0)
            stress["maxInitialSlippageTicks"] = sorted({max(base - 2.0, 0.0), base, base + 2.0})
        if "retryMaxAttempts" not in stress:
            base_attempts = max(retry_attempts, default=1)
            stress["retryMaxAttempts"] = sorted({max(base_attempts - 1, 1), base_attempts, base_attempts + 1})
        if "widenTicksPerAttempt" not in stress:
            base_widen = max(widen_ticks, default=0.0)
            stress["widenTicksPerAttempt"] = sorted({max(base_widen - 1.0, 0.0), base_widen, base_widen + 1.0})
        if "marketFallbackEnabled" not in stress:
            stress["marketFallbackEnabled"] = sorted({False, *fallback_enabled})

    def _order_runner_event_summary(self, order_events: list[Mapping[str, Any]]) -> dict[str, Any]:
        plans = [item.get("orderRunnerPlan") for item in order_events if isinstance(item.get("orderRunnerPlan"), Mapping)]
        if not plans:
            return {"planned": 0, "filled": 0, "fallbackUsed": 0, "avgAttempts": 0.0, "avgRealizedSlippageTicks": 0.0}
        filled = [item for item in plans if bool(item.get("filled", True))]
        attempts = [self._coerce_float(item.get("attempts") or item.get("attempt"), 0.0) for item in plans]
        slippage = [self._coerce_float(item.get("realizedSlippageTicks"), 0.0) for item in filled if item.get("realizedSlippageTicks") is not None]
        return {
            "planned": len(plans),
            "filled": len(filled),
            "fallbackUsed": sum(1 for item in plans if bool(item.get("fallbackUsed"))),
            "avgAttempts": sum(attempts) / len(attempts) if attempts else 0.0,
            "avgRealizedSlippageTicks": sum(slippage) / len(slippage) if slippage else 0.0,
        }

    @staticmethod
    def _order_runner_config_from_event(order_event: Mapping[str, Any]) -> dict[str, Any]:
        order_spec = order_event.get("orderSpec")
        if not isinstance(order_spec, Mapping):
            return {}
        exit_protection = order_spec.get("exitProtection")
        execution = exit_protection.get("execution") if isinstance(exit_protection, Mapping) else None
        if not isinstance(execution, Mapping):
            return {}
        retry = execution.get("retry") if isinstance(execution.get("retry"), Mapping) else {}
        fallback = execution.get("marketFallback") if isinstance(execution.get("marketFallback"), Mapping) else {}
        return {
            "maxInitialSlippageTicks": execution.get("maxInitialSlippageTicks"),
            "retryMaxAttempts": retry.get("maxAttempts"),
            "widenTicksPerAttempt": retry.get("widenTicksPerAttempt"),
            "marketFallbackEnabled": fallback.get("enabled"),
        }

    @staticmethod
    def _mc_event_row(
        item: Mapping[str, Any],
        *,
        prefix: str,
        index: int,
        extra_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        timestamp = item.get("timestamp") or item.get("eventTime") or item.get("time")
        payload = dict(item)
        if extra_payload:
            payload.update(dict(extra_payload))
        return {
            "id": f"runtime_{prefix}_{index}",
            "eventTime": timestamp,
            "symbol": item.get("symbol"),
            "side": item.get("side") or item.get("action"),
            "payload": payload,
        }

    async def _stage_load_market_data(
        self,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
        template_ids: list[str],
    ) -> _ReplayData:
        started_at = datetime.now(UTC)
        subscriptions = self._derive_bar_subscriptions(workflow, request)
        inferred_timeframes = [item.timeframe for item in subscriptions]
        request.timeframes = list(dict.fromkeys([request.timeframe, *request.timeframes, *inferred_timeframes]))
        await self._repository.update_run(run_id, progress=0.08, status_message="Loading historical market data.")
        await self._log(run_id, "info", "Loading historical market data", {"symbols": request.symbols, "timeframes": request.timeframes})
        await self._notify(run_id)
        bars_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        bars_by_node: dict[str, list[dict[str, Any]]] = {}
        load_start_by_key: dict[tuple[str, str], datetime] = {}
        for subscription in subscriptions:
            key = (subscription.symbol, subscription.timeframe)
            load_start = self._subscription_history_start(subscription, request, workflow)
            current = load_start_by_key.get(key)
            load_start_by_key[key] = load_start if current is None else min(current, load_start)
        for subscription in subscriptions:
            key = (subscription.symbol, subscription.timeframe)
            if key not in bars_by_key:
                bars = await asyncio.to_thread(self._load_cached_bars, subscription.symbol, subscription.timeframe, load_start_by_key[key], request.end_time)
                if not bars:
                    raise ValueError(f"No historical bars available for {subscription.symbol} {subscription.timeframe}.")
                bars_by_key[key] = bars
            bars = bars_by_key[key]
            if not bars:
                raise ValueError(f"No historical bars available for {subscription.symbol} {subscription.timeframe}.")
            if subscription.node_id:
                bars_by_node[subscription.node_id] = bars
        primary_symbol = request.symbols[0]
        primary_timeframe = request.timeframe
        primary_bars = [
            bar
            for bar in bars_by_key.get((primary_symbol, primary_timeframe), [])
            if (self._parse_dt(bar.get("timestamp") or bar.get("time")) or request.start_time) >= request.start_time
        ]
        if not primary_bars:
            raise ValueError(f"No primary historical bars available for {primary_symbol} {primary_timeframe}.")
        coverage_warnings = self._validate_market_data_coverage(
            primary_symbol=primary_symbol,
            primary_timeframe=primary_timeframe,
            bars_by_key=bars_by_key,
        )
        replay_data = _ReplayData(
            primary_symbol=primary_symbol,
            primary_timeframe=primary_timeframe,
            primary_bars=primary_bars,
            subscriptions=subscriptions,
            bars_by_key=bars_by_key,
            bars_by_node=bars_by_node,
        )
        coverage = {
            f"{symbol}|{timeframe}": {
                "bars": len(bars),
                "start": self._timestamp_iso(bars[0].get("timestamp")) if bars else None,
                "end": self._timestamp_iso(bars[-1].get("timestamp")) if bars else None,
            }
            for (symbol, timeframe), bars in bars_by_key.items()
        }
        await self._repository.save_stage(
            run_id=run_id,
            stage_id="historical_data_load",
            status="completed",
            progress=1.0,
            summary={
                "stageId": "historical_data_load",
                "templateIds": template_ids,
                "experimentId": "baseline",
                "scope": _STAGE_SCOPES["historical_data_load"],
            },
            diagnostics={
                "source": "HistoricalDataProvider",
                "coverage": coverage,
                "coverageWarnings": coverage_warnings,
                "primaryBars": len(primary_bars),
                "note": f"Loaded {len(primary_bars)} primary bars for {primary_symbol} {primary_timeframe}.",
            },
            started_at=started_at,
            finished_at=datetime.now(UTC),
        )
        await self._notify(run_id)
        return replay_data

    async def _run_experiment(
        self,
        *,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
        replay_data: _ReplayData,
        experiment_id: str,
        label: str,
        kind: str,
        experiment_index: int,
        experiment_total: int,
        progress_start: float,
        progress_end: float,
    ) -> _ExperimentResult:
        started_at = datetime.now(UTC)
        stage_id = f"experiment_{self._stable_identifier(experiment_id)}"
        bar_count = len(replay_data.primary_bars)
        progress_window = {
            "start": progress_start,
            "end": progress_end,
        }
        await self._repository.update_run(
            run_id,
            progress=progress_start,
            status_message=f"Experiment {experiment_index}/{experiment_total}: running {experiment_id}.",
        )
        await self._repository.save_stage(
            run_id=run_id,
            stage_id=stage_id,
            status="running",
            progress=0.0,
            summary={
                "stageId": stage_id,
                "phaseLabel": "Experiment",
                "experimentId": experiment_id,
                "experimentIndex": experiment_index,
                "experimentTotal": experiment_total,
                "kind": kind,
                "scope": ["simulation", "workflow_replay"],
            },
            diagnostics={
                "label": label,
                "primaryBars": bar_count,
                "primarySymbol": replay_data.primary_symbol,
                "primaryTimeframe": replay_data.primary_timeframe,
                "progressWindow": progress_window,
                "heartbeatAt": started_at.isoformat(),
                "elapsedSeconds": 0,
                "note": f"Experiment {experiment_index}/{experiment_total} is replaying {bar_count} {replay_data.primary_timeframe} bar(s).",
            },
            started_at=started_at,
            finished_at=None,
        )
        await self._log(
            run_id,
            "info",
            f"Experiment {experiment_index}/{experiment_total} started: {experiment_id}",
            {
                "kind": kind,
                "label": label,
                "experimentId": experiment_id,
                "experimentIndex": experiment_index,
                "experimentTotal": experiment_total,
                "primaryBars": bar_count,
                "primaryTimeframe": replay_data.primary_timeframe,
                "progressStart": progress_start,
                "progressEnd": progress_end,
            },
        )
        await self._notify(run_id)
        heartbeat_count = 0

        async def save_running_progress(
            *,
            phase: str,
            progress: float,
            note: str,
            diagnostics: Mapping[str, Any] | None = None,
        ) -> None:
            nonlocal heartbeat_count
            heartbeat_count += 1
            now = datetime.now(UTC)
            elapsed_seconds = int((now - started_at).total_seconds())
            bounded_progress = max(0.0, min(0.98, progress))
            run_progress = progress_start + ((progress_end - progress_start) * bounded_progress)
            await self._repository.update_run(
                run_id,
                progress=run_progress,
                status_message=f"Experiment {experiment_index}/{experiment_total}: {phase} for {experiment_id}.",
            )
            await self._repository.save_stage(
                run_id=run_id,
                stage_id=stage_id,
                status="running",
                progress=bounded_progress,
                summary={
                    "stageId": stage_id,
                    "phaseLabel": "Experiment",
                    "experimentId": experiment_id,
                    "experimentIndex": experiment_index,
                    "experimentTotal": experiment_total,
                    "kind": kind,
                    "scope": ["simulation", "workflow_replay"],
                },
                diagnostics={
                    "label": label,
                    "primaryBars": bar_count,
                    "primarySymbol": replay_data.primary_symbol,
                    "primaryTimeframe": replay_data.primary_timeframe,
                    "progressWindow": progress_window,
                    "memory": self._process_memory_diagnostics(),
                    "heartbeatAt": now.isoformat(),
                    "heartbeatCount": heartbeat_count,
                    "elapsedSeconds": elapsed_seconds,
                    "phase": phase,
                    "note": note,
                    **dict(diagnostics or {}),
                },
                started_at=started_at,
                finished_at=None,
            )
            await self._notify(run_id)

        signals = self._compute_strategy_replay_signals(workflow, replay_data, request, experiment_id)
        signal_source = "optimized_strategy_replay" if signals else "workflow_replay_subprocess"
        if not signals:
            replay_task = asyncio.create_task(self._run_workflow_replay(workflow, request, replay_data))
            while not replay_task.done():
                with contextlib.suppress(asyncio.TimeoutError):
                    output = await asyncio.wait_for(asyncio.shield(replay_task), timeout=_EXPERIMENT_HEARTBEAT_SECONDS)
                    break
                heartbeat_count += 1
                now = datetime.now(UTC)
                elapsed_seconds = int((now - started_at).total_seconds())
                await self._repository.update_run(
                    run_id,
                    progress=progress_start,
                    status_message=f"Experiment {experiment_index}/{experiment_total}: {experiment_id} still running ({elapsed_seconds}s elapsed).",
                )
                await self._repository.save_stage(
                    run_id=run_id,
                    stage_id=stage_id,
                    status="running",
                    progress=0.0,
                    summary={
                        "stageId": stage_id,
                        "phaseLabel": "Experiment",
                        "experimentId": experiment_id,
                        "experimentIndex": experiment_index,
                        "experimentTotal": experiment_total,
                        "kind": kind,
                        "scope": ["simulation", "workflow_replay"],
                    },
                    diagnostics={
                        "label": label,
                        "primaryBars": bar_count,
                        "primarySymbol": replay_data.primary_symbol,
                        "primaryTimeframe": replay_data.primary_timeframe,
                        "progressWindow": progress_window,
                        "memory": self._process_memory_diagnostics(),
                        "heartbeatAt": now.isoformat(),
                        "heartbeatCount": heartbeat_count,
                        "elapsedSeconds": elapsed_seconds,
                        "signalSource": signal_source,
                        "note": f"Heartbeat {heartbeat_count}: replay still running after {elapsed_seconds}s for {bar_count} {replay_data.primary_timeframe} bar(s).",
                    },
                    started_at=started_at,
                    finished_at=None,
                )
                await self._log(
                    run_id,
                    "info",
                    f"Experiment {experiment_index}/{experiment_total} heartbeat: {experiment_id}",
                    {
                        "kind": kind,
                        "label": label,
                        "experimentId": experiment_id,
                        "experimentIndex": experiment_index,
                        "experimentTotal": experiment_total,
                        "primaryBars": bar_count,
                        "primaryTimeframe": replay_data.primary_timeframe,
                        "elapsedSeconds": elapsed_seconds,
                        "heartbeatCount": heartbeat_count,
                        "progressStart": progress_start,
                        "progressEnd": progress_end,
                    },
                )
                await self._notify(run_id)
            else:
                output = await replay_task
            signals = self._normalize_signals(self._extract_replay_signal_rows(output), request, experiment_id)
            if not self._signals_align_to_replay_bars(signals, replay_data.primary_bars):
                signals = self._compute_strategy_replay_signals(workflow, replay_data, request, experiment_id)
                if signals:
                    signal_source = "optimized_strategy_replay_after_unaligned_workflow_output"
        await save_running_progress(
            phase="signal_replay",
            progress=0.18,
            note=f"Experiment {experiment_index}/{experiment_total} produced {len(signals)} signal candidate(s).",
            diagnostics={
                "signalSource": signal_source,
                **self._signal_replay_diagnostics(signals),
            },
        )
        signal_metrics = self._signal_metrics(signals, request, workflow)
        ee_spec = self._resolve_ee_spec(workflow)
        risk_events = self._build_risk_events(signals, experiment_id, workflow, request)
        allowed_signals = self._allowed_signals(signals, risk_events)
        runtime_exit_signals = self._apply_runtime_exit_priority(allowed_signals, ee_spec)
        await save_running_progress(
            phase="risk_policy_replay",
            progress=0.32,
            note=f"Risk replay allowed {len(allowed_signals)} of {len(signals)} signal candidate(s).",
            diagnostics={"signals": len(signals), "riskEvents": len(risk_events), "allowedSignals": len(allowed_signals)},
        )
        exit_events = self._build_exit_events(runtime_exit_signals, experiment_id, replay_data.primary_bars, ee_spec)
        executable_entry_signals = self._filter_flat_entry_signals(runtime_exit_signals, replay_data.primary_bars, ee_spec, request)
        await save_running_progress(
            phase="exit_engine_replay",
            progress=0.45,
            note=f"Exit Engine replay produced {len(exit_events)} exit event(s) and {len(executable_entry_signals)} executable entry candidate(s).",
            diagnostics={
                "allowedSignals": len(allowed_signals),
                "exitEvents": len(exit_events),
                "executableEntrySignals": len(executable_entry_signals),
            },
        )

        async def order_progress(processed: int, total: int) -> None:
            fraction = (processed / total) if total else 1.0
            await save_running_progress(
                phase="asset_execution_simulation",
                progress=0.48 + (0.32 * fraction),
                note=f"Asset execution simulation processed {processed}/{total} order candidate(s).",
                diagnostics={"processedOrderCandidates": processed, "totalOrderCandidates": total},
            )

        order_events = await self._build_order_events(
            run_id,
            executable_entry_signals,
            request,
            workflow,
            experiment_id,
            progress_callback=order_progress,
        )
        order_metrics = self._order_metrics(order_events, request)
        trade_events = self._build_trade_events(
            executable_entry_signals,
            order_events,
            experiment_id,
            replay_data.primary_bars,
            ee_spec,
            request,
        )
        trade_metrics = self._trade_metrics(trade_events, request)
        await save_running_progress(
            phase="trade_ledger",
            progress=0.86,
            note=f"Trade ledger produced {trade_metrics.get('closedTrades', 0)} closed trade(s).",
            diagnostics={
                "orderEvents": len(order_events),
                "closedTrades": trade_metrics.get("closedTrades", 0),
                "totalPnl": trade_metrics.get("totalPnl", 0.0),
            },
        )

        await save_running_progress(
            phase="summarizing_results",
            progress=0.98,
            note="Prepared process-event details for baseline persistence and summarized candidate experiments.",
            diagnostics={
                "processEventPersistence": "baseline_only" if kind == "baseline" else "candidate_summary_only",
                "signalRows": len(signals),
                "riskRows": len(risk_events),
                "exitRows": len(exit_events),
                "orderRows": len(order_events),
            },
        )

        warnings: list[str] = []
        if risk_events and not any(
            event.get("source") in {"workflow_pre_entry_risk", "runtime_risk_spec"}
            for event in risk_events
        ):
            warnings.append("Risk decisions were not present in workflow signal payloads or runtimeSpecs.riskSpec; risk coverage is incomplete.")
        risk_metrics = self._risk_metrics(risk_events)
        exit_metrics = {"exitEvents": len(exit_events)}
        retain_event_details = kind == "baseline"
        result = _ExperimentResult(
            experiment_id=experiment_id,
            label=label,
            kind=kind,
            workflow=workflow,
            signals=signals if retain_event_details else [],
            signal_metrics=signal_metrics,
            risk_events=risk_events if retain_event_details else [],
            risk_metrics=risk_metrics,
            exit_events=exit_events if retain_event_details else [],
            exit_metrics=exit_metrics,
            order_events=order_events if retain_event_details else [],
            order_metrics=order_metrics,
            trade_events=trade_events[:20],
            trade_metrics=trade_metrics,
            warnings=warnings,
        )
        await self._repository.update_run(run_id, progress=progress_end)
        finished_at = datetime.now(UTC)
        elapsed_seconds = int((finished_at - started_at).total_seconds())
        await self._repository.save_stage(
            run_id=run_id,
            stage_id=stage_id,
            status="completed",
            progress=1.0,
            summary={
                "stageId": stage_id,
                "phaseLabel": "Experiment",
                "experimentId": experiment_id,
                "experimentIndex": experiment_index,
                "experimentTotal": experiment_total,
                "kind": kind,
                "scope": ["simulation", "workflow_replay"],
            },
            diagnostics={
                "label": label,
                "primaryBars": bar_count,
                "primarySymbol": replay_data.primary_symbol,
                "primaryTimeframe": replay_data.primary_timeframe,
                "progressWindow": progress_window,
                "heartbeatAt": finished_at.isoformat(),
                "heartbeatCount": heartbeat_count,
                "signalSource": signal_source,
                **self._signal_replay_diagnostics(signals),
                "elapsedSeconds": elapsed_seconds,
                "riskEvents": len(risk_events),
                "orderEvents": len(order_events),
                "closedTrades": trade_metrics.get("closedTrades", 0),
                "totalPnl": trade_metrics.get("totalPnl", 0.0),
                "note": f"Experiment {experiment_index}/{experiment_total} completed in {elapsed_seconds}s with {len(signals)} signal(s), {len(order_events)} order candidate(s), and {trade_metrics.get('closedTrades', 0)} closed trade(s).",
            },
            started_at=started_at,
            finished_at=finished_at,
        )
        await self._log(
            run_id,
            "info",
            f"Experiment {experiment_index}/{experiment_total} completed: {experiment_id}",
            {
                "kind": kind,
                "label": label,
                "experimentId": experiment_id,
                "experimentIndex": experiment_index,
                "experimentTotal": experiment_total,
                "elapsedSeconds": elapsed_seconds,
                **self._signal_replay_diagnostics(signals),
                "riskEvents": len(risk_events),
                "orderEvents": len(order_events),
                "closedTrades": trade_metrics.get("closedTrades", 0),
                "totalPnl": trade_metrics.get("totalPnl", 0.0),
                "progressEnd": progress_end,
            },
        )
        await self._notify(run_id)
        return result

    @staticmethod
    def _stable_identifier(value: str) -> str:
        normalized = "".join(character if character.isalnum() else "_" for character in value.strip().lower())
        return "_".join(part for part in normalized.split("_") if part) or "unknown"

    async def _run_workflow_replay(self, workflow: Any, request: StudioSimulationRunCreateRequest, replay_data: _ReplayData) -> Any:
        loop = asyncio.get_running_loop()
        replay_payload = {
            "primarySymbol": replay_data.primary_symbol,
            "primaryTimeframe": replay_data.primary_timeframe,
            "primaryBars": replay_data.primary_bars,
            "subscriptions": [
                {
                    "nodeId": subscription.node_id,
                    "symbol": subscription.symbol,
                    "timeframe": subscription.timeframe,
                }
                for subscription in replay_data.subscriptions
            ],
            "barsByKey": [
                {"symbol": symbol, "timeframe": timeframe, "bars": bars}
                for (symbol, timeframe), bars in replay_data.bars_by_key.items()
            ],
            "barsByNode": replay_data.bars_by_node,
        }
        return await loop.run_in_executor(
            self._replay_executor,
            _run_workflow_replay_in_subprocess,
            workflow.model_dump(mode="json", by_alias=True),
            request.model_dump(mode="json", by_alias=True),
            replay_payload,
        )

    async def _save_template_stages(
        self,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        template_ids: list[str],
        baseline: _ExperimentResult,
        candidate_results: list[_ExperimentResult],
    ) -> None:
        stages = self._resolve_stages(template_ids)
        for index, stage_id in enumerate(stages):
            if stage_id in {"historical_data_load", "parameter_sweep"}:
                continue
            started_at = datetime.now(UTC)
            summary = {
                "stageId": stage_id,
                "templateIds": template_ids,
                "experimentId": "baseline",
                "candidateExperiments": [item.experiment_id for item in candidate_results],
                "scope": _STAGE_SCOPES.get(stage_id, ["simulation"]),
            }
            diagnostics = self._stage_diagnostics(stage_id, baseline, candidate_results, request)
            await self._repository.save_stage(
                run_id=run_id,
                stage_id=stage_id,
                status="completed",
                progress=1.0,
                summary=summary,
                diagnostics=diagnostics,
                started_at=started_at,
                finished_at=datetime.now(UTC),
            )

    async def _save_parameter_stage(
        self,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        template_ids: list[str],
        baseline: _ExperimentResult,
        candidate_results: list[_ExperimentResult],
        candidates: list[Mapping[str, Any]],
    ) -> None:
        if "parameter_sweep" not in self._resolve_stages(template_ids):
            return
        started_at = datetime.now(UTC)
        comparisons = [self._compare_experiment(baseline, item) for item in candidate_results]
        await self._repository.save_stage(
            run_id=run_id,
            stage_id="parameter_sweep",
            status="completed" if candidates else "not_configured",
            progress=1.0,
            summary={
                "stageId": "parameter_sweep",
                "templateIds": template_ids,
                "experimentId": "parameter_sweep",
                "scope": _STAGE_SCOPES["parameter_sweep"],
            },
            diagnostics={
                "status": "completed" if candidates else "no_candidates_configured",
                "candidateCount": len(candidates),
                "comparisons": comparisons,
                "note": (
                    f"Compared {len(candidates)} configured parameter candidate(s) against baseline."
                    if candidates
                    else "No parameter candidates were configured; report may recommend next experiments but not verified untested parameters."
                ),
            },
            started_at=started_at,
            finished_at=datetime.now(UTC),
        )

    def _stage_diagnostics(
        self,
        stage_id: str,
        baseline: _ExperimentResult,
        candidate_results: list[_ExperimentResult],
        request: StudioSimulationRunCreateRequest,
    ) -> dict[str, Any]:
        if stage_id in {"signal_replay", "signal_spacing_audit", "multi_timeframe_alignment"}:
            return {
                "status": "completed",
                "metrics": baseline.signal_metrics,
                "candidateComparisons": [self._compare_experiment(baseline, item) for item in candidate_results],
                "note": f"Replayed {baseline.signal_metrics.get('signalCount', 0)} actual signal event(s) from historical bars.",
            }
        if stage_id == "risk_policy_replay":
            evaluated_events = int(baseline.risk_metrics.get("evaluatedEvents") or 0)
            return {
                "status": "completed" if evaluated_events else "incomplete_evaluator_coverage",
                "metrics": baseline.risk_metrics,
                "note": (
                    f"Evaluated {evaluated_events} workflow risk decision(s)."
                    if evaluated_events
                    else "Workflow replay did not expose preEntryRisk decisions or runtimeSpecs.riskSpec decisions; risk layer needs evaluator integration for full coverage."
                ),
            }
        if stage_id == "exit_engine_replay":
            return {
                "status": "observed_from_signals",
                "metrics": baseline.exit_metrics,
                "note": "Exit events are derived from replayed signal/position transitions in this implementation step.",
            }
        if stage_id in {"order_spec_replay", "asset_execution_simulation"}:
            return {
                "status": "completed",
                "metrics": {
                    "order": baseline.order_metrics,
                    "trade": baseline.trade_metrics,
                },
                "model": "sim_service.estimate",
                "note": f"Built {baseline.order_metrics.get('orderEvents', 0)} order candidate(s), applied the asset-level simulation estimate model, and closed {baseline.trade_metrics.get('closedTrades', 0)} simulated trade(s).",
            }
        return {"status": "completed", "note": "Simulation stage completed from replay-backed events."}

    def _build_report(
        self,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
        template_ids: list[str],
        replay_data: _ReplayData,
        baseline: _ExperimentResult,
        candidate_results: list[_ExperimentResult],
    ) -> StudioSimulationReportResponse:
        signal_metrics = baseline.signal_metrics
        order_metrics = baseline.order_metrics
        risk_metrics = baseline.risk_metrics
        comparisons = [self._compare_experiment(baseline, item) for item in candidate_results]
        activity_diagnostics = self._activity_diagnostics(request, workflow, baseline, comparisons)
        selection_policy = self._selection_policy(request)
        suggested_next_sweep = self._suggested_next_sweep_candidates(
            request,
            workflow,
            metrics=signal_metrics,
            comparisons=comparisons,
        )
        target = self._coerce_optional_float(signal_metrics.get("targetSignalsPerDay"))
        target_comparable = bool(signal_metrics.get("targetSignalsComparable", True))
        avg_signals = float(signal_metrics.get("avgSignalsPerDay") or 0.0)
        order_activity = activity_diagnostics.get("orderActivity") if isinstance(activity_diagnostics.get("orderActivity"), Mapping) else {}
        reference_orders = self._coerce_optional_float(order_activity.get("referenceOrdersPerDay"))
        avg_orders = self._coerce_optional_float(order_activity.get("avgOrdersPerDay"))
        order_reference_comparable = bool(order_activity.get("referenceComparable", True))
        order_metrics.update(
            {
                "referenceOrdersPerDay": reference_orders,
                "referenceOrdersSource": order_activity.get("referenceOrdersSource"),
                "referenceComparable": order_reference_comparable,
                "referenceCompatibility": order_activity.get("referenceCompatibility"),
            }
        )
        alternation_rate = float(signal_metrics.get("directionAlternationRate") or 0.0)
        expected_slippage = float(order_metrics.get("avgExpectedSlippage") or 0.0)
        pressure = 0.0
        confidence_components: list[dict[str, Any]] = []
        if target_comparable and target is not None and target > 0:
            signal_pressure = abs(avg_signals - target) / target
            pressure += signal_pressure
            confidence_components.append(
                {
                    "key": "signal_target_deviation_pressure",
                    "value": round(signal_pressure, 4),
                    "reason": f"avgSignalsPerDay {round(avg_signals, 4)} versus target {round(target, 4)}",
                }
            )
        if order_reference_comparable and reference_orders is not None and reference_orders > 0 and avg_orders is not None:
            order_pressure = abs(avg_orders - reference_orders) / reference_orders
            pressure += order_pressure
            confidence_components.append(
                {
                    "key": "order_frequency_pressure",
                    "value": round(order_pressure, 4),
                    "reason": f"avgOrdersPerDay {round(avg_orders, 4)} versus backtestOrdersPerDay {round(reference_orders, 4)}",
                }
            )
        if signal_metrics.get("directionSequencePolicy") != "emits_on_direction_change_only":
            pressure += alternation_rate
            confidence_components.append(
                {
                    "key": "direction_alternation_pressure",
                    "value": round(alternation_rate, 4),
                    "reason": "direction alternation is counted only for raw signal sequences",
                }
            )
        slippage_pressure = min(expected_slippage / 10.0, 1.0)
        pressure += slippage_pressure
        confidence_components.append(
            {
                "key": "execution_slippage_pressure",
                "value": round(slippage_pressure, 4),
                "reason": f"avgExpectedSlippage {round(expected_slippage, 4)} divided by 10.0",
            }
        )
        verdict = "not_ready" if pressure >= 1.0 else "watch" if pressure >= 0.35 else "ready"
        if int(signal_metrics.get("signalCount") or 0) == 0:
            verdict = "watch"
        raw_confidence = 0.86 - pressure * 0.16
        confidence = round(max(0.45, min(0.92, raw_confidence)), 2)
        if int(signal_metrics.get("signalCount") or 0) == 0:
            confidence = min(confidence, 0.58)
        confidence_model = {
            "meaning": "confidence_in_verdict_not_deployment_probability",
            "formula": "clamp(0.86 - readinessPressure * 0.16, 0.45, 0.92)",
            "readinessPressure": round(pressure, 4),
            "rawConfidence": round(raw_confidence, 4),
            "finalConfidence": confidence,
            "components": confidence_components,
        }
        recommendations = self._recommendations(baseline, candidate_results, verdict)
        summary = self._executive_summary(baseline, candidate_results, verdict)
        stage_summaries = [
            {
                "stageId": stage_id,
                "status": "not_configured" if stage_id == "parameter_sweep" and not candidate_results else "completed",
                "templateIds": template_ids,
                "scope": _STAGE_SCOPES.get(stage_id, ["simulation"]),
            }
            for stage_id in self._resolve_stages(template_ids)
        ]
        return StudioSimulationReportResponse(
            runId=run_id,
            workflow={
                "workflowId": request.workflow_id,
                "workflowVersion": request.workflow_version,
                "name": getattr(workflow, "name", None),
            },
            window={
                "startTime": request.start_time.isoformat(),
                "endTime": request.end_time.isoformat(),
                "symbols": request.symbols,
                "timeframes": request.timeframes,
                "primaryBars": len(replay_data.primary_bars),
            },
            template={
                "templateId": "all_templates" if len(template_ids) > 1 else template_ids[0],
                "templateIds": template_ids,
                "stages": self._resolve_stages(template_ids),
                "executionModel": "single_run_consolidated_experiments",
                "optimizationObjective": self._optimization_objective(request),
                "primaryObjective": self._objective_description(request),
            },
            verdict=verdict,
            confidenceScore=confidence,
            stageSummaries=stage_summaries,
            signalDiagnostics={
                "status": "completed",
                "summary": summary,
                "metrics": signal_metrics,
                "baseline": self._experiment_payload(baseline),
                "candidateComparisons": comparisons,
                "suggestedNextSweep": {
                    "available": bool(suggested_next_sweep),
                    "selectionPolicy": selection_policy,
                    "source": "simulation_runner",
                    "candidates": suggested_next_sweep,
                },
                "confidenceModel": confidence_model,
                "trackedMetrics": [
                    "signalCount",
                    "avgSignalsPerDay",
                    "targetSignalsPerDay",
                    "excessSignalRatio",
                    "directionAlternationRate",
                    "directionRepeatRate",
                    "trendStabilityAssessment",
                ],
            },
            activityDiagnostics=activity_diagnostics,
            riskDiagnostics={
                "status": "completed" if risk_metrics.get("evaluatedEvents") else "incomplete_evaluator_coverage",
                **risk_metrics,
            },
            exitDiagnostics={
                "status": "observed_from_signals",
                **baseline.exit_metrics,
            },
            orderDiagnostics={
                "status": "completed",
                "model": "sim_service.estimate",
                **order_metrics,
            },
            tradeDiagnostics={
                "status": baseline.trade_metrics.get("status", "no_closed_trades"),
                "baseline": baseline.trade_metrics,
                "candidateComparisons": comparisons,
                "sampleTrades": baseline.trade_events,
                "source": "simulation_trade_ledger",
                "pricingModel": "bar_close_exit_ledger",
            },
            recommendations=recommendations,
            generatedAt=datetime.now(UTC),
        )

    def _derive_bar_subscriptions(self, workflow: Any, request: StudioSimulationRunCreateRequest) -> list[_BarSubscription]:
        subscriptions: list[_BarSubscription] = []
        seen: set[tuple[str | None, str, str]] = set()
        seen_pairs: set[tuple[str, str]] = set()
        request_symbol = str(request.symbols[0]).strip().upper()

        def append(node_id: str | None, symbol: Any, timeframe: Any, history_lookback: Any = None) -> None:
            symbol_text = request_symbol or str(symbol or request_symbol).strip().upper()
            timeframe_text = str(timeframe or request.timeframe).strip()
            if not symbol_text or not timeframe_text:
                return
            pair = (symbol_text, timeframe_text)
            if node_id is None and pair in seen_pairs:
                return
            key = (node_id, symbol_text, timeframe_text)
            if key in seen:
                return
            seen.add(key)
            seen_pairs.add(pair)
            subscriptions.append(
                _BarSubscription(
                    node_id=node_id,
                    symbol=symbol_text,
                    timeframe=timeframe_text,
                    history_lookback=str(history_lookback).strip() if history_lookback else None,
                )
            )

        append(None, request_symbol, request.timeframe)
        for timeframe in request.timeframes:
            append(None, request_symbol, timeframe)
        for node in getattr(workflow, "nodes", []) or []:
            if not getattr(node, "enabled", True):
                continue
            if str(getattr(node, "type", "") or "") not in {"input.market_bars", "source.market_bars"}:
                continue
            config = dict(getattr(node, "config", {}) or {})
            append(
                str(getattr(node, "node_id", "") or getattr(node, "nodeId", "") or "") or None,
                config.get("symbol"),
                config.get("timeframe"),
                config.get("historyLookback") or config.get("duration") or config.get("lookbackBars"),
            )
        for target in getattr(getattr(workflow, "execution_profile", None), "subscription_targets", []) or []:
            if str(getattr(target, "stream", "") or "") == "bars":
                append(None, getattr(target, "symbol", None), getattr(target, "timeframe", None), getattr(target, "history_lookback", None))
        return subscriptions

    def _subscription_history_start(
        self,
        subscription: _BarSubscription,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
    ) -> datetime:
        if subscription.symbol == str(request.symbols[0]).strip().upper() and subscription.timeframe == request.timeframe:
            return request.start_time
        lookback_bars = self._subscription_lookback_bars(subscription, workflow)
        timeframe_seconds = max(self._timeframe_seconds(subscription.timeframe), 1)
        return request.start_time - timedelta(seconds=timeframe_seconds * lookback_bars)

    def _subscription_lookback_bars(self, subscription: _BarSubscription, workflow: Any) -> int:
        explicit = self._lookback_bars_from_text(subscription.history_lookback)
        lookback = explicit if explicit is not None else 0
        node = self._find_node_by_id(workflow, subscription.node_id) if subscription.node_id else None
        if node is not None:
            config = dict(getattr(node, "config", {}) or {})
            lookback = max(lookback, self._coerce_positive_int(config.get("lookbackBars"), 0))
        for config in self._mtf_feature_configs_by_timeframe(workflow, _ReplayData(
            primary_symbol=subscription.symbol,
            primary_timeframe=subscription.timeframe,
            primary_bars=[],
            subscriptions=[],
        )).values():
            timeframe = str(config.get("timeframe") or "").strip()
            if timeframe and timeframe != subscription.timeframe:
                continue
            hma_len = self._coerce_positive_int(config.get("hmaLen"), 55)
            rsi_len = self._coerce_positive_int(config.get("rsiLen"), 14)
            adx_len = self._coerce_positive_int(config.get("adxLen"), 14)
            adx_smooth = self._coerce_positive_int(config.get("adxSmooth"), 14)
            lookback = max(lookback, hma_len * 3, rsi_len + 20, adx_len + adx_smooth + 20)
        return min(max(lookback, 80), 5000)

    @staticmethod
    def _lookback_bars_from_text(value: Any) -> int | None:
        if value is None:
            return None
        text = str(value).strip().lower()
        if not text:
            return None
        parts = text.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].startswith("bar"):
            return max(int(parts[0]), 1)
        if text.isdigit():
            return max(int(text), 1)
        return None

    def _validate_market_data_coverage(
        self,
        *,
        primary_symbol: str,
        primary_timeframe: str,
        bars_by_key: Mapping[tuple[str, str], list[dict[str, Any]]],
    ) -> list[str]:
        primary_bars = bars_by_key.get((primary_symbol, primary_timeframe), [])
        primary_start, primary_end = self._bar_time_bounds(primary_bars)
        if primary_start is None or primary_end is None:
            return []
        warnings: list[str] = []
        for (symbol, timeframe), bars in bars_by_key.items():
            if (symbol, timeframe) == (primary_symbol, primary_timeframe):
                continue
            start, end = self._bar_time_bounds(bars)
            if start is None or end is None:
                raise ValueError(
                    f"No historical bars available for {symbol} {timeframe} "
                    "in the requested date range."
                )
            tolerance = timedelta(seconds=max(self._timeframe_seconds(timeframe), 1))
            if start > primary_start + tolerance:
                raise ValueError(
                    f"Incomplete historical bars for {symbol} {timeframe}: first bar {start.isoformat()} "
                    f"is later than primary {primary_timeframe} first bar {primary_start.isoformat()}."
                )
            if end < primary_end - tolerance:
                warnings.append(
                    f"Trailing historical bars for {symbol} {timeframe} end at {end.isoformat()}, "
                    f"before primary {primary_timeframe} last bar {primary_end.isoformat()}; "
                    "replay will use the latest available higher-timeframe context."
                )
        return warnings

    @classmethod
    def _bar_time_bounds(cls, bars: list[dict[str, Any]]) -> tuple[datetime | None, datetime | None]:
        timestamps = [
            timestamp
            for timestamp in (cls._parse_dt(item.get("timestamp") or item.get("time")) for item in bars)
            if timestamp is not None
        ]
        if not timestamps:
            return None, None
        return min(timestamps), max(timestamps)

    @staticmethod
    def _timeframe_seconds(timeframe: str) -> int:
        text = str(timeframe or "").strip().lower()
        if text.startswith("bar_"):
            text = text[4:]
        unit = text[-1:] if text else ""
        raw_value = text[:-1]
        if unit not in {"s", "m", "h", "d"} or not raw_value.isdigit():
            return 60
        value = max(int(raw_value), 1)
        if unit == "s":
            return value
        if unit == "m":
            return value * 60
        if unit == "h":
            return value * 3600
        return value * 86400

    def _load_cached_bars(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        base_path = os.environ.get("MARKET_DATA_PERSISTENCE_BASE_PATH", "data/market-data").strip() or "data/market-data"
        bars_subdir = os.environ.get("MARKET_DATA_PERSISTENCE_BARS_SUBDIR", "").strip()
        if bars_subdir:
            base_path = os.path.join(base_path, bars_subdir)
        provider = HistoricalDataProvider(base_path=base_path)
        try:
            records = asyncio.run(provider.fetch_bars(symbol, timeframe, start=start, end=end))
        except DataUnavailableError as exc:
            raise ValueError(str(exc)) from exc
        bars: list[dict[str, Any]] = []
        for item in records:
            timestamp = self._parse_dt(item.get("timestamp"))
            if timestamp is None:
                continue
            bars.append(
                {
                    "symbol": item.get("symbol", symbol),
                    "timestamp": timestamp,
                    "time": timestamp,
                    "open": float(item.get("open") or 0.0),
                    "high": float(item.get("high") or 0.0),
                    "low": float(item.get("low") or 0.0),
                    "close": float(item.get("close") or 0.0),
                    "volume": float(item.get("volume") or 0.0),
                }
            )
        return bars

    def _normalize_signals(
        self,
        rows: Sequence[Mapping[str, Any]],
        request: StudioSimulationRunCreateRequest,
        experiment_id: str,
    ) -> list[dict[str, Any]]:
        signals: list[dict[str, Any]] = []
        for row in rows:
            raw_action = str(row.get("action") or "").strip().upper()
            raw_side = str(row.get("side") or "").strip().upper()
            action = raw_action if raw_action in _SIGNAL_ACTIONS else raw_side
            if action not in _SIGNAL_ACTIONS:
                continue
            timestamp = self._timestamp_iso(_signal_timestamp_value(row))
            signals.append(
                {
                    **dict(row),
                    "timestamp": timestamp,
                    "symbol": str(row.get("symbol") or request.symbols[0]).strip().upper(),
                    "action": "BUY" if action == "LONG" else "SELL" if action == "SHORT" else action,
                    "experimentId": experiment_id,
                }
            )
        signals.sort(key=lambda item: str(item.get("timestamp") or ""))
        return signals

    def _signals_align_to_replay_bars(self, signals: list[dict[str, Any]], bars: list[dict[str, Any]]) -> bool:
        if not signals:
            return False
        bar_timestamps = {
            self._timestamp_iso(bar.get("timestamp") or bar.get("time"))
            for bar in bars
        }
        bar_timestamps.discard(None)
        if not bar_timestamps:
            return False
        matched = 0
        for signal_row in signals:
            if self._timestamp_iso(_signal_timestamp_value(signal_row)) in bar_timestamps:
                matched += 1
        return matched > 0

    def _compute_strategy_replay_signals(
        self,
        workflow: Any,
        replay_data: _ReplayData,
        request: StudioSimulationRunCreateRequest,
        experiment_id: str,
    ) -> list[dict[str, Any]]:
        strategy_node = self._find_strategy_node(workflow)
        if strategy_node is None:
            return []
        config = dict(getattr(strategy_node, "config", {}) or {})
        strategy_type = str(config.get("strategyType") or config.get("strategy") or "").strip().lower()
        node_type = str(getattr(strategy_node, "type", "") or "")
        indicator_config = self._resolve_indicator_pack_config(workflow)
        if indicator_config and supports_ae_smf_semantics(indicator_config, config):
            ae_smf = evaluate_ae_smf_liquidity_sweep(
                replay_data.primary_bars,
                indicator_config,
                config,
                symbol=request.symbols[0] if request.symbols else replay_data.primary_symbol,
                replay_source="simulation_runner_ae_smf",
            )
            signals = [{**dict(signal), "experimentId": experiment_id} for signal in ae_smf.signals]
            return self._apply_trend_guardrails_to_replay_signals(signals, workflow, replay_data)
        if indicator_config and supports_quadratic_projection_semantics(indicator_config, config):
            projection = evaluate_quadratic_projection_signals(
                replay_data.primary_bars,
                indicator_config,
                config,
                symbol=request.symbols[0] if request.symbols else replay_data.primary_symbol,
                replay_source="simulation_runner_quadratic_projection",
            )
            signals = [{**dict(signal), "experimentId": experiment_id} for signal in projection.signals]
            return self._apply_trend_guardrails_to_replay_signals(signals, workflow, replay_data)
        if indicator_config and supports_tension_flow_bos_semantics(indicator_config, config):
            tension = evaluate_tension_flow_bos_signals(
                replay_data.primary_bars,
                indicator_config,
                config,
                symbol=request.symbols[0] if request.symbols else replay_data.primary_symbol,
                replay_source="simulation_runner_tension_flow_bos",
            )
            signals = [{**dict(signal), "experimentId": experiment_id} for signal in tension.signals]
            return self._apply_trend_guardrails_to_replay_signals(signals, workflow, replay_data)
        if node_type == "strategy.trend_tracker" or strategy_type in TRENDTRACKER_SIGNAL_STRATEGY_TYPES:
            signals = self._compute_trendtracker_2_pro_signals(replay_data.primary_bars, request, config, experiment_id)
            return self._apply_trend_guardrails_to_replay_signals(signals, workflow, replay_data)
        return []

    def _apply_trend_guardrails_to_replay_signals(
        self,
        signals: list[dict[str, Any]],
        workflow: Any,
        replay_data: _ReplayData,
    ) -> list[dict[str, Any]]:
        if self._find_node(workflow, "risk.trend_guardrails") is None:
            return signals
        trend_context = self._build_trend_guardrail_context(workflow, replay_data)
        filtered: list[dict[str, Any]] = []
        for signal in signals:
            action = str(signal.get("action") or signal.get("side") or "").strip().upper()
            if action not in {"BUY", "SELL"}:
                continue
            risk = self._evaluate_trend_guardrail_for_signal(
                workflow,
                replay_data,
                action,
                self._timestamp_iso(signal.get("timestamp")),
                self._coerce_optional_float(signal.get("price") or signal.get("entryPrice")) or 0.0,
                self._coerce_optional_float(signal.get("adx")),
                trend_context=trend_context,
            )
            if risk.get("decision") == "block":
                continue
            enriched = dict(signal)
            enriched["preEntryRisk"] = risk
            filtered.append(enriched)
        return filtered

    def _evaluate_trend_guardrail_for_signal(
        self,
        workflow: Any,
        replay_data: _ReplayData,
        action: str,
        timestamp: str | None,
        price: float,
        adx: float | None,
        *,
        trend_context: Mapping[str, _TrendBiasLookup] | None = None,
    ) -> dict[str, Any]:
        guardrail = self._find_node(workflow, "risk.trend_guardrails")
        config = dict(getattr(guardrail, "config", {}) or {}) if guardrail is not None else {}
        expected = "long" if action == "BUY" else "short"
        parsed_timestamp = self._parse_dt(timestamp)
        timestamp_iso = parsed_timestamp.isoformat() if parsed_timestamp is not None else timestamp
        confirming = self._required_mtf_timeframes(config, replay_data) if bool(config.get("requireMtfAlignment", False)) else []
        feature_configs = self._mtf_feature_configs_by_timeframe(workflow, replay_data) if confirming else {}
        trend_features: list[dict[str, Any]] = []
        if bool(config.get("requireMtfAlignment", False)):
            for timeframe in confirming:
                if trend_context is not None:
                    bias, status = self._trend_bias_context_from_lookup(trend_context.get(timeframe), timestamp)
                else:
                    bias, status = self._trend_bias_context_at(
                        replay_data.bars_by_key.get((replay_data.primary_symbol, timeframe), []),
                        timestamp,
                        feature_configs.get(timeframe, {}),
                    )
                trend_features.append(
                    {
                        "type": "analysis_result",
                        "data": {
                            "latest": {
                                "trendBias": bias,
                                "timeframe": timeframe,
                                "timestamp": timestamp_iso,
                                "status": status,
                            }
                        },
                    }
                )
        result = evaluate_pre_entry_trend_risk(
            decision={"data": {"action": action, "price": price}},
            signal={
                "symbol": replay_data.primary_symbol,
                "side": action,
                "intendedQty": 1.0,
                "timestamp": timestamp_iso,
            },
            features={
                "type": "analysis_result",
                "data": {
                    "latest": {
                        "trendBias": expected,
                        "close": price,
                        "price": price,
                        "adx": adx,
                        "timestamp": timestamp_iso,
                    }
                },
            },
            trend_features=trend_features,
            market={"price": price},
            context={"timestamp": timestamp_iso},
            config=config,
        )
        payload = result.to_payload()
        payload.setdefault("diagnostics", {})["source"] = "simulation_runner_trend_guardrails"
        return payload

    def _build_trend_guardrail_context(
        self,
        workflow: Any,
        replay_data: _ReplayData,
    ) -> dict[str, _TrendBiasLookup]:
        guardrail = self._find_node(workflow, "risk.trend_guardrails")
        config = dict(getattr(guardrail, "config", {}) or {}) if guardrail is not None else {}
        if not bool(config.get("requireMtfAlignment", False)):
            return {}
        feature_configs = self._mtf_feature_configs_by_timeframe(workflow, replay_data)
        context: dict[str, _TrendBiasLookup] = {}
        for timeframe in self._required_mtf_timeframes(config, replay_data):
            bars = replay_data.bars_by_key.get((replay_data.primary_symbol, timeframe), [])
            series = _shared_compute_trend_bias_series(bars, feature_configs.get(timeframe, {}))
            context[timeframe] = _TrendBiasLookup(
                timestamps=[point.timestamp if point.timestamp.tzinfo else point.timestamp.replace(tzinfo=UTC) for point in series],
                biases=[point.bias for point in series],
                has_bars=bool(bars),
            )
        return context

    @staticmethod
    def _trend_bias_context_from_lookup(
        lookup: _TrendBiasLookup | None,
        timestamp: str | None,
    ) -> tuple[str | None, str]:
        if lookup is None or not lookup.has_bars:
            return None, "no_bars"
        target = StudioSimulationRunner._parse_dt(timestamp)
        if target is None:
            return None, "invalid_timestamp"
        target = target if target.tzinfo else target.replace(tzinfo=UTC)
        index = bisect_right(lookup.timestamps, target) - 1
        if index < 0:
            return None, "no_aligned_bar"
        bias = lookup.biases[index]
        if bias is None:
            return None, "warmup"
        return bias, "ready"

    def _required_mtf_timeframes(self, guardrail_config: Mapping[str, Any], replay_data: _ReplayData) -> list[str]:
        mtf_config = guardrail_config.get("mtfAlignment")
        if isinstance(mtf_config, Mapping):
            required = [
                str(item).strip()
                for item in mtf_config.get("requiredTimeframes", [])
                if str(item).strip()
            ]
            if required:
                return list(dict.fromkeys(required))
        timeframes_cfg = guardrail_config.get("timeframes")
        if isinstance(timeframes_cfg, Mapping):
            confirming = [
                str(item).strip()
                for item in timeframes_cfg.get("confirming", [])
                if str(item).strip()
            ]
            if confirming:
                return list(dict.fromkeys(confirming))
        return list(
            dict.fromkeys(
                item.timeframe
                for item in replay_data.subscriptions
                if item.timeframe != replay_data.primary_timeframe
            )
        )

    def _mtf_feature_configs_by_timeframe(self, workflow: Any, replay_data: _ReplayData) -> dict[str, Mapping[str, Any]]:
        node_timeframes = {
            item.node_id: item.timeframe
            for item in replay_data.subscriptions
            if item.node_id
        }
        configs: dict[str, Mapping[str, Any]] = {}
        guardrail = self._find_node(workflow, "risk.trend_guardrails")
        guardrail_config = dict(getattr(guardrail, "config", {}) or {}) if guardrail is not None else {}
        mtf_config = guardrail_config.get("mtfAlignment")
        if isinstance(mtf_config, Mapping):
            for ref in mtf_config.get("trendFeatureRefs", []):
                if not isinstance(ref, Mapping):
                    continue
                timeframe = str(ref.get("timeframe") or "").strip()
                node_id = str(ref.get("nodeId") or "").strip()
                node = self._find_node_by_id(workflow, node_id)
                if timeframe and node is not None:
                    configs[timeframe] = dict(getattr(node, "config", {}) or {})
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "type", "") or "") != "feature.indicator_pack":
                continue
            config_map = dict(getattr(node, "config", {}) or {})
            node_id = str(getattr(node, "node_id", "") or "")
            timeframe = str(config_map.get("timeframe") or node_timeframes.get(node_id) or "").strip()
            if timeframe:
                configs.setdefault(timeframe, config_map)
        return configs

    def _compute_trendtracker_2_pro_signals(
        self,
        bars: list[dict[str, Any]],
        request: StudioSimulationRunCreateRequest,
        config: Mapping[str, Any],
        experiment_id: str,
    ) -> list[dict[str, Any]]:
        return emit_trendtracker_state_machine_signals(
            bars,
            config,
            symbol=request.symbols[0] if request.symbols else None,
            experiment_id=experiment_id,
            replay_source="simulation_runner_trendtracker_2_pro",
        )

    @staticmethod
    def _find_strategy_node(workflow: Any) -> Any | None:
        fallback = None
        for node in getattr(workflow, "nodes", []) or []:
            node_type = str(getattr(node, "type", "") or "")
            if node_type == "strategy.trend_tracker":
                return node
            if node_type == "decision.signal_rule_engine":
                fallback = node
        return fallback

    @staticmethod
    def _resolve_indicator_pack_config(workflow: Any) -> Mapping[str, Any]:
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "type", "") or "") == "feature.indicator_pack":
                config = getattr(node, "config", None)
                return dict(config) if isinstance(config, Mapping) else {}
        return {}

    def _extract_replay_signal_rows(self, payload: Any) -> list[dict[str, Any]]:
        sequences: list[list[dict[str, Any]]] = []

        def visit(value: Any) -> None:
            if isinstance(value, Mapping):
                raw = value.get("signals")
                if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                    rows = [dict(item) for item in raw if isinstance(item, Mapping)]
                    historical = [
                        item
                        for item in rows
                        if self._parse_dt(_signal_timestamp_value(item)) is not None
                    ]
                    if historical:
                        sequences.append(historical)
                for child in value.values():
                    visit(child)
            elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                for child in value:
                    visit(child)

        visit(payload)
        if sequences:
            sequences.sort(key=len, reverse=True)
            return sequences[0]
        latest_rows: list[dict[str, Any]] = []
        if isinstance(payload, Mapping):
            for key in ("latestHistoricalSignal", "latestSignal"):
                item = payload.get(key)
                if isinstance(item, Mapping):
                    latest_rows.append(dict(item))
        return latest_rows

    @staticmethod
    def _signal_replay_sources(signals: list[dict[str, Any]]) -> dict[str, int]:
        sources: dict[str, int] = {}
        for signal in signals:
            source = str(signal.get("replaySource") or signal.get("source") or "").strip()
            if source:
                sources[source] = sources.get(source, 0) + 1
        return sources

    @classmethod
    def _signal_replay_diagnostics(cls, signals: list[dict[str, Any]]) -> dict[str, Any]:
        diagnostics: dict[str, Any] = {"signals": len(signals), "signalCount": len(signals)}
        replay_sources = cls._signal_replay_sources(signals)
        if replay_sources:
            diagnostics["replaySources"] = replay_sources
        return diagnostics

    @staticmethod
    def _workflow_fingerprint(workflow: Any) -> str:
        payload = (
            workflow.model_dump(mode="json", by_alias=True)
            if hasattr(workflow, "model_dump")
            else dict(workflow) if isinstance(workflow, Mapping) else str(workflow)
        )
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]

    def _signal_metrics(self, signals: list[dict[str, Any]], request: StudioSimulationRunCreateRequest, workflow: Any) -> dict[str, Any]:
        days = max((request.end_time - request.start_time).total_seconds() / 86400.0, 1.0)
        annualized_signals = len(signals) * _CALENDAR_DAYS_PER_YEAR / days
        sides = [str(item.get("action") or "").upper() for item in signals if str(item.get("action") or "").upper() in {"BUY", "SELL"}]
        flips = sum(1 for previous, current in zip(sides, sides[1:], strict=False) if previous != current)
        repeats = sum(1 for previous, current in zip(sides, sides[1:], strict=False) if previous == current)
        denominator = max(len(sides) - 1, 1)
        target, target_source = self._target_signals_per_day(request, workflow)
        avg = annualized_signals / _TRADING_DAYS_PER_YEAR
        target_comparable = self._target_source_is_policy_comparable(target_source)
        sequence_policy = (
            "emits_on_direction_change_only"
            if any(str(item.get("replaySource") or "") in {"simulation_runner_trendtracker_2_pro"} for item in signals)
            else "raw_signal_sequence"
        )
        signal_deviation = (
            round(abs(avg - target) / target, 4)
            if target_comparable and target is not None and target > 0
            else None
        )
        excess = round(max(avg / target - 1.0, 0.0), 4) if target_comparable and target is not None and target > 0 else None
        shortfall = round(max(1.0 - (avg / target), 0.0), 4) if target_comparable and target is not None and target > 0 else None
        return {
            "signalCount": len(signals),
            "replaySources": self._signal_replay_sources(signals),
            "windowDays": round(days, 2),
            "calendarDaysPerYear": _CALENDAR_DAYS_PER_YEAR,
            "tradingDaysPerYear": _TRADING_DAYS_PER_YEAR,
            "annualizedSignals": round(annualized_signals, 4),
            "avgSignalsPerDay": round(avg, 4),
            "targetSignalsPerDay": target,
            "targetSignalsSource": target_source,
            "targetSignalsComparable": target_comparable,
            "targetSignalsCompatibility": self._target_source_compatibility_note(target_source),
            "optimizationObjective": self._optimization_objective(request),
            "primaryObjective": self._objective_description(request),
            "signalTargetDeviationRatio": signal_deviation,
            "excessSignalRatio": excess,
            "signalShortfallRatio": shortfall,
            "directionAlternationRate": round(flips / denominator, 4),
            "directionRepeatRate": round(repeats / denominator, 4),
            "trendFlipRate": round(flips / denominator, 4),
            "sameDirectionRepeatRate": round(repeats / denominator, 4),
            "directionSequencePolicy": sequence_policy,
            "trendStabilityAssessment": "not_measured_from_direction_sequence" if sequence_policy == "emits_on_direction_change_only" else "direction_sequence_diagnostic",
            "buySignals": sum(1 for side in sides if side == "BUY"),
            "sellSignals": sum(1 for side in sides if side == "SELL"),
        }

    def _activity_diagnostics(
        self,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
        baseline: _ExperimentResult,
        comparisons: list[dict[str, Any]],
    ) -> dict[str, Any]:
        reference = self._backtest_baseline_trades_per_day(request, workflow)
        reference_value = reference[0] if reference is not None else None
        reference_source = reference[1] if reference is not None else "not_configured"
        reference_comparable = self._target_source_is_policy_comparable(reference_source)
        avg_orders = self._coerce_optional_float(baseline.order_metrics.get("avgOrdersPerDay"))
        avg_closed_trades = self._coerce_optional_float(baseline.trade_metrics.get("tradesPerYear"))
        avg_closed_trades_per_day = round(avg_closed_trades / _TRADING_DAYS_PER_YEAR, 4) if avg_closed_trades is not None else None
        order_gap = (
            round(float(avg_orders) - float(reference_value), 4)
            if avg_orders is not None and reference_value is not None
            else None
        )
        order_gap_ratio = (
            round(order_gap / float(reference_value), 4)
            if order_gap is not None and reference_value is not None and reference_value > 0
            else None
        )
        return {
            "signalActivity": {
                "signalCount": baseline.signal_metrics.get("signalCount", 0),
                "avgSignalsPerDay": baseline.signal_metrics.get("avgSignalsPerDay", 0.0),
                "targetSignalsPerDay": baseline.signal_metrics.get("targetSignalsPerDay"),
                "targetSignalsSource": baseline.signal_metrics.get("targetSignalsSource"),
                "optimizationObjective": self._optimization_objective(request),
                "primaryObjective": self._objective_description(request),
            },
            "orderActivity": {
                "orderEvents": baseline.order_metrics.get("orderEvents", 0),
                "avgOrdersPerDay": avg_orders,
                "annualizedOrders": baseline.order_metrics.get("annualizedOrders"),
                "referenceOrdersPerDay": reference_value,
                "referenceOrdersSource": reference_source,
                "referenceComparable": reference_comparable,
                "referenceCompatibility": self._target_source_compatibility_note(reference_source),
                "ordersPerDayDelta": order_gap,
                "ordersPerDayDeltaRatio": order_gap_ratio,
            },
            "tradeActivity": {
                "closedTrades": baseline.trade_metrics.get("closedTrades", 0),
                "tradesPerYear": baseline.trade_metrics.get("tradesPerYear", 0.0),
                "avgClosedTradesPerDay": avg_closed_trades_per_day,
                "source": baseline.trade_metrics.get("source"),
                "pricingModel": baseline.trade_metrics.get("pricingModel"),
            },
            "candidateComparisons": comparisons,
        }

    def _target_signals_per_day(self, request: StudioSimulationRunCreateRequest, workflow: Any) -> tuple[float | None, str]:
        explicit = self._first_float_param(request.template.parameter_sweep or {}, "targetSignalsPerDay", "target_signals_per_day")
        if explicit is not None and explicit > 0:
            return explicit, "request.template.parameterSweep.targetSignalsPerDay"
        simulation_spec = getattr(workflow, "simulation_spec", None)
        spec_target, spec_source = self._find_numeric_config(
            simulation_spec,
            ("targetSignalsPerDay", "target_signals_per_day", "dailySignalTarget", "maxSignalsPerDay"),
            "workflow.simulationSpec",
        )
        if spec_target is not None and spec_target > 0:
            return spec_target, spec_source
        return None, "not_configured"

    def _backtest_target_cache_key(
        self,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
    ) -> tuple[str, tuple[str, ...], str, int | None, str]:
        workflow_id = str(getattr(workflow, "workflow_id", "") or request.workflow_id or "")
        symbols = tuple(sorted(str(item).strip().upper() for item in request.symbols if str(item).strip()))
        return (
            workflow_id,
            symbols,
            str(request.timeframe or "").strip(),
            request.workflow_version,
            self._workflow_fingerprint(workflow),
        )

    async def _prime_backtest_signal_target(
        self,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
    ) -> None:
        cache_key = self._backtest_target_cache_key(request, workflow)
        if cache_key in self._backtest_signal_target_cache:
            return
        runner = getattr(self, "_backtest_runner", None)
        if runner is None or not hasattr(runner, "list_runs") or not hasattr(runner, "get_report_summary_async"):
            return
        workflow_id, requested_symbols, timeframe, workflow_version, _workflow_fingerprint = cache_key
        if not workflow_id:
            return
        try:
            runs = list(runner.list_runs(workflow_id=workflow_id))
        except Exception:
            return
        for require_same_version in (True, False):
            for run in runs:
                if getattr(run, "status", None) != "completed":
                    continue
                run_version = getattr(run, "workflow_version", None)
                if require_same_version and workflow_version is not None and run_version not in {None, workflow_version}:
                    continue
                run_timeframe = str(getattr(run, "timeframe", "") or "").strip()
                if timeframe and run_timeframe and run_timeframe != timeframe:
                    continue
                run_symbols = {
                    str(item).strip().upper()
                    for item in getattr(run, "symbols", []) or []
                    if str(item).strip()
                }
                if requested_symbols and run_symbols and not set(requested_symbols).intersection(run_symbols):
                    continue
                try:
                    report = await runner.get_report_summary_async(getattr(run, "run_id"))
                except Exception:
                    continue
                target = self._trades_per_day_from_backtest_report(report)
                if target is None or target <= 0:
                    continue
                run_id = str(getattr(run, "run_id", "") or "")
                trades = dict(getattr(report, "trades", {}) or {})
                source = f"latest_matching_backtest.{run_id}.tradesPerYear"
                trades_per_year = self._coerce_optional_float(trades.get("tradesPerYear"))
                if trades_per_year is not None:
                    source = f"{source}={round(trades_per_year, 4)}"
                if not require_same_version and run_version is not None and workflow_version is not None and run_version != workflow_version:
                    source = f"{source};workflowVersion={run_version}"
                if self._workflow_applies_pre_entry_risk(workflow) and self._backtest_report_has_risk_disabled(report):
                    source = f"{source};riskPolicy=incompatible(backtest_risk_disabled,simulation_pre_entry_risk_enabled)"
                self._backtest_signal_target_cache[cache_key] = (target, source)
                return

    def _backtest_baseline_trades_per_day(self, request: StudioSimulationRunCreateRequest, workflow: Any) -> tuple[float, str] | None:
        cache_key = self._backtest_target_cache_key(request, workflow)
        cached = getattr(self, "_backtest_signal_target_cache", {}).get(cache_key)
        if cached is not None:
            return cached
        workflow_id = cache_key[0]
        requested_symbols = {str(item).strip().upper() for item in request.symbols if str(item).strip()}
        base_path = Path("data/strategy-studio/backtests")
        if not workflow_id or not base_path.exists():
            return None
        candidates: list[tuple[datetime, float, str]] = []
        for report_path in base_path.glob("*/report_summary.json"):
            try:
                payload = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            workflow_payload = payload.get("workflow") if isinstance(payload.get("workflow"), Mapping) else {}
            if str(workflow_payload.get("workflowId") or "") != workflow_id:
                continue
            universe = payload.get("universe") if isinstance(payload.get("universe"), Mapping) else {}
            symbols = (
                {str(item).strip().upper() for item in universe.get("symbols", []) if str(item).strip()}
                if isinstance(universe.get("symbols"), Sequence)
                else set()
            )
            if requested_symbols and symbols and not requested_symbols.intersection(symbols):
                continue
            trades = payload.get("trades") if isinstance(payload.get("trades"), Mapping) else {}
            trades_per_year = self._coerce_optional_float(trades.get("tradesPerYear"))
            trade_count = self._coerce_optional_float(trades.get("total"))
            window = payload.get("window") if isinstance(payload.get("window"), Mapping) else {}
            start = self._parse_dt(window.get("startTime"))
            end = self._parse_dt(window.get("endTime"))
            if trades_per_year is None and (
                trade_count is None or trade_count <= 0 or start is None or end is None or end <= start
            ):
                continue
            if trades_per_year is None:
                days = max((end - start).total_seconds() / 86400.0, 1.0)
                trades_per_year = trade_count * _CALENDAR_DAYS_PER_YEAR / days
            if trades_per_year <= 0:
                continue
            updated = datetime.fromtimestamp(report_path.stat().st_mtime, tz=UTC)
            source = f"latest_matching_backtest_file.{report_path.parent.name}.tradesPerYear={round(trades_per_year, 4)}"
            if self._workflow_applies_pre_entry_risk(workflow) and self._backtest_payload_has_risk_disabled(payload):
                source = f"{source};riskPolicy=incompatible(backtest_risk_disabled,simulation_pre_entry_risk_enabled)"
            candidates.append(
                (
                    updated,
                    round(trades_per_year / _TRADING_DAYS_PER_YEAR, 4),
                    source,
                )
            )
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1], candidates[0][2]

    def _workflow_applies_pre_entry_risk(self, workflow: Any) -> bool:
        return self._find_node(workflow, "risk.trend_guardrails") is not None

    @staticmethod
    def _backtest_report_has_risk_disabled(report: Any) -> bool:
        request_payload = getattr(report, "request", None)
        return StudioSimulationRunner._backtest_payload_has_risk_disabled({"request": request_payload})

    @staticmethod
    def _backtest_payload_has_risk_disabled(payload: Mapping[str, Any]) -> bool:
        request_payload = payload.get("request") if isinstance(payload.get("request"), Mapping) else {}
        risk_payload = request_payload.get("risk") if isinstance(request_payload.get("risk"), Mapping) else {}
        return risk_payload.get("enabled") is False

    @staticmethod
    def _target_source_is_policy_comparable(source: str) -> bool:
        return "riskPolicy=incompatible" not in str(source or "")

    @staticmethod
    def _target_source_compatibility_note(source: str) -> str:
        if StudioSimulationRunner._target_source_is_policy_comparable(source):
            return "comparable"
        return "reference backtest disabled Risk while this simulation applies workflow pre-entry Risk, so the reference is informational only"

    def _trades_per_day_from_backtest_report(self, report: Any) -> float | None:
        trades = dict(getattr(report, "trades", {}) or {})
        trades_per_year = self._coerce_optional_float(trades.get("tradesPerYear"))
        if trades_per_year is None:
            trade_count = self._coerce_optional_float(trades.get("total"))
            window = dict(getattr(report, "window", {}) or {})
            start = self._parse_dt(window.get("startTime"))
            end = self._parse_dt(window.get("endTime"))
            if trade_count is None or trade_count <= 0 or start is None or end is None or end <= start:
                return None
            days = max((end - start).total_seconds() / 86400.0, 1.0)
            trades_per_year = trade_count * _CALENDAR_DAYS_PER_YEAR / days
        if trades_per_year <= 0:
            return None
        return round(trades_per_year / _TRADING_DAYS_PER_YEAR, 4)

    def _find_numeric_config(self, value: Any, keys: Sequence[str], prefix: str) -> tuple[float | None, str]:
        if not isinstance(value, Mapping):
            return None, ""
        key_set = set(keys)
        for key, item in value.items():
            text_key = str(key)
            if text_key in key_set:
                numeric = self._coerce_optional_float(item)
                if numeric is not None:
                    return numeric, f"{prefix}.{text_key}"
            if isinstance(item, Mapping):
                nested, source = self._find_numeric_config(item, keys, f"{prefix}.{text_key}")
                if nested is not None:
                    return nested, source
        return None, ""

    def _build_risk_events(
        self,
        signals: list[dict[str, Any]],
        experiment_id: str,
        workflow: Any,
        request: StudioSimulationRunCreateRequest,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        risk_spec = self._resolve_risk_spec(workflow)
        ee_risk_inputs = self._risk_inputs_from_ee_spec(workflow)
        ee_manages_exits = bool(ee_risk_inputs)
        trade_count_by_day: dict[str, int] = {}
        last_order_by_key: dict[str, datetime] = {}
        positions_by_symbol: dict[str, float] = {}
        for signal_row in signals:
            risk_source_signal = self._strip_signal_embedded_exits(signal_row) if ee_manages_exits else signal_row
            risk_signal = self._merge_risk_inputs(risk_source_signal, ee_risk_inputs)
            pre_entry = signal_row.get("preEntryRisk")
            rule_results: list[dict[str, Any]] = []
            decision = "allow"
            source = "runtime_risk_spec"
            reasons: list[str] = []
            adjustments: dict[str, Any] = {}
            if isinstance(pre_entry, Mapping):
                pre_entry_decision = str(pre_entry.get("decision") or "allow").strip().lower()
                pre_entry_reasons = pre_entry.get("reasons") if isinstance(pre_entry.get("reasons"), list) else []
                rule_results.append(
                    {
                        "ruleId": "workflow.preEntryRisk",
                        "type": "workflow_pre_entry_risk",
                        "decision": pre_entry_decision,
                        "source": "workflow_pre_entry_risk",
                        "reasons": pre_entry_reasons,
                    }
                )
                if pre_entry_decision in {"block", "blocked", "reject", "rejected"}:
                    decision = "block"
                    source = "workflow_pre_entry_risk"
                    reasons.extend(str(item) for item in pre_entry_reasons)
                elif pre_entry_decision in {"degrade", "degraded", "reduce"}:
                    decision = "degrade"
                    source = "workflow_pre_entry_risk"
                    reasons.extend(str(item) for item in pre_entry_reasons)
            if risk_spec:
                spec_result = self._evaluate_risk_spec_for_signal(
                    risk_spec,
                    signal=risk_signal,
                    request=request,
                    trade_count_by_day=trade_count_by_day,
                    last_order_by_key=last_order_by_key,
                    positions_by_symbol=positions_by_symbol,
                )
                rule_results.extend(spec_result["ruleResults"])
                if spec_result["decision"] == "block":
                    decision = "block"
                    source = "runtime_risk_spec"
                    reasons.extend(spec_result["reasons"])
                elif spec_result["decision"] == "degrade" and decision != "block":
                    decision = "degrade"
                    source = "runtime_risk_spec"
                    reasons.extend(spec_result["reasons"])
                    adjustments.update(spec_result.get("adjustments") or {})
            elif not isinstance(pre_entry, Mapping):
                decision = "not_evaluated"
                source = "missing_workflow_risk_decision"
                reasons = ["workflow output did not include preEntryRisk"]
            if decision in {"allow", "allowed", "degrade", "degraded"}:
                day_key = str(signal_row.get("timestamp") or "")[:10]
                if day_key:
                    trade_count_by_day[day_key] = trade_count_by_day.get(day_key, 0) + 1
                self._record_risk_allowed_signal(
                    risk_signal,
                    request=request,
                    last_order_by_key=last_order_by_key,
                    positions_by_symbol=positions_by_symbol,
                    adjusted_quantity=self._coerce_optional_float(adjustments.get("effectiveQuantity")),
                )
            events.append(
                {
                    "experimentId": experiment_id,
                    "timestamp": signal_row.get("timestamp"),
                    "symbol": signal_row.get("symbol"),
                    "side": signal_row.get("action"),
                    "decision": decision,
                    "source": source,
                    "reasons": reasons,
                    "ruleResults": rule_results,
                    "adjustments": adjustments,
                    "signal": risk_signal,
                }
            )
        return events

    @staticmethod
    def _allowed_signals(signals: list[dict[str, Any]], risk_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        allowed: list[dict[str, Any]] = []
        for signal_row, risk_event in zip(signals, risk_events, strict=False):
            decision = str(risk_event.get("decision") or "").strip().lower()
            if decision in {"allow", "allowed", "degrade", "degraded"}:
                event_signal = risk_event.get("signal")
                next_signal = dict(event_signal) if isinstance(event_signal, Mapping) else dict(signal_row)
                next_signal["riskDecision"] = decision
                adjustments = risk_event.get("adjustments")
                if isinstance(adjustments, Mapping):
                    next_signal["riskAdjustments"] = dict(adjustments)
                    effective_quantity = adjustments.get("effectiveQuantity")
                    if effective_quantity is not None:
                        next_signal["riskAdjustedQuantity"] = effective_quantity
                allowed.append(next_signal)
        return allowed

    def _risk_inputs_from_ee_spec(self, workflow: Any) -> dict[str, float]:
        ee_spec = self._resolve_raw_ee_spec(workflow)
        strategy = ee_spec.get("strategyEESpec") or ee_spec.get("strategy_ee_spec")
        if not isinstance(strategy, Mapping):
            return {}
        layers = strategy.get("layers")
        risk_rules = layers.get("risk") if isinstance(layers, Mapping) else []
        if not isinstance(risk_rules, Sequence) or isinstance(risk_rules, (str, bytes)):
            return {}
        for rule in risk_rules:
            if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                continue
            params = dict(rule.get("params") or rule.get("config") or {}) if isinstance(rule.get("params") or rule.get("config"), Mapping) else {}
            rule_id = str(rule.get("ruleId") or rule.get("rule_id") or "").strip()
            rule_type = str(rule.get("type") or rule.get("ruleType") or "").strip()
            mode = str(params.get("mode") or "").strip()
            unit = str(params.get("unit") or "").strip()
            atr_multiple = self._first_float_param(params, "atrMultiplier", "atr_multiple", "multiplier")
            if atr_multiple is None and (rule_id == "hard_stop.atr_multiple" or unit == "atr" or mode == "atr_multiple"):
                atr_multiple = self._first_float_param(params, "value")
            if rule_id == "hard_stop.atr_multiple" or unit == "atr" or mode == "atr_multiple":
                if atr_multiple is not None and atr_multiple > 0:
                    return {"atrMultiple": atr_multiple}
                continue
            stop_distance = self._first_float_param(
                params,
                "stopDistancePoints",
                "stop_distance_points",
                "hardStopPoints",
                "initialRiskPoints",
                "points",
                "value",
            )
            if (rule_type in {"hardStop", "hard_stop"} or rule_id.startswith("hard_stop.")) and stop_distance is not None and stop_distance > 0:
                return {"stopDistancePoints": stop_distance}
        return {}

    @staticmethod
    def _merge_risk_inputs(signal: Mapping[str, Any], risk_inputs: Mapping[str, float]) -> dict[str, Any]:
        if not risk_inputs:
            return dict(signal)
        merged = dict(signal)
        for key, value in risk_inputs.items():
            if merged.get(key) is None:
                merged[key] = value
        return merged

    @staticmethod
    def _ee_spec_manages_exits(ee_spec: ExitEngineSpec | None) -> bool:
        return bool(ee_spec is not None and ee_spec.enabled and ee_spec.strategy_ee_spec is not None)

    @classmethod
    def _strip_signal_embedded_exits(cls, signal: Mapping[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in dict(signal).items() if key not in _SIGNAL_EMBEDDED_EXIT_KEYS}

    def _apply_runtime_exit_priority(
        self,
        signals: Sequence[Mapping[str, Any]],
        ee_spec: ExitEngineSpec | None,
    ) -> list[dict[str, Any]]:
        if not self._ee_spec_manages_exits(ee_spec):
            return [dict(signal) for signal in signals]
        normalized: list[dict[str, Any]] = []
        for signal in signals:
            next_signal = self._strip_signal_embedded_exits(signal)
            next_signal["exitPrioritySource"] = "runtime_ee_spec"
            normalized.append(next_signal)
        return normalized

    def _build_exit_events(
        self,
        signals: list[dict[str, Any]],
        experiment_id: str,
        bars: list[dict[str, Any]],
        ee_spec: ExitEngineSpec | None,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        position: dict[str, Any] | None = None
        ee_context: EEContext | None = None
        signals_by_time = {
            self._timestamp_iso(signal.get("timestamp")): signal
            for signal in signals
            if self._timestamp_iso(signal.get("timestamp"))
        }
        ee_atr_values = estimate_ee_atr_series(bars, ee_spec) if ee_spec is not None else None

        def append_ee_decision(*, bar_time: str, close_price: float, bar_index: int, signal: Mapping[str, Any] | None = None) -> str | None:
            nonlocal position, ee_context
            if position is None or ee_spec is None or ee_context is None:
                return None
            signal_action, signal_side = self._ee_signal_context(signal)
            ee_timeframe = (
                ee_spec.strategy_ee_spec.runtime.timeframe
                if ee_spec.strategy_ee_spec is not None
                else None
            )
            decision = evaluate_ee(
                ee_spec,
                ee_context,
                EEMarketSnapshot(
                    price=close_price,
                    timestamp=bar_time,
                    timeframe=ee_timeframe,
                    atr=ee_atr_values[bar_index] if ee_atr_values is not None and 0 <= bar_index < len(ee_atr_values) else None,
                    barIndex=bar_index,
                    isBarClose=True,
                    confirmedTimeframes=[ee_timeframe] if ee_timeframe else [],
                    signalAction=signal_action,
                    signalSide=signal_side,
                ),
            )
            events.append(
                {
                    "experimentId": experiment_id,
                    "timestamp": bar_time,
                    "symbol": position.get("symbol"),
                    "side": position.get("side"),
                    "decision": decision.model_dump(by_alias=True, mode="json"),
                    "source": "evaluate_ee",
                }
            )
            if decision.action.type in {"EXIT_POSITION", "PARTIAL_EXIT"}:
                reason = str(decision.action.reason or decision.action.type)
                position = None
                ee_context = None
                return reason
            return None

        for index, bar in enumerate(bars):
            bar_time = self._timestamp_iso(bar.get("timestamp") or bar.get("time"))
            close = self._coerce_float(bar.get("close"), 0.0)
            signal = signals_by_time.get(bar_time)
            if position is not None and ee_spec is not None and ee_context is not None:
                ee_context.state_metrics.holding_bars += 1
                entry_time = self._parse_dt(position.get("entryTime"))
                current_time = self._parse_dt(bar_time)
                if entry_time is not None and current_time is not None:
                    ee_context.state_metrics.holding_seconds = int(max((current_time - entry_time).total_seconds(), 0.0))
                exit_reason = append_ee_decision(bar_time=bar_time, close_price=close, bar_index=index, signal=signal)
                if exit_reason is not None and exit_reason != "reverse_signal":
                    continue
            if signal is None:
                continue
            side = str(signal.get("action") or "").upper()
            next_position_side = "LONG" if side == "BUY" else "SHORT" if side == "SELL" else None
            if next_position_side is None:
                continue
            if position is not None and position.get("side") != next_position_side:
                continue
            if position is None:
                entry_price = self._coerce_float(signal.get("entryPrice") or signal.get("price"), close)
                quantity = self._coerce_float(signal.get("quantity"), 1.0)
                position = {
                    "symbol": signal.get("symbol"),
                    "side": next_position_side,
                    "quantity": quantity,
                    "entryPrice": entry_price,
                    "entryTime": bar_time,
                }
                if ee_spec is not None:
                    ee_context = EEContext(
                        position=EEPosition(
                            symbol=str(position["symbol"]),
                            side="long" if next_position_side == "LONG" else "short",
                            quantity=quantity,
                            entryPrice=entry_price,
                            entryTime=bar_time,
                        )
                    )
                    append_ee_decision(bar_time=bar_time, close_price=close, bar_index=index, signal=signal)
        return events

    def _build_trade_events(
        self,
        signals: list[dict[str, Any]],
        order_events: list[dict[str, Any]],
        experiment_id: str,
        bars: list[dict[str, Any]],
        ee_spec: ExitEngineSpec | None,
        request: StudioSimulationRunCreateRequest,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        position: _TradeLedgerPosition | None = None
        ee_context: EEContext | None = None
        signals_by_time = {
            self._timestamp_iso(signal.get("timestamp")): signal
            for signal in signals
            if self._timestamp_iso(signal.get("timestamp"))
        }
        orders_by_key = self._simulated_entry_orders_by_key(order_events)
        ee_atr_values = estimate_ee_atr_series(bars, ee_spec) if ee_spec is not None else None

        def close_position(
            *,
            exit_time: str,
            exit_price: float,
            exit_bar_index: int,
            reason: str,
            ee_decision: Mapping[str, Any] | None = None,
        ) -> None:
            nonlocal position, ee_context
            if position is None:
                return
            multiplier = 1.0 if position.side == "LONG" else -1.0
            gross_pnl = (exit_price - position.entry_price) * position.quantity * multiplier * position.point_value
            commission = self._simulation_round_trip_commission(
                request.execution.commission_model,
                position.symbol,
                position.quantity,
                entry_price=position.entry_price,
                exit_price=exit_price,
            )
            entry_dt = self._parse_dt(position.entry_time)
            exit_dt = self._parse_dt(exit_time)
            holding_seconds = int(max((exit_dt - entry_dt).total_seconds(), 0.0)) if entry_dt and exit_dt else None
            events.append(
                {
                    "tradeId": f"trade_{uuid4().hex[:16]}",
                    "experimentId": experiment_id,
                    "symbol": position.symbol,
                    "side": position.side,
                    "quantity": position.quantity,
                    "entryTime": position.entry_time,
                    "exitTime": exit_time,
                    "entryPrice": round(position.entry_price, 8),
                    "exitPrice": round(exit_price, 8),
                    "pointValue": position.point_value,
                    "grossPnl": round(gross_pnl, 6),
                    "commission": round(commission, 6),
                    "pnl": round(gross_pnl - commission, 6),
                    "exitReason": reason,
                    "holdingBars": max(exit_bar_index - position.entry_bar_index, 0),
                    "holdingSeconds": holding_seconds,
                    "mfePoints": round(position.mfe_points, 6),
                    "maePoints": round(position.mae_points, 6),
                    "entryOrder": position.entry_order,
                    "exitOrder": {
                        "source": "simulation_trade_ledger",
                        "orderType": "MARKET",
                        "fillPrice": round(exit_price, 8),
                        "pricingModel": "bar_close_exit_ledger",
                        "reason": reason,
                    },
                    **({"exitEngineDecision": dict(ee_decision)} if ee_decision is not None else {}),
                }
            )
            position = None
            ee_context = None

        def apply_ee_decision(decision: Any, *, bar_time: str, close_price: float, bar_index: int) -> str | None:
            nonlocal position
            if position is None:
                return None
            action = decision.action
            target_price = action.target_price
            if target_price is not None and action.type in {"PLACE_STOP", "MOVE_STOP"}:
                position.stop_loss = float(target_price)
            elif target_price is not None and action.type in {"PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
                position.take_profit = float(target_price)
            elif action.type in {"EXIT_POSITION", "PARTIAL_EXIT"}:
                close_position(
                    exit_time=bar_time,
                    exit_price=float(target_price if target_price is not None else close_price),
                    exit_bar_index=bar_index,
                    reason=str(action.reason or action.type),
                    ee_decision=decision.model_dump(by_alias=True, mode="json"),
                )
                return str(action.reason or action.type)
            return None

        for index, bar in enumerate(bars):
            bar_time = self._timestamp_iso(bar.get("timestamp") or bar.get("time"))
            if not bar_time:
                continue
            close = self._coerce_float(bar.get("close"), 0.0)
            signal = signals_by_time.get(bar_time)
            if position is not None:
                points = (close - position.entry_price) * (1.0 if position.side == "LONG" else -1.0)
                position.mfe_points = max(position.mfe_points, points)
                position.mae_points = min(position.mae_points, points)
                target_exit = self._trade_target_exit(position, bar)
                if target_exit is not None:
                    reason, fill_price = target_exit
                    close_position(
                        exit_time=bar_time,
                        exit_price=fill_price,
                        exit_bar_index=index,
                        reason=reason,
                    )
                    continue
                if ee_spec is not None and ee_context is not None:
                    ee_context.state_metrics.holding_bars += 1
                    entry_time = self._parse_dt(position.entry_time)
                    current_time = self._parse_dt(bar_time)
                    if entry_time is not None and current_time is not None:
                        ee_context.state_metrics.holding_seconds = int(max((current_time - entry_time).total_seconds(), 0.0))
                    signal_action, signal_side = self._ee_signal_context(signal)
                    ee_timeframe = (
                        ee_spec.strategy_ee_spec.runtime.timeframe
                        if ee_spec.strategy_ee_spec is not None
                        else None
                    )
                    decision = evaluate_ee(
                        ee_spec,
                        ee_context,
                        EEMarketSnapshot(
                            price=close,
                            timestamp=bar_time,
                            timeframe=ee_timeframe,
                            atr=ee_atr_values[index] if ee_atr_values is not None and 0 <= index < len(ee_atr_values) else None,
                            barIndex=index,
                            isBarClose=True,
                            confirmedTimeframes=[ee_timeframe] if ee_timeframe else [],
                            signalAction=signal_action,
                            signalSide=signal_side,
                        ),
                    )
                    exit_reason = apply_ee_decision(decision, bar_time=bar_time, close_price=close, bar_index=index)
                    if exit_reason is not None and exit_reason != "reverse_signal":
                        continue
            if signal is None:
                continue
            side = str(signal.get("action") or signal.get("side") or "").upper()
            next_position_side = "LONG" if side == "BUY" else "SHORT" if side == "SELL" else None
            if next_position_side is None:
                continue
            if position is not None and position.side != next_position_side:
                continue
            if position is not None:
                continue
            order_event = self._match_simulated_entry_order(orders_by_key, signal, bar_time, side)
            if order_event is None:
                continue
            order_pricing = order_event.get("orderPricing") if isinstance(order_event.get("orderPricing"), Mapping) else {}
            entry_price = self._coerce_float(
                order_pricing.get("effectiveEntryPrice") or order_event.get("entryPrice") or signal.get("entryPrice") or signal.get("price"),
                close,
            )
            quantity = self._coerce_float(order_event.get("quantity") or signal.get("riskAdjustedQuantity") or signal.get("quantity"), float(request.execution.default_quantity or 1.0))
            symbol = str(signal.get("symbol") or order_event.get("symbol") or request.symbols[0])
            point_value = self._default_point_value(symbol) or 1.0
            position = _TradeLedgerPosition(
                symbol=symbol,
                side=next_position_side,
                quantity=quantity,
                entry_price=entry_price,
                entry_time=bar_time,
                entry_bar_index=index,
                point_value=point_value,
                entry_order={
                    "source": "order_spec_replay",
                    "status": order_event.get("status"),
                    "orderType": order_event.get("orderType"),
                    "timeInForce": order_event.get("timeInForce"),
                    "fillPrice": round(entry_price, 8),
                    "pricingModel": "order_pricing_effective_entry",
                    "assetSimulation": order_event.get("assetSimulation"),
                },
            )
            if ee_spec is not None:
                ee_context = EEContext(
                    position=EEPosition(
                        symbol=symbol,
                        side="long" if next_position_side == "LONG" else "short",
                        quantity=quantity,
                        entryPrice=entry_price,
                        entryTime=bar_time,
                    )
                )
                position.ee_context = ee_context
                signal_action, signal_side = self._ee_signal_context(signal)
                ee_timeframe = (
                    ee_spec.strategy_ee_spec.runtime.timeframe
                    if ee_spec.strategy_ee_spec is not None
                    else None
                )
                decision = evaluate_ee(
                    ee_spec,
                    ee_context,
                    EEMarketSnapshot(
                        price=close,
                        timestamp=bar_time,
                        timeframe=ee_timeframe,
                        atr=ee_atr_values[index] if ee_atr_values is not None and 0 <= index < len(ee_atr_values) else None,
                        barIndex=index,
                        isBarClose=True,
                        confirmedTimeframes=[ee_timeframe] if ee_timeframe else [],
                        signalAction=signal_action,
                        signalSide=signal_side,
                    ),
                )
                apply_ee_decision(decision, bar_time=bar_time, close_price=close, bar_index=index)
        if position is not None and bars:
            last_bar = bars[-1]
            last_time = self._timestamp_iso(last_bar.get("timestamp") or last_bar.get("time"))
            if last_time:
                close_position(
                    exit_time=last_time,
                    exit_price=self._coerce_float(last_bar.get("close"), position.entry_price),
                    exit_bar_index=max(len(bars) - 1, position.entry_bar_index),
                    reason="end_of_window",
                )
        return events

    def _filter_flat_entry_signals(
        self,
        signals: list[dict[str, Any]],
        bars: list[dict[str, Any]],
        ee_spec: ExitEngineSpec | None,
        request: StudioSimulationRunCreateRequest,
    ) -> list[dict[str, Any]]:
        executable: list[dict[str, Any]] = []
        position: _TradeLedgerPosition | None = None
        ee_context: EEContext | None = None
        signals_by_time = {
            self._timestamp_iso(signal.get("timestamp")): signal
            for signal in signals
            if self._timestamp_iso(signal.get("timestamp"))
        }
        ee_atr_values = estimate_ee_atr_series(bars, ee_spec) if ee_spec is not None else None

        def close_position() -> None:
            nonlocal position, ee_context
            position = None
            ee_context = None

        def apply_ee_decision(decision: Any) -> str | None:
            nonlocal position
            if position is None:
                return None
            action = decision.action
            target_price = action.target_price
            if target_price is not None and action.type in {"PLACE_STOP", "MOVE_STOP"}:
                position.stop_loss = float(target_price)
            elif target_price is not None and action.type in {"PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
                position.take_profit = float(target_price)
            elif action.type in {"EXIT_POSITION", "PARTIAL_EXIT"}:
                close_position()
                return str(action.reason or action.type)
            return None

        for index, bar in enumerate(bars):
            bar_time = self._timestamp_iso(bar.get("timestamp") or bar.get("time"))
            if not bar_time:
                continue
            close = self._coerce_float(bar.get("close"), 0.0)
            if position is not None:
                if self._trade_target_exit(position, bar) is not None:
                    close_position()
                elif ee_spec is not None and ee_context is not None:
                    ee_context.state_metrics.holding_bars += 1
                    entry_time = self._parse_dt(position.entry_time)
                    current_time = self._parse_dt(bar_time)
                    if entry_time is not None and current_time is not None:
                        ee_context.state_metrics.holding_seconds = int(max((current_time - entry_time).total_seconds(), 0.0))
                    signal = signals_by_time.get(bar_time)
                    signal_action, signal_side = self._ee_signal_context(signal)
                    ee_timeframe = (
                        ee_spec.strategy_ee_spec.runtime.timeframe
                        if ee_spec.strategy_ee_spec is not None
                        else None
                    )
                    decision = evaluate_ee(
                        ee_spec,
                        ee_context,
                        EEMarketSnapshot(
                            price=close,
                            timestamp=bar_time,
                            timeframe=ee_timeframe,
                            atr=ee_atr_values[index] if ee_atr_values is not None and 0 <= index < len(ee_atr_values) else None,
                            barIndex=index,
                            isBarClose=True,
                            confirmedTimeframes=[ee_timeframe] if ee_timeframe else [],
                            signalAction=signal_action,
                            signalSide=signal_side,
                        ),
                    )
                    apply_ee_decision(decision)
            signal = signals_by_time.get(bar_time)
            if signal is None:
                continue
            side = str(signal.get("action") or signal.get("side") or "").upper()
            next_position_side = "LONG" if side == "BUY" else "SHORT" if side == "SELL" else None
            if next_position_side is None:
                continue
            if position is not None and position.side != next_position_side:
                continue
            if position is not None:
                continue
            executable.append(signal)
            entry_price = self._coerce_float(signal.get("entryPrice") or signal.get("price"), close)
            quantity = self._coerce_float(signal.get("riskAdjustedQuantity") or signal.get("quantity"), float(request.execution.default_quantity or 1.0))
            symbol = str(signal.get("symbol") or request.symbols[0])
            position = _TradeLedgerPosition(
                symbol=symbol,
                side=next_position_side,
                quantity=quantity,
                entry_price=entry_price,
                entry_time=bar_time,
                entry_bar_index=index,
                point_value=self._default_point_value(symbol) or 1.0,
                entry_order={},
            )
            if ee_spec is not None:
                ee_context = EEContext(
                    position=EEPosition(
                        symbol=symbol,
                        side="long" if next_position_side == "LONG" else "short",
                        quantity=quantity,
                        entryPrice=entry_price,
                        entryTime=bar_time,
                    )
                )
                position.ee_context = ee_context
                signal_action, signal_side = self._ee_signal_context(signal)
                ee_timeframe = (
                    ee_spec.strategy_ee_spec.runtime.timeframe
                    if ee_spec.strategy_ee_spec is not None
                    else None
                )
                decision = evaluate_ee(
                    ee_spec,
                    ee_context,
                    EEMarketSnapshot(
                        price=close,
                        timestamp=bar_time,
                        timeframe=ee_timeframe,
                        atr=ee_atr_values[index] if ee_atr_values is not None and 0 <= index < len(ee_atr_values) else None,
                        barIndex=index,
                        isBarClose=True,
                        confirmedTimeframes=[ee_timeframe] if ee_timeframe else [],
                        signalAction=signal_action,
                        signalSide=signal_side,
                    ),
                )
                apply_ee_decision(decision)
        return executable

    @staticmethod
    def _ee_signal_context(signal: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
        if signal is None:
            return None, None
        return ee_signal_context_from_action(signal.get("action"), signal.get("side"))

    def _trade_target_exit(self, position: _TradeLedgerPosition, bar: Mapping[str, Any]) -> tuple[str, float] | None:
        if position.stop_loss is None and position.take_profit is None:
            return None
        high = self._coerce_float(bar.get("high"), self._coerce_float(bar.get("close"), position.entry_price))
        low = self._coerce_float(bar.get("low"), self._coerce_float(bar.get("close"), position.entry_price))
        open_price = self._coerce_float(bar.get("open"), self._coerce_float(bar.get("close"), position.entry_price))
        if high < low:
            high, low = low, high
        stop_loss = position.stop_loss
        take_profit = position.take_profit
        if position.side == "LONG":
            if stop_loss is not None and low <= stop_loss:
                return "stop_loss", max(low, min(high, min(stop_loss, open_price)))
            if take_profit is not None and high >= take_profit:
                return "take_profit", max(low, min(high, max(take_profit, open_price)))
        else:
            if stop_loss is not None and high >= stop_loss:
                return "stop_loss", max(low, min(high, max(stop_loss, open_price)))
            if take_profit is not None and low <= take_profit:
                return "take_profit", max(low, min(high, min(take_profit, open_price)))
        return None

    @classmethod
    def _simulated_entry_orders_by_key(cls, order_events: list[dict[str, Any]]) -> dict[tuple[str | None, str], list[dict[str, Any]]]:
        orders: dict[tuple[str | None, str], list[dict[str, Any]]] = {}
        for event in order_events:
            if str(event.get("status") or "").lower() != "simulated":
                continue
            timestamp = cls._timestamp_iso(event.get("timestamp"))
            side = str(event.get("side") or "").upper()
            orders.setdefault((timestamp, side), []).append(event)
        return orders

    @classmethod
    def _match_simulated_entry_order(
        cls,
        orders_by_key: dict[tuple[str | None, str], list[dict[str, Any]]],
        signal: Mapping[str, Any],
        timestamp: str,
        side: str,
    ) -> dict[str, Any] | None:
        candidates = orders_by_key.get((timestamp, side))
        if not candidates:
            return None
        symbol = str(signal.get("symbol") or "").upper()
        for index, candidate in enumerate(candidates):
            if symbol and str(candidate.get("symbol") or "").upper() != symbol:
                continue
            return candidates.pop(index)
        return candidates.pop(0)

    async def _build_order_events(
        self,
        run_id: str,
        signals: list[dict[str, Any]],
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
        experiment_id: str,
        *,
        progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> list[dict[str, Any]]:
        if self._asset_simulation_service is None:
            raise RuntimeError("Asset-level SimulationService is required for order simulation.")
        events: list[dict[str, Any]] = []
        total_signals = len(signals)

        async def maybe_report_progress(processed: int) -> None:
            if progress_callback is None:
                return
            if processed == 0 or processed == total_signals or processed % 100 == 0:
                await progress_callback(processed, total_signals)

        await maybe_report_progress(0)
        order_spec = self._resolve_order_spec(workflow)
        if order_spec and order_spec.get("enabled") is False:
            raise RuntimeError("OrderSpec is disabled; order simulation requires an enabled runtimeSpecs.orderSpec.")
        defaults = order_spec.get("defaults") if isinstance(order_spec.get("defaults"), Mapping) else {}
        risk_guards = order_spec.get("riskGuards") if isinstance(order_spec.get("riskGuards"), Mapping) else {}
        base_quantity = self._coerce_float(order_spec.get("defaultQuantity"), self._coerce_float(defaults.get("defaultQuantity"), float(request.execution.default_quantity or 1.0)))
        order_type = self._resolve_order_type(order_spec, request)
        time_in_force = str(defaults.get("timeInForce") or order_spec.get("timeInForce") or "DAY").strip().upper() or "DAY"
        allow_live_orders = self._coerce_bool(defaults.get("allowLiveOrders", order_spec.get("allowLiveOrders", False)), False)
        requires_human_review = self._coerce_bool(defaults.get("requiresHumanReview", order_spec.get("requiresHumanReview", True)), True)
        order_mode = self._resolve_order_mode(order_spec)
        channel = str(defaults.get("channel") or order_spec.get("channel") or "paper").strip() or "paper"
        default_max_slippage = self._max_configured_slippage_ticks(request)
        max_slippage_ticks = self._coerce_float(
            risk_guards.get("maxSlippageTicks", order_spec.get("maxSlippageTicks", default_max_slippage)),
            default_max_slippage,
        )
        reject_stale_quote_seconds = self._coerce_float(
            risk_guards.get("rejectIfStaleQuoteSeconds", order_spec.get("rejectIfStaleQuoteSeconds", 0.0)),
            0.0,
        )
        order_guard = {
            "maxSlippageTicks": max_slippage_ticks,
            "rejectIfStaleQuoteSeconds": reject_stale_quote_seconds,
        }
        for index, signal_row in enumerate(signals, start=1):
            price = self._coerce_float(
                signal_row.get("price") or signal_row.get("entryPrice") or signal_row.get("close"),
                0.0,
            )
            quantity = self._coerce_float(signal_row.get("riskAdjustedQuantity"), base_quantity)
            order_pricing = self._order_pricing_decision(order_spec, signal_row, price, order_type)
            order_runner_plan = self._order_runner_exit_plan(
                order_spec=order_spec,
                signal=signal_row,
                quantity=quantity,
                price=price,
                experiment_id=experiment_id,
            )
            if order_runner_plan is not None and order_runner_plan.get("orderType"):
                order_type = str(order_runner_plan["orderType"])
                order_pricing = {
                    **order_pricing,
                    "status": "priced",
                    "entryMode": "ORDER_RUNNER_EXIT_PROTECTION",
                    "limitFormula": "order_runner",
                    "fallback": order_runner_plan.get("fallback"),
                    "limitPrice": order_runner_plan.get("limitPrice"),
                    "effectiveEntryPrice": order_runner_plan.get("limitPrice") or price,
                    "orderRunnerPlan": order_runner_plan,
                }
            broker_validation = self._broker_order_validation(
                order_spec,
                signal_row,
                quantity=quantity,
                order_type=order_type,
                time_in_force=time_in_force,
                channel=channel,
                allow_live_orders=allow_live_orders,
                order_pricing=order_pricing,
                reject_stale_quote_seconds=reject_stale_quote_seconds,
            )
            attached_orders = self._attached_order_plan(
                order_spec,
                signal_row,
                quantity=quantity,
                entry_price=self._coerce_float(order_pricing.get("effectiveEntryPrice"), price),
            )
            common_event = {
                "experimentId": experiment_id,
                "timestamp": signal_row.get("timestamp"),
                "symbol": signal_row.get("symbol"),
                "side": signal_row.get("action"),
                "quantity": quantity,
                "orderType": order_type,
                "timeInForce": time_in_force,
                "orderMode": order_mode,
                "channel": channel,
                "allowLiveOrders": allow_live_orders,
                "requiresHumanReview": requires_human_review,
                "orderGuard": order_guard,
                "orderPricing": order_pricing,
                "orderRunnerPlan": order_runner_plan,
                "brokerValidation": broker_validation,
                "attachedOrders": attached_orders,
                "orderLifecycle": self._order_lifecycle(
                    "created",
                    broker_validation=broker_validation,
                    signal=signal_row,
                    order_type=order_type,
                    order_pricing=order_pricing,
                ),
                "commissionModel": request.execution.commission_model,
                "fillModel": request.execution.fill_model,
                "slippageTicks": request.execution.slippage_ticks,
                "entryPrice": price,
                "orderSpec": order_spec,
                "signal": signal_row,
            }
            if str(order_pricing.get("status") or "").startswith("rejected"):
                events.append(
                    {
                        **common_event,
                        "status": "rejected_by_order_spec",
                        "rejectionReason": order_pricing.get("reason"),
                        "assetSimulation": None,
                    }
                )
                await maybe_report_progress(index)
                continue
            if broker_validation.get("decision") == "reject":
                events.append(
                    {
                        **common_event,
                        "status": "rejected_by_broker_simulation",
                        "rejectionReason": broker_validation.get("reason"),
                        "assetSimulation": None,
                        "orderLifecycle": self._order_lifecycle(
                            "rejected",
                            broker_validation=broker_validation,
                            signal=signal_row,
                            order_type=order_type,
                            order_pricing=order_pricing,
                        ),
                    }
                )
                await maybe_report_progress(index)
                continue
            estimate = await self._asset_level_estimate(
                run_id,
                signal_row,
                request,
                experiment_id=experiment_id,
                quantity=quantity,
                entry_price=self._coerce_float(order_pricing.get("effectiveEntryPrice"), price),
                mark_price=price,
                order_type=order_type,
                time_in_force=time_in_force,
                allow_live_orders=allow_live_orders,
                order_mode=order_mode,
                channel=channel,
                max_slippage_ticks=max_slippage_ticks,
                reject_stale_quote_seconds=reject_stale_quote_seconds,
                order_pricing=order_pricing,
                order_runner_plan=order_runner_plan,
            )
            events.append(
                {
                    **common_event,
                    "status": "asset_simulation_timeout" if estimate.get("status") == "timeout" else "simulated",
                    "assetSimulation": estimate,
                    "orderLifecycle": self._order_lifecycle(
                        "submitted",
                        broker_validation=broker_validation,
                        asset_simulation=estimate,
                        signal=signal_row,
                        order_type=order_type,
                        order_pricing=order_pricing,
                    ),
                }
            )
            await maybe_report_progress(index)
        return events

    def _order_runner_exit_plan(
        self,
        *,
        order_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        quantity: float,
        price: float,
        experiment_id: str,
    ) -> dict[str, Any] | None:
        exit_protection = order_spec.get("exitProtection")
        if not isinstance(exit_protection, Mapping) or not self._coerce_bool(exit_protection.get("enabled"), False):
            return None
        target_stop_price = self._coerce_float(
            signal.get("targetStopPrice")
            or signal.get("target_stop_price")
            or signal.get("stopPrice")
            or signal.get("stop_price"),
            None,
        )
        if target_stop_price is None:
            return None
        raw_side = str(signal.get("action") or signal.get("side") or "").strip().upper()
        if raw_side not in {"BUY", "SELL"}:
            return None
        position_side = str(signal.get("positionSide") or signal.get("position_side") or "").strip().upper()
        if position_side not in {"LONG", "SHORT"}:
            position_side = "LONG" if raw_side == "SELL" else "SHORT"
        intent = ExitExecutionIntent.model_validate(
            {
                "intentId": str(signal.get("signalId") or signal.get("id") or f"sim-exit-{uuid4().hex[:16]}"),
                "symbol": str(signal.get("symbol") or ""),
                "side": raw_side,
                "quantity": quantity,
                "positionSide": position_side,
                "targetStopPrice": target_stop_price,
                "triggerPrice": self._coerce_float(signal.get("triggerPrice") or signal.get("trigger_price"), price),
                "reason": str(signal.get("reason") or "simulation_exit_protection"),
                "decisionTraceId": str(signal.get("decisionTraceId") or signal.get("decision_trace_id") or ""),
                "orderSpecId": str(order_spec.get("orderSpecId") or order_spec.get("id") or ""),
                "metadata": {"experimentId": experiment_id},
            }
        )
        quote = ExecutionQuote.model_validate(
            {
                "symbol": intent.symbol,
                "last": price,
                "bid": self._coerce_float(signal.get("bid") or signal.get("bestBid") or signal.get("best_bid"), None),
                "ask": self._coerce_float(signal.get("ask") or signal.get("bestAsk") or signal.get("best_ask"), None),
            }
        )
        plan = build_exit_execution_plan(
            order_spec=order_spec,
            intent=intent,
            quote=quote,
            runtime_adapter="simulation",
        )
        action = plan.actions[0] if plan.actions else None
        return {
            "schemaVersion": plan.schema_version,
            "planId": plan.plan_id,
            "intentId": plan.intent_id,
            "orderSpecId": plan.order_spec_id,
            "runtimeAdapter": plan.runtime_adapter,
            "status": plan.status,
            "reason": plan.reason,
            "orderType": action.order_type if action is not None else None,
            "limitPrice": action.limit_price if action is not None else None,
            "targetStopPrice": plan.target_stop_price,
            "preExitPrice": plan.pre_exit_price,
            "triggerPrice": plan.trigger_price,
            "attempt": plan.attempt,
            "fallback": action.metadata.get("fallback_used") if action is not None else None,
            "trace": plan.trace,
            "actions": [item.model_dump(by_alias=True) for item in plan.actions],
        }

    async def _asset_level_estimate(
        self,
        run_id: str,
        signal: Mapping[str, Any],
        request: StudioSimulationRunCreateRequest,
        *,
        experiment_id: str,
        order_type: str,
        time_in_force: str,
        allow_live_orders: bool,
        order_mode: str,
        channel: str,
        max_slippage_ticks: float,
        reject_stale_quote_seconds: float,
        order_pricing: Mapping[str, Any],
        quantity: float,
        entry_price: float,
        mark_price: float,
        order_runner_plan: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._asset_simulation_service is None:
            raise RuntimeError("Asset-level SimulationService is required for order simulation.")
        side = str(signal.get("action") or signal.get("side") or "").upper()
        decision_trace_id = f"{run_id}:{experiment_id}:{self._timestamp_iso(signal.get('timestamp')) or 'unknown'}:{side}"
        payload = SimEstimateRequest(
            correlation_id=run_id,
            decision_trace_id=decision_trace_id,
            run_mode="sync",
            timeout_ms=250,
            budget={"source": "strategy_studio_simulation", "experimentId": experiment_id},
            model_versions={"assetExecution": "sim_service_current"},
            trade_candidate={
                "symbol": signal.get("symbol"),
                "strategy_id": request.workflow_id,
                "side": side,
                "quantity": quantity,
                "entry_price": entry_price,
                "mark_price": mark_price,
                "order_type": order_type,
                "time_in_force": time_in_force,
                "order_mode": order_mode,
                "channel": channel,
                "allow_live_orders": allow_live_orders,
                "max_slippage_ticks": max_slippage_ticks,
                "reject_stale_quote_seconds": reject_stale_quote_seconds,
                "limit_price": order_pricing.get("limitPrice"),
                "pricing_policy": order_pricing.get("entryMode"),
                "limit_formula": order_pricing.get("limitFormula"),
                "pricing_fallback": order_pricing.get("fallback"),
                "order_pricing": dict(order_pricing),
                "order_runner_plan": dict(order_runner_plan or {}),
                "signal_timestamp": signal.get("timestamp"),
            },
            payoff_spec={
                "horizon_s": 30,
                "commission_model": request.execution.commission_model,
                "fill_model": request.execution.fill_model,
                "slippage_ticks": request.execution.slippage_ticks,
                "max_slippage_ticks": max_slippage_ticks,
            },
        )
        try:
            result = await asyncio.wait_for(
                self._asset_simulation_service.estimate(payload),
                timeout=_ASSET_ESTIMATE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return {
                "model": "sim_service.estimate",
                "simRunId": None,
                "execPlanId": None,
                "status": "timeout",
                "cacheHit": False,
                "summary": {},
                "recommendations": {},
                "diagnostics": {
                    "source": "src.sim_service.service.SimulationService.estimate",
                    "decisionTraceId": decision_trace_id,
                    "signalTimestamp": signal.get("timestamp"),
                    "timeoutSeconds": _ASSET_ESTIMATE_TIMEOUT_SECONDS,
                    "reason": "asset_simulation_estimate_timeout",
                },
            }
        return {
            "model": "sim_service.estimate",
            "simRunId": result.sim_run_id,
            "execPlanId": result.exec_plan_id,
            "status": result.status,
            "cacheHit": result.cache_hit,
            "summary": dict(result.summary),
            "recommendations": dict(result.recommendations),
            "diagnostics": {
                **dict(result.diagnostics),
                "source": "src.sim_service.service.SimulationService.estimate",
                "decisionTraceId": decision_trace_id,
                "signalTimestamp": signal.get("timestamp"),
            },
        }

    def _broker_order_validation(
        self,
        order_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        *,
        quantity: float,
        order_type: str,
        time_in_force: str,
        channel: str,
        allow_live_orders: bool,
        order_pricing: Mapping[str, Any],
        reject_stale_quote_seconds: float,
    ) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        reasons: list[str] = []

        def check(name: str, decision: str, reason: str, metrics: Mapping[str, Any] | None = None) -> None:
            checks.append({"check": name, "decision": decision, "reason": reason, "metrics": dict(metrics or {})})
            if decision == "reject":
                reasons.append(reason)

        valid_order_types = {"MKT", "LMT", "STP", "STP LMT", "STOP", "STOP_LIMIT", "MARKET", "LIMIT"}
        check(
            "order_type",
            "allow" if order_type in valid_order_types else "reject",
            "order type is supported" if order_type in valid_order_types else f"unsupported order type {order_type}",
        )
        valid_tifs = {"DAY", "GTC", "IOC", "FOK", "GTD", "OPG"}
        check(
            "time_in_force",
            "allow" if time_in_force in valid_tifs else "reject",
            "time-in-force is supported" if time_in_force in valid_tifs else f"unsupported time-in-force {time_in_force}",
        )
        check(
            "quantity",
            "allow" if quantity > 0 else "reject",
            "quantity is positive" if quantity > 0 else "quantity must be positive",
            {"quantity": quantity},
        )
        live_channel = str(channel or "").strip().lower() in {"live", "broker", "ibkr"}
        check(
            "live_permission",
            "allow" if (not live_channel or allow_live_orders) else "reject",
            "live order permission passed" if (not live_channel or allow_live_orders) else "live channel requested while allowLiveOrders is false",
            {"channel": channel, "allowLiveOrders": allow_live_orders},
        )
        if order_type in {"LMT", "LIMIT", "STP LMT", "STOP_LIMIT"}:
            limit_price = self._coerce_optional_float(order_pricing.get("limitPrice"))
            check(
                "limit_price",
                "allow" if limit_price is not None and limit_price > 0 else "reject",
                "limit price is available" if limit_price is not None and limit_price > 0 else "limit order requires a positive limit price",
                {"limitPrice": limit_price},
            )
        routing = order_spec.get("routing") if isinstance(order_spec.get("routing"), Mapping) else {}
        route = str(routing.get("route") or order_spec.get("route") or "").strip()
        venue = str(routing.get("venue") or routing.get("exchange") or order_spec.get("venue") or "").strip()
        allowed_routes = self._string_set(routing.get("allowedRoutes") or routing.get("allowed_routes"))
        allowed_venues = self._string_set(routing.get("allowedVenues") or routing.get("allowedExchanges") or routing.get("allowed_venues"))
        if allowed_routes and route:
            check(
                "route_allowed",
                "allow" if route.lower() in allowed_routes else "reject",
                "route is allowed" if route.lower() in allowed_routes else f"route {route} is not allowed",
                {"route": route, "allowedRoutes": sorted(allowed_routes)},
            )
        if allowed_venues and venue:
            check(
                "venue_allowed",
                "allow" if venue.lower() in allowed_venues else "reject",
                "venue is allowed" if venue.lower() in allowed_venues else f"venue {venue} is not allowed",
                {"venue": venue, "allowedVenues": sorted(allowed_venues)},
            )
        freshness = self._quote_freshness_validation(signal, reject_stale_quote_seconds, order_spec)
        checks.append(freshness)
        if freshness["decision"] == "reject":
            reasons.append(str(freshness["reason"]))
        return {
            "decision": "reject" if reasons else "allow",
            "reason": "; ".join(reasons) if reasons else "broker simulation validation passed",
            "checks": checks,
            "routing": {"route": route or None, "venue": venue or None},
        }

    def _quote_freshness_validation(
        self,
        signal: Mapping[str, Any],
        reject_stale_quote_seconds: float,
        order_spec: Mapping[str, Any],
    ) -> dict[str, Any]:
        require_fresh_quote = self._coerce_bool(order_spec.get("requireFreshQuote"), False)
        if reject_stale_quote_seconds <= 0:
            return {
                "check": "quote_freshness",
                "decision": "not_configured",
                "reason": "quote freshness guard is not configured",
                "metrics": {"rejectIfStaleQuoteSeconds": reject_stale_quote_seconds},
            }
        result = evaluate_runtime_risk_rule(
            {
                "ruleId": "order.quote_freshness",
                "type": "stale_quote_reject",
                "params": {
                    "rejectIfStaleQuoteSeconds": reject_stale_quote_seconds,
                    "requireQuoteTimestamp": require_fresh_quote,
                },
            },
            scope="order",
            signal=signal,
        ) or {
            "decision": "not_evaluated",
            "reason": "quote freshness not evaluated",
            "metrics": {},
        }
        decision = str(result.get("decision") or "not_evaluated").strip().lower()
        metrics = dict(result.get("metrics") or {}) if isinstance(result.get("metrics"), Mapping) else {}
        metrics.setdefault("rejectIfStaleQuoteSeconds", reject_stale_quote_seconds)
        return {
            "check": "quote_freshness",
            "decision": "reject" if decision == "block" else decision,
            "reason": str(result.get("reason") or "quote freshness not evaluated"),
            "metrics": metrics,
        }

    def _attached_order_plan(
        self,
        order_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        *,
        quantity: float,
        entry_price: float,
    ) -> list[dict[str, Any]]:
        attached_config = order_spec.get("bracket") if isinstance(order_spec.get("bracket"), Mapping) else {}
        exit_targets = order_spec.get("exitTargets") if isinstance(order_spec.get("exitTargets"), Mapping) else {}
        stop_price = self._first_float_param(signal, "stopLoss", "stop_loss", "stopPrice", "stop_price")
        take_profit_values = self._float_list(signal.get("takeProfits") or signal.get("take_profit_targets"))
        direct_take_profit = self._first_float_param(signal, "takeProfit", "take_profit", "targetPrice", "target_price")
        if direct_take_profit is not None:
            take_profit_values.insert(0, direct_take_profit)
        side = str(signal.get("action") or signal.get("side") or "").upper()
        direction = 1.0 if side in {"BUY", "LONG"} else -1.0
        if stop_price is None:
            stop_cfg = attached_config.get("stopLoss") if isinstance(attached_config.get("stopLoss"), Mapping) else exit_targets.get("stopLoss") if isinstance(exit_targets.get("stopLoss"), Mapping) else {}
            stop_points = self._first_float_param(stop_cfg, "points", "stopLossPoints", "value")
            stop_price = entry_price - direction * stop_points if stop_points is not None and direction else None
        if not take_profit_values:
            tp_cfg = attached_config.get("takeProfit") if isinstance(attached_config.get("takeProfit"), Mapping) else exit_targets.get("takeProfit") if isinstance(exit_targets.get("takeProfit"), Mapping) else {}
            tp_points = self._first_float_param(tp_cfg, "points", "takeProfitPoints", "value")
            tp_rr = self._first_float_param(tp_cfg, "rr", "riskReward")
            if tp_points is None and tp_rr is not None and stop_price is not None:
                tp_points = abs(entry_price - stop_price) * tp_rr
            if tp_points is not None and direction:
                take_profit_values.append(entry_price + direction * tp_points)
        attached: list[dict[str, Any]] = []
        if stop_price is not None:
            attached.append(
                {
                    "role": "STOP_LOSS",
                    "orderType": "STP",
                    "triggerPrice": stop_price,
                    "quantity": quantity,
                    "state": "planned",
                    "source": "signal_or_order_spec",
                }
            )
        if take_profit_values:
            per_target_quantity = quantity / len(take_profit_values)
            for index, target_price in enumerate(take_profit_values, start=1):
                attached.append(
                    {
                        "role": "TAKE_PROFIT",
                        "orderType": "LMT",
                        "limitPrice": target_price,
                        "quantity": per_target_quantity,
                        "state": "planned",
                        "targetIndex": index,
                        "source": "signal_or_order_spec",
                    }
                )
        return attached

    @staticmethod
    def _order_lifecycle(
        state: str,
        *,
        broker_validation: Mapping[str, Any],
        asset_simulation: Mapping[str, Any] | None = None,
        signal: Mapping[str, Any] | None = None,
        order_type: str | None = None,
        order_pricing: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        fillability = StudioSimulationRunner._order_fillability(
            signal or {},
            order_type=order_type,
            order_pricing=order_pricing or {},
        )
        if state == "rejected":
            return {
                "state": "rejected",
                "terminal": True,
                "reason": broker_validation.get("reason"),
                "source": "broker_simulation_validation",
                "fillability": fillability,
            }
        if state == "submitted":
            return {
                "state": "submitted",
                "terminal": False,
                "reason": "submitted to asset-level execution estimator",
                "source": "asset_simulation",
                "fillability": fillability,
                "estimateStatus": asset_simulation.get("status") if isinstance(asset_simulation, Mapping) else None,
                "simRunId": asset_simulation.get("simRunId") if isinstance(asset_simulation, Mapping) else None,
                "execPlanId": asset_simulation.get("execPlanId") if isinstance(asset_simulation, Mapping) else None,
            }
        return {
            "state": "created",
            "terminal": False,
            "reason": "order candidate created from allowed strategy signal",
            "source": "order_spec_replay",
            "fillability": fillability,
        }

    @staticmethod
    def _order_fillability(
        signal: Mapping[str, Any],
        *,
        order_type: str | None,
        order_pricing: Mapping[str, Any],
    ) -> dict[str, Any]:
        normalized_order_type = str(order_type or "").strip().upper()
        side = str(signal.get("action") or signal.get("side") or "").strip().upper()
        bid = StudioSimulationRunner._coerce_optional_float(signal.get("bid") or signal.get("bestBid") or signal.get("best_bid"))
        ask = StudioSimulationRunner._coerce_optional_float(signal.get("ask") or signal.get("bestAsk") or signal.get("best_ask"))
        limit_price = StudioSimulationRunner._coerce_optional_float(order_pricing.get("limitPrice"))
        if normalized_order_type in {"MKT", "MARKET"}:
            return {
                "status": "market_order",
                "reason": "market order is treated as immediately executable by the asset execution estimator",
                "observedQuote": {"bid": bid, "ask": ask},
            }
        if normalized_order_type not in {"LMT", "LIMIT", "STP LMT", "STOP_LIMIT"}:
            return {
                "status": "not_evaluated",
                "reason": "fillability requires market or limit-style order type",
                "observedQuote": {"bid": bid, "ask": ask},
            }
        if limit_price is None:
            return {
                "status": "not_evaluated",
                "reason": "limit fillability requires a limit price",
                "observedQuote": {"bid": bid, "ask": ask},
            }
        if bid is None or ask is None:
            return {
                "status": "not_evaluated",
                "reason": "limit fillability requires bid/ask quote inputs in replay signal",
                "limitPrice": limit_price,
                "observedQuote": {"bid": bid, "ask": ask},
            }
        marketable = (side in {"BUY", "LONG"} and limit_price >= ask) or (side in {"SELL", "SHORT"} and limit_price <= bid)
        return {
            "status": "marketable_at_signal" if marketable else "working_not_marketable_at_signal",
            "reason": "limit price crosses the replay quote" if marketable else "limit price does not cross the replay quote",
            "limitPrice": limit_price,
            "observedQuote": {"bid": bid, "ask": ask},
        }

    @staticmethod
    def _float_list(value: Any) -> list[float]:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            result: list[float] = []
            for item in value:
                with contextlib.suppress(TypeError, ValueError):
                    result.append(float(item))
            return result
        if value is None:
            return []
        with contextlib.suppress(TypeError, ValueError):
            return [float(value)]
        return []

    @staticmethod
    def _order_metrics(order_events: list[dict[str, Any]], request: StudioSimulationRunCreateRequest) -> dict[str, Any]:
        window_seconds = max((request.end_time - request.start_time).total_seconds(), 0.0)
        window_days = max(window_seconds / 86400.0, 1.0 / 86400.0)
        annualized_orders = (len(order_events) / window_days) * _CALENDAR_DAYS_PER_YEAR
        avg_orders_per_day = annualized_orders / _TRADING_DAYS_PER_YEAR
        summaries = [
            event.get("assetSimulation", {}).get("summary", {})
            for event in order_events
            if isinstance(event.get("assetSimulation"), Mapping)
            and str(event.get("assetSimulation", {}).get("status") or "") != "timeout"
        ]
        rejected = [
            event
            for event in order_events
            if str(event.get("status") or "").startswith("rejected")
        ]
        timed_out = [event for event in order_events if str(event.get("status") or "") == "asset_simulation_timeout"]
        if not summaries:
            return {
                "orderEvents": len(order_events),
                "windowDays": round(window_days, 2),
                "annualizedOrders": round(annualized_orders, 4),
                "avgOrdersPerDay": round(avg_orders_per_day, 4),
                "simulatedOrderEvents": 0,
                "rejectedOrderEvents": len(rejected),
                "assetSimulationTimeouts": len(timed_out),
                "avgExpectedSlippage": 0.0,
                "avgFillProbability": 0.0,
                "avgPLoss": 0.0,
            }
        return {
            "orderEvents": len(order_events),
            "windowDays": round(window_days, 2),
            "annualizedOrders": round(annualized_orders, 4),
            "avgOrdersPerDay": round(avg_orders_per_day, 4),
            "simulatedOrderEvents": len(summaries),
            "rejectedOrderEvents": len(rejected),
            "assetSimulationTimeouts": len(timed_out),
            "avgExpectedSlippage": round(sum(float(item.get("expected_slippage") or 0.0) for item in summaries) / len(summaries), 4),
            "avgFillProbability": round(sum(float(item.get("fill_prob_30s") or 0.0) for item in summaries) / len(summaries), 4),
            "avgPLoss": round(sum(float(item.get("p_loss") or 0.0) for item in summaries) / len(summaries), 4),
        }

    @staticmethod
    def _trade_metrics(trade_events: list[dict[str, Any]], request: StudioSimulationRunCreateRequest) -> dict[str, Any]:
        closed = [event for event in trade_events if event.get("pnl") is not None]
        if not closed:
            return {
                "status": "no_closed_trades",
                "source": "simulation_trade_ledger",
                "pricingModel": "bar_close_exit_ledger",
                "closedTrades": 0,
                "totalPnl": 0.0,
                "grossPnl": 0.0,
                "commission": 0.0,
                "winRate": 0.0,
                "profitFactor": None,
                "expectancy": 0.0,
                "avgPnl": 0.0,
                "maxDrawdown": 0.0,
                "maxDrawdownPct": 0.0,
                "tradesPerDay": 0.0,
                "tradesPerYear": 0.0,
                "avgHoldingBars": 0.0,
                "avgHoldingSeconds": 0.0,
                "exitReasonCounts": {},
            }
        pnls = [float(event.get("pnl") or 0.0) for event in closed]
        gross_pnls = [float(event.get("grossPnl") or 0.0) for event in closed]
        commissions = [float(event.get("commission") or 0.0) for event in closed]
        wins = [pnl for pnl in pnls if pnl > 0]
        losses = [pnl for pnl in pnls if pnl < 0]
        reason_counts: Counter[str] = Counter(str(event.get("exitReason") or "unknown") for event in closed)
        initial_cash = float(request.execution.initial_cash or 0.0)
        equity = initial_cash
        peak = initial_cash
        max_drawdown = 0.0
        for pnl in pnls:
            equity += pnl
            peak = max(peak, equity)
            max_drawdown = max(max_drawdown, peak - equity)
        window_seconds = max((request.end_time - request.start_time).total_seconds(), 0.0)
        window_days = max(window_seconds / 86400.0, 1.0 / 86400.0)
        total_pnl = sum(pnls)
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = None if gross_loss == 0 else round(gross_profit / gross_loss, 6)
        return {
            "status": "completed",
            "source": "simulation_trade_ledger",
            "pricingModel": "bar_close_exit_ledger",
            "closedTrades": len(closed),
            "totalPnl": round(total_pnl, 6),
            "grossPnl": round(sum(gross_pnls), 6),
            "commission": round(sum(commissions), 6),
            "winRate": round(len(wins) / len(closed), 6),
            "profitFactor": profit_factor,
            "expectancy": round(total_pnl / len(closed), 6),
            "avgPnl": round(total_pnl / len(closed), 6),
            "maxDrawdown": round(max_drawdown, 6),
            "maxDrawdownPct": round(max_drawdown / initial_cash, 6) if initial_cash > 0 else None,
            "tradesPerDay": round(len(closed) / window_days, 6),
            "tradesPerYear": round((len(closed) / window_days) * 252.0, 6),
            "avgHoldingBars": round(sum(float(event.get("holdingBars") or 0.0) for event in closed) / len(closed), 6),
            "avgHoldingSeconds": round(sum(float(event.get("holdingSeconds") or 0.0) for event in closed) / len(closed), 6),
            "exitReasonCounts": dict(reason_counts),
            "eeExitTrades": sum(count for reason, count in reason_counts.items() if reason not in {"opposite_signal", "end_of_window"}),
            "oppositeSignalExitTrades": reason_counts.get("opposite_signal", 0),
            "endWindowExitTrades": reason_counts.get("end_of_window", 0),
        }

    @classmethod
    def _simulation_round_trip_commission(
        cls,
        commission_model: str,
        symbol: str,
        quantity: float,
        *,
        entry_price: float | None = None,
        exit_price: float | None = None,
    ) -> float:
        if quantity <= 0:
            return 0.0
        model = str(commission_model or "none").strip().lower()
        if model in {"", "none", "zero", "no_commission"}:
            return 0.0
        if model.startswith("fixed:"):
            with contextlib.suppress(TypeError, ValueError):
                return abs(quantity) * max(float(model.split(":", 1)[1]), 0.0) * 2.0
            return 0.0
        root = "".join(ch for ch in str(symbol or "").upper() if ch.isalpha())
        if model in {"ibkr_default", "ibkr", "interactive_brokers"}:
            if cls._default_point_value(symbol) is not None:
                return abs(quantity) * (0.62 if root in {"MES", "MNQ", "MYM", "M2K"} else 0.85) * 2.0
            per_share = 0.005
            return cls._stock_round_trip_commission(quantity, per_share, entry_price, exit_price)
        return 0.0

    @staticmethod
    def _stock_round_trip_commission(
        quantity: float,
        per_share: float,
        entry_price: float | None,
        exit_price: float | None,
    ) -> float:
        def one_side(fill_price: float | None) -> float:
            commission = max(abs(quantity) * per_share, 1.0)
            if fill_price is None or fill_price <= 0:
                return commission
            return min(commission, abs(quantity) * fill_price * 0.01)

        return one_side(entry_price) + one_side(exit_price)

    @staticmethod
    def _risk_metrics(risk_events: list[dict[str, Any]]) -> dict[str, Any]:
        evaluated = [event for event in risk_events if event.get("decision") != "not_evaluated"]
        blocked = [event for event in evaluated if str(event.get("decision")).lower() == "block"]
        degraded = [event for event in evaluated if str(event.get("decision")).lower() == "degrade"]
        allowed = [event for event in evaluated if str(event.get("decision")).lower() in {"allow", "allowed"}]
        return {
            "riskEvents": len(risk_events),
            "evaluatedEvents": len(evaluated),
            "allowed": len(allowed),
            "degraded": len(degraded),
            "blocked": len(blocked),
            "coverage": round(len(evaluated) / max(len(risk_events), 1), 4),
        }

    def _evaluate_risk_spec_for_signal(
        self,
        risk_spec: Mapping[str, Any],
        *,
        signal: Mapping[str, Any],
        request: StudioSimulationRunCreateRequest,
        trade_count_by_day: Mapping[str, int],
        last_order_by_key: Mapping[str, datetime],
        positions_by_symbol: Mapping[str, float],
    ) -> dict[str, Any]:
        if risk_spec.get("enabled") is False:
            return {
                "decision": "block",
                "reasons": ["runtimeSpecs.riskSpec is disabled."],
                "ruleResults": [
                    {
                        "ruleId": str(risk_spec.get("riskSpecId") or "risk.spec.disabled"),
                        "type": "risk_spec_enabled",
                        "decision": "block",
                        "reason": "runtimeSpecs.riskSpec is disabled.",
                    }
                ],
            }
        rules = risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
        rule_results: list[dict[str, Any]] = []
        reasons: list[str] = []
        degrade_reasons: list[str] = []
        adjustments: dict[str, Any] = {}
        unsupported: list[str] = []
        for scope in ("preEntry", "order", "position", "account"):
            scope_rules = rules.get(scope)
            if not isinstance(scope_rules, Sequence) or isinstance(scope_rules, (str, bytes)):
                continue
            for rule in scope_rules:
                if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                    continue
                result = self._evaluate_risk_rule(
                    rule,
                    scope=scope,
                    signal=signal,
                    request=request,
                    trade_count_by_day=trade_count_by_day,
                    last_order_by_key=last_order_by_key,
                    positions_by_symbol=positions_by_symbol,
                )
                if result is None:
                    unsupported.append(str(rule.get("ruleId") or rule.get("rule_id") or rule.get("type") or "risk.rule"))
                    continue
                rule_results.append(result)
                if result.get("decision") == "block":
                    reasons.append(str(result.get("reason") or result.get("message") or result.get("ruleId") or "risk rule blocked"))
                elif result.get("decision") == "degrade":
                    degrade_reasons.append(str(result.get("reason") or result.get("message") or result.get("ruleId") or "risk rule degraded"))
                    adjustment = result.get("adjustment")
                    if isinstance(adjustment, Mapping):
                        adjustments.update(adjustment)
        fallback = risk_spec.get("fallbackPolicy") if isinstance(risk_spec.get("fallbackPolicy"), Mapping) else {}
        if unsupported and str(fallback.get("whenRuleUnsupported") or "") == "reject_spec":
            reason = f"unsupported strategy risk rules: {', '.join(unsupported)}"
            rule_results.append(
                {
                    "ruleId": "risk.spec.unsupported_rule",
                    "type": "unsupported_rule",
                    "decision": "block",
                    "reason": reason,
                    "unsupportedRules": unsupported,
                }
            )
            reasons.append(reason)
        return {
            "decision": "block" if reasons else "degrade" if degrade_reasons else "allow",
            "reasons": reasons or degrade_reasons,
            "ruleResults": rule_results,
            "adjustments": adjustments,
        }

    def _evaluate_risk_rule(
        self,
        rule: Mapping[str, Any],
        *,
        scope: str,
        signal: Mapping[str, Any],
        request: StudioSimulationRunCreateRequest,
        trade_count_by_day: Mapping[str, int],
        last_order_by_key: Mapping[str, datetime],
        positions_by_symbol: Mapping[str, float],
    ) -> dict[str, Any] | None:
        rule_type = str(rule.get("type") or rule.get("ruleType") or rule.get("rule_id") or rule.get("ruleId") or "").strip()
        rule_id = str(rule.get("ruleId") or rule.get("rule_id") or rule_type or f"risk.{scope}.rule").strip()
        shared_result = evaluate_runtime_risk_rule(
            rule,
            scope=scope,
            signal=signal,
            default_quantity=float(getattr(request.execution, "default_quantity", 1.0) or 1.0),
            symbols=request.symbols,
            trade_count_by_day=trade_count_by_day,
            last_order_by_key=last_order_by_key,
            positions_by_symbol=positions_by_symbol,
            point_value_resolver=self._default_point_value,
        )
        if shared_result is not None:
            return shared_result
        if scope == "preEntry" and rule_type == "trend_alignment_gate":
            return {
                "ruleId": rule_id,
                "type": rule_type,
                "scope": scope,
                "decision": "not_evaluated",
                "reason": f"{rule_type} not evaluated: required historical context is not present in replay signal payload",
            }
        return None

    def _record_risk_allowed_signal(
        self,
        signal: Mapping[str, Any],
        *,
        request: StudioSimulationRunCreateRequest,
        last_order_by_key: dict[str, datetime],
        positions_by_symbol: dict[str, float],
        adjusted_quantity: float | None,
    ) -> None:
        timestamp = self._parse_dt(signal.get("timestamp"))
        symbol = str(signal.get("symbol") or request.symbols[0]).strip().upper()
        side = str(signal.get("action") or signal.get("side") or "").strip().upper()
        if timestamp is not None and symbol and side:
            last_order_by_key[f"{symbol}|{side}"] = timestamp
            last_order_by_key[symbol] = timestamp
        quantity = abs(adjusted_quantity if adjusted_quantity is not None else self._risk_order_quantity(signal, request))
        if not symbol or quantity <= 0:
            return
        signed = quantity if side in {"BUY", "LONG"} else -quantity if side in {"SELL", "SHORT"} else 0.0
        if signed:
            positions_by_symbol[symbol] = positions_by_symbol.get(symbol, 0.0) + signed

    @staticmethod
    def _risk_order_quantity(signal: Mapping[str, Any], request: StudioSimulationRunCreateRequest) -> float:
        return order_quantity(signal, default_quantity=float(request.execution.default_quantity or 1.0))

    @staticmethod
    def _first_float_param(params: Mapping[str, Any], *keys: str) -> float | None:
        for key in keys:
            value = params.get(key)
            if value is None:
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
        return None

    @staticmethod
    def _string_set(value: Any) -> set[str]:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return {str(item).strip().lower() for item in value if str(item).strip()}
        if isinstance(value, str):
            return {item.strip().lower() for item in value.split(",") if item.strip()}
        return set()

    @staticmethod
    def _default_point_value(symbol: str) -> float | None:
        root = "".join(ch for ch in str(symbol or "").upper() if ch.isalpha())
        return {
            "MNQ": 2.0,
            "NQ": 20.0,
            "MES": 5.0,
            "ES": 50.0,
            "M2K": 5.0,
            "RTY": 50.0,
            "MYM": 0.5,
            "YM": 5.0,
        }.get(root)

    @staticmethod
    def _optimization_objective(request: StudioSimulationRunCreateRequest) -> str:
        value = str(getattr(request, "optimization_objective", "") or "").strip()
        return value or "balanced_activity"

    def _selection_policy(self, request: StudioSimulationRunCreateRequest) -> str:
        objective = self._optimization_objective(request)
        if objective == "increase_trade_count":
            return "increase_trade_count_first"
        if objective == "decrease_trade_count":
            return "decrease_trade_count_first"
        if objective == "optimize_ee_rules":
            return "exit_engine_quality_first"
        if objective == "optimize_risk_rules":
            return "risk_policy_quality_first"
        if objective == "optimize_order_rules":
            return "order_execution_quality_first"
        return "comparable_sample_first"

    def _objective_description(self, request: StudioSimulationRunCreateRequest) -> str:
        objective = self._optimization_objective(request)
        return {
            "increase_trade_count": "increase executable trade activity while preserving risk and closed-trade diagnostics",
            "decrease_trade_count": "reduce excessive executable trade activity without collapsing the replay sample",
            "optimize_ee_rules": "optimize Exit Engine rule behavior and holding-time outcomes",
            "optimize_risk_rules": "optimize Risk Policy gates and pass/block diagnostics",
            "optimize_order_rules": "optimize Order Spec execution assumptions and fill-quality diagnostics",
        }.get(objective, "maximize risk-adjusted order/exit performance while preserving backtest-like trade activity")

    def _select_best_comparison_for_objective(
        self,
        comparison_items: Sequence[Mapping[str, Any]],
        *,
        baseline_avg: float,
        target: float,
        objective: str,
    ) -> Mapping[str, Any] | None:
        comparable = [dict(item) for item in comparison_items if bool(item.get("comparable", True))]
        items = comparable or [dict(item) for item in comparison_items]
        if not items:
            return None
        if objective == "increase_trade_count":
            higher = [
                item
                for item in items
                if self._coerce_float(item.get("avgOrdersPerDay"), 0.0) > baseline_avg
            ]
            if not higher:
                return None
            return max(
                higher,
                key=lambda item: (
                    self._coerce_float(item.get("avgOrdersPerDay"), 0.0),
                    self._coerce_float(item.get("totalPnl"), 0.0),
                ),
            )
        if objective == "decrease_trade_count":
            lower = [
                item
                for item in items
                if self._coerce_float(item.get("avgOrdersPerDay"), 0.0) < baseline_avg
            ]
            if not lower:
                return None
            return min(
                lower,
                key=lambda item: (
                    self._coerce_float(item.get("avgOrdersPerDay"), 0.0),
                    -self._coerce_float(item.get("totalPnl"), 0.0),
                ),
            )
        return min(
            items,
            key=lambda item: abs(self._coerce_float(item.get("avgOrdersPerDay"), 0.0) - target),
        )

    def _parameter_candidates(
        self,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
        *,
        baseline: _ExperimentResult | None = None,
    ) -> list[Mapping[str, Any]]:
        sweep = request.template.parameter_sweep if isinstance(request.template.parameter_sweep, Mapping) else {}
        raw = sweep.get("candidates")
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            explicit = [dict(item) for item in raw if isinstance(item, Mapping)]
            if explicit:
                return explicit
        if sweep.get("enabled") is False:
            return []
        objective = self._candidate_generation_objective(request, baseline)
        return self._system_generated_candidates(workflow, objective=objective)

    def _candidate_generation_objective(
        self,
        request: StudioSimulationRunCreateRequest,
        baseline: _ExperimentResult | None,
    ) -> str:
        requested = self._optimization_objective(request)
        if requested not in {"balanced_activity", "increase_trade_count", "decrease_trade_count"}:
            return requested
        if baseline is None:
            return requested
        target = self._coerce_optional_float(baseline.signal_metrics.get("targetSignalsPerDay"))
        avg = self._coerce_optional_float(baseline.signal_metrics.get("avgSignalsPerDay"))
        comparable = bool(baseline.signal_metrics.get("targetSignalsComparable", True))
        if not comparable or target is None or avg is None or target <= 0:
            return requested
        tolerance = max(target * 0.05, 0.05)
        if avg < target - tolerance:
            return "increase_trade_count"
        if avg > target + tolerance:
            return "decrease_trade_count"
        return "balanced_activity"

    def _suggested_next_sweep_candidates(
        self,
        request: StudioSimulationRunCreateRequest,
        workflow: Any,
        *,
        report: StudioSimulationReportResponse | None = None,
        metrics: Mapping[str, Any] | None = None,
        comparisons: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[Mapping[str, Any]]:
        if report is not None:
            signal_diagnostics = report.signal_diagnostics if isinstance(report.signal_diagnostics, Mapping) else {}
            if metrics is None:
                metrics = signal_diagnostics.get("metrics") if isinstance(signal_diagnostics.get("metrics"), Mapping) else {}
            if comparisons is None:
                raw = signal_diagnostics.get("candidateComparisons")
                comparisons = [dict(item) for item in raw if isinstance(item, Mapping)] if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else []
        metrics = dict(metrics or {})
        comparisons = [dict(item) for item in comparisons or [] if isinstance(item, Mapping)]
        sweep = request.template.parameter_sweep if isinstance(request.template.parameter_sweep, Mapping) else {}
        objective = self._optimization_objective(request)
        raw_request_candidates = sweep.get("candidates")
        request_candidates = [
            dict(item)
            for item in raw_request_candidates
            if isinstance(item, Mapping)
        ] if isinstance(raw_request_candidates, Sequence) and not isinstance(raw_request_candidates, (str, bytes)) else []
        request_candidates_by_id = {
            str(item.get("id") or "").strip(): item
            for item in request_candidates
            if str(item.get("id") or "").strip()
        }
        tested_candidate_ids = set(request_candidates_by_id)
        tested_candidate_ids.update(
            str(item.get("experimentId") or "").strip()
            for item in comparisons
            if str(item.get("experimentId") or "").strip()
        )
        tested_candidate_fingerprints = {
            self._candidate_override_fingerprint(item)
            for item in request_candidates
        }
        tested_candidate_fingerprints.discard("")
        previous_degenerate_strict_score = any(
            "strict" in str(item.get("experimentId") or "").lower()
            and not bool(item.get("comparable", False))
            for item in comparisons
        )

        candidates: list[Mapping[str, Any]] = []
        signal_node = self._find_node(workflow, "decision.signal_rule_engine")
        signal_node_id = self._node_id(signal_node)
        signal_config = dict(getattr(signal_node, "config", {}) or {}) if signal_node is not None else {}
        strategy_type = str(signal_config.get("strategyType") or "").strip().lower()
        trendtracker_like = strategy_type in TRENDTRACKER_SIGNAL_STRATEGY_TYPES

        if signal_node_id and trendtracker_like:
            signal_rules = signal_config.get("signalRules") if isinstance(signal_config.get("signalRules"), Mapping) else {}
            buy_rule = dict(signal_rules.get("BUY") or {}) if isinstance(signal_rules, Mapping) else {}
            sell_rule = dict(signal_rules.get("SELL") or {}) if isinstance(signal_rules, Mapping) else {}
            buy_conditions = [item for item in buy_rule.get("conditions", []) if str(item).strip()] if isinstance(buy_rule.get("conditions"), Sequence) and not isinstance(buy_rule.get("conditions"), (str, bytes)) else []
            sell_conditions = [item for item in sell_rule.get("conditions", []) if str(item).strip()] if isinstance(sell_rule.get("conditions"), Sequence) and not isinstance(sell_rule.get("conditions"), (str, bytes)) else []
            buy_min = max(self._coerce_positive_int(buy_rule.get("minScore"), 4), 1)
            sell_min = max(self._coerce_positive_int(sell_rule.get("minScore"), 5), 1)
            if objective == "increase_trade_count" and (buy_min > 1 or sell_min > 1):
                candidates.append(
                    {
                        "id": "suggested_signal_score_minus_1",
                        "description": "Suggested activity sweep: lower signal-rule score by one point.",
                        "generatedBy": "simulation_runner.suggested_next_sweep",
                        "rationale": "Selected because the simulation objective is to increase executable trade activity.",
                        "nodeOverrides": {
                            signal_node_id: {
                                "signalRules": {
                                    "BUY": {"minScore": max(buy_min - 1, 1)},
                                    "SELL": {"minScore": max(sell_min - 1, 1)},
                                }
                            }
                        },
                    }
                )
            elif not previous_degenerate_strict_score and buy_min < len(buy_conditions) and sell_min < len(sell_conditions):
                candidates.append(
                    {
                        "id": "suggested_signal_score_plus_1",
                        "description": "Suggested comparable sweep: require one additional signal-rule point.",
                        "generatedBy": "simulation_runner.suggested_next_sweep",
                        "rationale": "Only included when previous strict-score candidates have not already collapsed the sample.",
                        "nodeOverrides": {
                            signal_node_id: {
                                "signalRules": {
                                    "BUY": {"minScore": buy_min + 1},
                                    "SELL": {"minScore": sell_min + 1},
                                }
                            }
                        },
                    }
                )
            current_min_bars = max(self._coerce_positive_int(signal_config.get("minBarsConfirm"), 1), 1)
            current_slope_lookback = max(self._coerce_positive_int(signal_config.get("slopeLookback"), 4), 1)
            current_hyst = self._coerce_float(signal_config.get("trendHystPct"), 2.0)
            current_strong_slope = self._coerce_float(signal_config.get("strongSlopePct"), 10.0)
            if objective == "increase_trade_count":
                candidates.extend(
                    [
                        {
                            "id": "suggested_faster_trend_confirmation",
                            "description": "Suggested activity sweep: allow faster trend confirmation before emitting BUY/SELL signals.",
                            "generatedBy": "simulation_runner.suggested_next_sweep",
                            "rationale": "Tests whether spec-v2 gating became too conservative after normalization.",
                            "nodeOverrides": {
                                signal_node_id: {
                                    "minBarsConfirm": max(current_min_bars - 1, 1),
                                    "slopeLookback": max(current_slope_lookback - 1, 1),
                                    "trendHystPct": max(current_hyst - 0.5, 0.0),
                                }
                            },
                        },
                        {
                            "id": "suggested_weaker_slope_state",
                            "description": "Suggested activity sweep: lower strong-slope threshold for state transitions.",
                            "generatedBy": "simulation_runner.suggested_next_sweep",
                            "rationale": "Targets low signal volume by testing a less restrictive slope state.",
                            "nodeOverrides": {
                                signal_node_id: {
                                    "strongSlopePct": max(current_strong_slope - 2.5, 0.0),
                                }
                            },
                        },
                    ]
                )
            else:
                candidates.extend(
                    [
                        {
                            "id": "suggested_trend_persistence_confirmation",
                            "description": "Suggested structural sweep: require more trend persistence before emitting BUY/SELL signals.",
                            "generatedBy": "simulation_runner.suggested_next_sweep",
                            "rationale": "Targets alternating direction at the signal source instead of mechanically moving HMA or downstream ADX thresholds.",
                            "nodeOverrides": {
                                signal_node_id: {
                                    "minBarsConfirm": current_min_bars + 1,
                                    "slopeLookback": current_slope_lookback + 2,
                                    "trendHystPct": current_hyst + 1.0,
                                }
                            },
                        },
                        {
                            "id": "suggested_stronger_slope_state",
                            "description": "Suggested structural sweep: require stronger slope state before signal emission.",
                            "generatedBy": "simulation_runner.suggested_next_sweep",
                            "rationale": "Tests whether signal churn is caused by weak slope transitions while preserving a comparable replay sample.",
                            "nodeOverrides": {
                                signal_node_id: {
                                    "minBarsConfirm": current_min_bars + 2,
                                    "strongSlopePct": current_strong_slope + 5.0,
                                }
                            },
                        },
                    ]
                )

        risk_node = self._find_node(workflow, "risk.trend_guardrails")
        risk_node_id = self._node_id(risk_node)
        risk_config = dict(getattr(risk_node, "config", {}) or {}) if risk_node is not None else {}
        if objective != "increase_trade_count" and risk_node_id and not bool(risk_config.get("requireMtfAlignment", False)):
            candidates.append(
                {
                    "id": "suggested_require_mtf_alignment",
                    "description": "Suggested comparable sweep: require configured multi-timeframe trend alignment.",
                    "generatedBy": "simulation_runner.suggested_next_sweep",
                    "rationale": "Tests whether missing higher-timeframe confirmation is a strategy-quality issue rather than a downstream Risk-only throttle.",
                    "nodeOverrides": {risk_node_id: {"requireMtfAlignment": True}},
                }
            )
        if objective != "increase_trade_count" and risk_node_id and not bool(risk_config.get("blockOnMissingHtf", False)):
            candidates.append(
                {
                    "id": "suggested_block_missing_htf_context",
                    "description": "Suggested structural sweep: block entries when configured higher-timeframe context is missing.",
                    "generatedBy": "simulation_runner.suggested_next_sweep",
                    "rationale": "Separates true trend-context availability from downstream order and runtime risk behavior.",
                    "nodeOverrides": {risk_node_id: {"blockOnMissingHtf": True}},
                }
            )

        runtime_candidates = [
            dict(item)
            for item in self._system_generated_runtime_spec_candidates(workflow, objective=objective)
            if isinstance(item, Mapping)
        ]
        for candidate in runtime_candidates:
            candidate["id"] = f"suggested_{candidate.get('id')}"
            candidate["generatedBy"] = "simulation_runner.suggested_next_sweep"
            candidate.setdefault("rationale", "RuntimeSpec sensitivity candidate retained as execution/risk context, not as the primary signal-quality fix.")
            candidates.append(candidate)

        deduped: list[Mapping[str, Any]] = []
        seen: set[str] = set()
        seen_fingerprints: set[str] = set()
        for candidate in candidates:
            candidate_id = str(candidate.get("id") or "").strip()
            fingerprint = self._candidate_override_fingerprint(candidate)
            if (
                not candidate_id
                or candidate_id in seen
                or candidate_id in tested_candidate_ids
                or bool(fingerprint and fingerprint in tested_candidate_fingerprints)
                or bool(fingerprint and fingerprint in seen_fingerprints)
            ):
                continue
            seen.add(candidate_id)
            if fingerprint:
                seen_fingerprints.add(fingerprint)
            deduped.append(candidate)
        return deduped[:10]

    @staticmethod
    def _candidate_override_fingerprint(candidate: Mapping[str, Any]) -> str:
        overrides = candidate.get("nodeOverrides")
        if not isinstance(overrides, Mapping):
            return ""
        return json.dumps(overrides, sort_keys=True, separators=(",", ":"), default=str)

    def _best_comparable_hma_candidate(
        self,
        *,
        request_candidates_by_id: Mapping[str, Mapping[str, Any]],
        comparisons: Sequence[Mapping[str, Any]],
        target_signals_per_day: float | None,
    ) -> tuple[int, float | None, float | None] | None:
        best: tuple[float, int, float | None, float | None] | None = None
        for item in comparisons:
            if not bool(item.get("comparable", False)):
                continue
            experiment_id = str(item.get("experimentId") or "").strip()
            candidate = request_candidates_by_id.get(experiment_id)
            if not candidate:
                continue
            overrides = candidate.get("nodeOverrides")
            if not isinstance(overrides, Mapping):
                continue
            hma_len: int | None = None
            for node_override in overrides.values():
                if isinstance(node_override, Mapping) and node_override.get("hmaLen") is not None:
                    hma_len = self._coerce_positive_int(node_override.get("hmaLen"), 0)
                    break
            if not hma_len:
                continue
            avg = self._coerce_optional_float(item.get("avgSignalsPerDay"))
            if avg is None:
                continue
            score = abs(avg - target_signals_per_day) if target_signals_per_day is not None else avg
            if best is None or score < best[0]:
                best = (score, hma_len, avg, target_signals_per_day)
        if best is None:
            return None
        _, hma_len, avg, target = best
        return hma_len, avg, target

    @staticmethod
    def _assert_suggested_sweep_preserves_run_parameters(
        original: StudioSimulationRunCreateRequest,
        suggested: StudioSimulationRunCreateRequest,
    ) -> None:
        original_payload = original.model_dump(mode="json", by_alias=True)
        suggested_payload = suggested.model_dump(mode="json", by_alias=True)
        original_template = original_payload.get("template") if isinstance(original_payload.get("template"), dict) else {}
        suggested_template = suggested_payload.get("template") if isinstance(suggested_payload.get("template"), dict) else {}
        original_template.pop("parameterSweep", None)
        suggested_template.pop("parameterSweep", None)
        if original_payload != suggested_payload:
            changed_keys = [
                key
                for key in sorted(set(original_payload) | set(suggested_payload))
                if original_payload.get(key) != suggested_payload.get(key)
            ]
            raise ValueError(
                "Suggested sweep rerun must preserve the original simulation run parameters; "
                f"unexpected changes: {', '.join(changed_keys)}"
            )

    def _system_generated_candidates(self, workflow: Any, *, objective: str = "balanced_activity") -> list[Mapping[str, Any]]:
        signal_node = self._find_node(workflow, "decision.signal_rule_engine")
        if signal_node is None:
            return []
        signal_node_id = str(getattr(signal_node, "node_id", "") or getattr(signal_node, "nodeId", "") or "")
        signal_config = dict(getattr(signal_node, "config", {}) or {})
        strategy_type = str(signal_config.get("strategyType") or "").strip().lower()
        if strategy_type not in TRENDTRACKER_SIGNAL_STRATEGY_TYPES:
            return []
        risk_node = self._find_node(workflow, "risk.trend_guardrails")
        risk_node_id = str(getattr(risk_node, "node_id", "") or getattr(risk_node, "nodeId", "") or "") if risk_node is not None else ""
        signal_rules = signal_config.get("signalRules") if isinstance(signal_config.get("signalRules"), Mapping) else {}
        buy_rule = dict(signal_rules.get("BUY") or {}) if isinstance(signal_rules, Mapping) else {}
        sell_rule = dict(signal_rules.get("SELL") or {}) if isinstance(signal_rules, Mapping) else {}
        buy_min = max(self._coerce_positive_int(buy_rule.get("minScore"), 4), 1)
        sell_min = max(self._coerce_positive_int(sell_rule.get("minScore"), 5), 1)
        risk_config = dict(getattr(risk_node, "config", {}) or {}) if risk_node is not None else {}
        min_adx = self._coerce_float(risk_config.get("minAdx"), 20.0)
        candidates: list[Mapping[str, Any]] = []
        buy_conditions = [item for item in buy_rule.get("conditions", []) if str(item).strip()] if isinstance(buy_rule.get("conditions"), Sequence) and not isinstance(buy_rule.get("conditions"), (str, bytes)) else []
        sell_conditions = [item for item in sell_rule.get("conditions", []) if str(item).strip()] if isinstance(sell_rule.get("conditions"), Sequence) and not isinstance(sell_rule.get("conditions"), (str, bytes)) else []
        can_tighten_score = buy_min < len(buy_conditions) and sell_min < len(sell_conditions)
        if signal_node_id and objective == "increase_trade_count" and (buy_min > 1 or sell_min > 1):
            candidates.append(
                {
                    "id": "system_looser_signal_score",
                    "description": "System-generated: lower TrendTracker rule score by one point to test whether spec-v2 gating is too conservative.",
                    "generatedBy": "simulation_runner",
                    "nodeOverrides": {
                        signal_node_id: {
                            "signalRules": {
                                "BUY": {"minScore": max(buy_min - 1, 1)},
                                "SELL": {"minScore": max(sell_min - 1, 1)},
                            }
                        }
                    },
                }
            )
        elif signal_node_id and can_tighten_score:
            strict_signal_override = {
                "signalRules": {
                    "BUY": {"minScore": buy_min + 1},
                    "SELL": {"minScore": sell_min + 1},
                }
            }
            candidates.append(
                {
                    "id": "system_stricter_signal_score",
                    "description": "System-generated: require one additional TrendTracker rule point before emitting BUY/SELL signals.",
                    "generatedBy": "simulation_runner",
                    "nodeOverrides": {signal_node_id: strict_signal_override},
                }
            )
        if risk_node_id and objective == "increase_trade_count":
            for step in (2.0, 4.0, 6.0):
                candidates.append(
                    {
                        "id": f"system_trend_guardrail_adx_minus_{int(step)}",
                        "description": f"System-generated: lower Trend Guardrails minimum ADX by {step:g} points.",
                        "generatedBy": "simulation_runner",
                        "nodeOverrides": {risk_node_id: {"minAdx": max(min_adx - step, 0.0)}},
                    }
                )
        elif risk_node_id:
            for step in (2.0, 4.0, 6.0):
                candidates.append(
                    {
                        "id": f"system_trend_guardrail_adx_plus_{int(step)}",
                        "description": f"System-generated: raise Trend Guardrails minimum ADX by {step:g} points.",
                        "generatedBy": "simulation_runner",
                        "nodeOverrides": {risk_node_id: {"minAdx": min_adx + step}},
                    }
                )
        if signal_node_id and risk_node_id and objective == "increase_trade_count" and (buy_min > 1 or sell_min > 1):
            candidates.append(
                {
                    "id": "system_loose_signal_and_guardrail",
                    "description": "System-generated: combine lower signal score with lower ADX guardrail.",
                    "generatedBy": "simulation_runner",
                    "nodeOverrides": {
                        signal_node_id: {
                            "signalRules": {
                                "BUY": {"minScore": max(buy_min - 1, 1)},
                                "SELL": {"minScore": max(sell_min - 1, 1)},
                            }
                        },
                        risk_node_id: {"minAdx": max(min_adx - 2.0, 0.0)},
                    },
                }
            )
        elif signal_node_id and risk_node_id and can_tighten_score:
            candidates.append(
                {
                    "id": "system_strict_signal_and_guardrail",
                    "description": "System-generated: combine stricter signal score with stricter ADX guardrail.",
                    "generatedBy": "simulation_runner",
                    "nodeOverrides": {
                        signal_node_id: {
                            "signalRules": {
                                "BUY": {"minScore": buy_min + 1},
                                "SELL": {"minScore": sell_min + 1},
                            }
                        },
                        risk_node_id: {"minAdx": min_adx + 2.0},
                    },
                }
            )
        candidates.extend(self._system_generated_runtime_spec_candidates(workflow, objective=objective))
        return candidates

    def _system_generated_runtime_spec_candidates(self, workflow: Any, *, objective: str = "balanced_activity") -> list[Mapping[str, Any]]:
        candidates: list[Mapping[str, Any]] = []
        risk_spec = self._resolve_risk_spec(workflow)
        order_spec = self._resolve_order_spec(workflow)
        ee_spec = self._resolve_raw_ee_spec(workflow)
        risk_entry_location = self._risk_spec_param_candidate(
            risk_spec,
            scope="preEntry",
            rule_type="entry_location_gate",
            keys=("maxDistancePoints", "max_distance_points", "maxDistanceFromReference"),
            transform=(
                (lambda value: value * 1.2)
                if objective == "increase_trade_count"
                else (lambda value: max(value * 0.8, 0.0))
            ),
            candidate_id="system_risk_looser_entry_location" if objective == "increase_trade_count" else "system_risk_tighter_entry_location",
            description=(
                "System-generated: widen entry-location distance by 20% to test whether Risk gating is suppressing valid entries."
                if objective == "increase_trade_count"
                else "System-generated: tighten entry-location distance by 20% to test whether late entries should be blocked earlier."
            ),
        )
        if risk_entry_location is not None and objective in {
            "balanced_activity",
            "increase_trade_count",
            "decrease_trade_count",
            "optimize_risk_rules",
        }:
            candidates.append(risk_entry_location)
        order_candidate = self._order_spec_slippage_candidate(order_spec, objective=objective)
        if order_candidate is not None and objective in {
            "balanced_activity",
            "increase_trade_count",
            "decrease_trade_count",
            "optimize_order_rules",
        }:
            candidates.append(order_candidate)
        ee_candidate = self._ee_spec_hard_stop_candidate(ee_spec, objective=objective)
        if ee_candidate is not None and objective in {
            "balanced_activity",
            "increase_trade_count",
            "decrease_trade_count",
            "optimize_ee_rules",
        }:
            candidates.append(ee_candidate)
        return candidates

    def _risk_spec_param_candidate(
        self,
        risk_spec: Mapping[str, Any],
        *,
        scope: str,
        rule_type: str,
        keys: tuple[str, ...],
        transform: Any,
        candidate_id: str,
        description: str,
    ) -> Mapping[str, Any] | None:
        if not risk_spec:
            return None
        patched = copy.deepcopy(dict(risk_spec))
        rules = patched.get("rules")
        if not isinstance(rules, Mapping):
            return None
        scope_rules = rules.get(scope)
        if not isinstance(scope_rules, list):
            return None
        for rule in scope_rules:
            if not isinstance(rule, dict) or str(rule.get("type") or "").strip() != rule_type:
                continue
            params = rule.get("params")
            if not isinstance(params, dict):
                continue
            for key in keys:
                current = self._coerce_optional_float(params.get(key))
                if current is None:
                    continue
                params[key] = transform(current)
                return {
                    "id": candidate_id,
                    "description": description,
                    "generatedBy": "simulation_runner",
                    "runtimeSpecOverrides": {"riskSpec": patched},
                }
        return None

    def _order_spec_slippage_candidate(self, order_spec: Mapping[str, Any], *, objective: str = "balanced_activity") -> Mapping[str, Any] | None:
        if not order_spec:
            return None
        risk_guards = order_spec.get("riskGuards") if isinstance(order_spec.get("riskGuards"), Mapping) else {}
        current = self._coerce_optional_float(risk_guards.get("maxSlippageTicks"))
        if current is None or current <= 0:
            return None
        patched = copy.deepcopy(dict(order_spec))
        patched_guards = dict(patched.get("riskGuards") or {})
        patched_guards["maxSlippageTicks"] = (
            current + 1.0 if objective == "increase_trade_count" else max(current - 1.0, 0.0)
        )
        patched["riskGuards"] = patched_guards
        return {
            "id": (
                "system_order_looser_slippage_guard"
                if objective == "increase_trade_count"
                else "system_order_tighter_slippage_guard"
            ),
            "description": (
                "System-generated: increase OrderSpec max slippage by one tick to test whether execution guards are suppressing fills."
                if objective == "increase_trade_count"
                else "System-generated: reduce OrderSpec max slippage by one tick to test execution-readiness sensitivity."
            ),
            "generatedBy": "simulation_runner",
            "runtimeSpecOverrides": {"orderSpec": patched},
        }

    def _ee_spec_hard_stop_candidate(self, ee_spec: Mapping[str, Any], *, objective: str = "balanced_activity") -> Mapping[str, Any] | None:
        if not ee_spec:
            return None
        patched = copy.deepcopy(dict(ee_spec))
        strategy_spec = patched.get("strategyEESpec")
        rules = strategy_spec.get("rules") if isinstance(strategy_spec, Mapping) and isinstance(strategy_spec.get("rules"), Mapping) else {}
        risk_rules = rules.get("risk") if isinstance(rules, Mapping) else None
        if not isinstance(risk_rules, list):
            return None
        for rule in risk_rules:
            if not isinstance(rule, dict) or str(rule.get("type") or "").strip() != "hardStop":
                continue
            params = rule.get("params")
            if not isinstance(params, dict):
                continue
            current = self._coerce_optional_float(params.get("value") or params.get("points"))
            if current is None or current <= 0:
                continue
            next_value = current * 1.2 if objective == "increase_trade_count" else max(current * 0.8, 0.0)
            if "value" in params:
                params["value"] = next_value
            else:
                params["points"] = next_value
            return {
                "id": "system_ee_wider_hard_stop" if objective == "increase_trade_count" else "system_ee_tighter_hard_stop",
                "description": (
                    "System-generated: widen the EE hard-stop distance by 20% to test whether exits are cutting trade activity too early."
                    if objective == "increase_trade_count"
                    else "System-generated: tighten the EE hard-stop distance by 20% to test downside-control sensitivity."
                ),
                "generatedBy": "simulation_runner",
                "runtimeSpecOverrides": {"eeSpec": patched},
            }
        return None

    def _apply_candidate_patch(self, workflow: Any, candidate: Mapping[str, Any]) -> Any:
        patched = copy.deepcopy(workflow)
        node_overrides = candidate.get("nodeOverrides")
        if isinstance(node_overrides, Mapping):
            for node in getattr(patched, "nodes", []) or []:
                node_id = str(getattr(node, "node_id", "") or getattr(node, "nodeId", "") or "")
                override = node_overrides.get(node_id)
                if isinstance(override, Mapping):
                    config = dict(getattr(node, "config", {}) or {})
                    config = self._deep_merge_dict(config, dict(override))
                    node.config = config
        runtime_spec_overrides = candidate.get("runtimeSpecOverrides")
        if isinstance(runtime_spec_overrides, Mapping):
            runtime_specs = getattr(patched, "runtime_specs", None)
            if runtime_specs is not None:
                for external_key, attr_name in {
                    "riskSpec": "risk_spec",
                    "eeSpec": "ee_spec",
                    "orderSpec": "order_spec",
                }.items():
                    override = runtime_spec_overrides.get(external_key)
                    if not isinstance(override, Mapping):
                        continue
                    current = getattr(runtime_specs, attr_name, None)
                    merged = self._deep_merge_dict(dict(current) if isinstance(current, Mapping) else {}, dict(override))
                    setattr(runtime_specs, attr_name, merged)
        return patched

    @classmethod
    def _deep_merge_dict(cls, base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for key, value in override.items():
            if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
                merged[key] = cls._deep_merge_dict(dict(merged[key]), value)
            else:
                merged[key] = value
        return merged

    def _compare_experiment(self, baseline: _ExperimentResult, candidate: _ExperimentResult) -> dict[str, Any]:
        candidate_risk = candidate.risk_metrics
        comparable = self._candidate_is_comparable(baseline, candidate)
        baseline_signals = int(baseline.signal_metrics.get("signalCount") or 0)
        candidate_signals = int(candidate.signal_metrics.get("signalCount") or 0)
        return {
            "experimentId": candidate.experiment_id,
            "label": candidate.label,
            "signalCount": candidate.signal_metrics.get("signalCount", 0),
            "avgSignalsPerDay": candidate.signal_metrics.get("avgSignalsPerDay", 0.0),
            "trendFlipRate": candidate.signal_metrics.get("trendFlipRate", 0.0),
            "riskAllowed": candidate_risk.get("allowed", 0),
            "riskBlocked": candidate_risk.get("blocked", 0),
            "orderEvents": candidate.order_metrics.get("orderEvents", 0),
            "avgOrdersPerDay": candidate.order_metrics.get("avgOrdersPerDay", 0.0),
            "annualizedOrders": candidate.order_metrics.get("annualizedOrders", 0.0),
            "closedTrades": candidate.trade_metrics.get("closedTrades", 0),
            "tradesPerYear": candidate.trade_metrics.get("tradesPerYear", 0.0),
            "totalPnl": candidate.trade_metrics.get("totalPnl", 0.0),
            "signalCountDelta": candidate.signal_metrics.get("signalCount", 0) - baseline.signal_metrics.get("signalCount", 0),
            "avgSignalsPerDayDelta": round(float(candidate.signal_metrics.get("avgSignalsPerDay") or 0.0) - float(baseline.signal_metrics.get("avgSignalsPerDay") or 0.0), 4),
            "orderEventsDelta": int(candidate.order_metrics.get("orderEvents") or 0) - int(baseline.order_metrics.get("orderEvents") or 0),
            "avgOrdersPerDayDelta": round(float(candidate.order_metrics.get("avgOrdersPerDay") or 0.0) - float(baseline.order_metrics.get("avgOrdersPerDay") or 0.0), 4),
            "trendFlipRateDelta": round(float(candidate.signal_metrics.get("trendFlipRate") or 0.0) - float(baseline.signal_metrics.get("trendFlipRate") or 0.0), 4),
            "expectedSlippageDelta": round(float(candidate.order_metrics.get("avgExpectedSlippage") or 0.0) - float(baseline.order_metrics.get("avgExpectedSlippage") or 0.0), 4),
            "closedTradesDelta": int(candidate.trade_metrics.get("closedTrades") or 0) - int(baseline.trade_metrics.get("closedTrades") or 0),
            "totalPnlDelta": round(float(candidate.trade_metrics.get("totalPnl") or 0.0) - float(baseline.trade_metrics.get("totalPnl") or 0.0), 6),
            "comparable": comparable,
            "assessment": (
                "Comparable replay sample"
                if comparable
                else f"Degenerate sample; candidate kept {candidate_signals} of {baseline_signals} baseline signals"
            ),
        }

    @staticmethod
    def _candidate_is_comparable(baseline: _ExperimentResult, candidate: _ExperimentResult) -> bool:
        baseline_signals = int(baseline.signal_metrics.get("signalCount") or 0)
        candidate_signals = int(candidate.signal_metrics.get("signalCount") or 0)
        if baseline_signals <= 0:
            return candidate_signals > 0
        return candidate_signals >= max(30, int(baseline_signals * 0.1))

    @staticmethod
    def _experiment_payload(result: _ExperimentResult) -> dict[str, Any]:
        return {
            "experimentId": result.experiment_id,
            "label": result.label,
            "kind": result.kind,
            "signalMetrics": result.signal_metrics,
            "riskMetrics": result.risk_metrics,
            "orderMetrics": result.order_metrics,
            "tradeMetrics": result.trade_metrics,
            "warnings": result.warnings,
        }

    def _executive_summary(self, baseline: _ExperimentResult, candidates: list[_ExperimentResult], verdict: str) -> list[str]:
        metrics = baseline.signal_metrics
        order_metrics = baseline.order_metrics
        verdict_labels = {
            "ready": "ready for paper deployment",
            "watch": "needs monitoring before deployment",
            "not_ready": "not ready for deployment",
        }
        verdict_text = verdict_labels.get(verdict, verdict)
        reference_orders = self._coerce_optional_float(order_metrics.get("referenceOrdersPerDay"))
        target = self._coerce_optional_float(metrics.get("targetSignalsPerDay"))
        target_comparable = bool(metrics.get("targetSignalsComparable", True))
        target_text = (
            f" versus configured signal target {target}"
            if target_comparable and target is not None and target > 0
            else f"; reference {target} is informational only because {metrics.get('targetSignalsCompatibility')}"
            if target is not None and target > 0
            else "; no explicit signal-frequency target is configured"
        )
        order_reference_text = (
            f" versus backtest order reference {reference_orders} orders/day"
            if reference_orders is not None and reference_orders > 0
            else " with no matched backtest order reference"
        )
        summary = [
            f"Deployment-readiness verdict is {verdict_text}; the replay emitted {metrics.get('signalCount')} actual signal event(s), averaging {metrics.get('avgSignalsPerDay')} per day{target_text}.",
            f"Order simulation produced {order_metrics.get('orderEvents', 0)} executable order candidate(s), averaging {order_metrics.get('avgOrdersPerDay', 0.0)} simulated orders/day{order_reference_text}.",
            f"Closed-trade ledger produced {baseline.trade_metrics.get('closedTrades', 0)} trade(s), annualized to {baseline.trade_metrics.get('tradesPerYear', 0.0)} trades/year, with total PnL {baseline.trade_metrics.get('totalPnl', 0.0)} using {baseline.trade_metrics.get('pricingModel', 'bar_close_exit_ledger')}.",
        ]
        if candidates:
            comparable = [item for item in candidates if self._candidate_is_comparable(baseline, item)]
            if comparable and reference_orders is not None and reference_orders > 0:
                baseline_gap = abs(float(order_metrics.get("avgOrdersPerDay") or 0.0) - reference_orders)
                best = min(comparable, key=lambda item: abs(float(item.order_metrics.get("avgOrdersPerDay") or 0.0) - reference_orders))
                best_avg = float(best.order_metrics.get("avgOrdersPerDay") or 0.0)
                best_gap = abs(best_avg - reference_orders)
                if best_gap < baseline_gap:
                    summary.append(f"Best comparable candidate by backtest order reference is {best.label}, averaging {best_avg} simulated orders/day; see candidateComparisons for deltas.")
                else:
                    summary.append("No comparable candidate improved the backtest order-frequency reference; candidateComparisons labels degenerate samples separately.")
            else:
                summary.append("Candidate comparisons are focused on workflow parameter quality; degenerate samples are not treated as verified improvements.")
        else:
            summary.append("No parameter candidates were configured, so unselected parameter suggestions are next experiments rather than verified conclusions.")
        return summary

    def _recommendations(self, baseline: _ExperimentResult, candidates: list[_ExperimentResult], verdict: str) -> list[dict[str, Any]]:
        metrics = baseline.signal_metrics
        order_metrics = baseline.order_metrics
        recommendations: list[dict[str, Any]] = []
        reference_orders = self._coerce_optional_float(order_metrics.get("referenceOrdersPerDay"))
        avg_orders = self._coerce_optional_float(order_metrics.get("avgOrdersPerDay"))
        objective = str(metrics.get("optimizationObjective") or "balanced_activity")
        if reference_orders is not None and reference_orders > 0 and avg_orders is not None:
            ratio = avg_orders / reference_orders
            if objective == "increase_trade_count" and ratio < 0.95:
                candidate_note = self._candidate_frequency_note(baseline, candidates)
                recommendations.append(
                    {
                        "scope": "strategy.orderActivity",
                        "priority": "high" if verdict == "not_ready" else "medium",
                        "change": "Increase executable order frequency only through replay-verified signal, Risk, EE, or Order candidates.",
                        "reason": f"Simulation produced {round(avg_orders, 4)} orders/day versus backtest reference {round(reference_orders, 4)} orders/day. {candidate_note}",
                        "recommendationType": "verified_or_next_experiment",
                    }
                )
            elif ratio > 1.25:
                candidate_note = self._candidate_frequency_note(baseline, candidates)
                recommendations.append(
                    {
                        "scope": "strategy.orderActivity",
                        "priority": "high" if verdict == "not_ready" else "medium",
                        "change": "Reduce executable order frequency only through candidates that preserve closed-trade quality.",
                        "reason": f"Simulation produced {round(avg_orders, 4)} orders/day versus backtest reference {round(reference_orders, 4)} orders/day. {candidate_note}",
                        "recommendationType": "verified_or_next_experiment",
                    }
                )
            elif ratio < 0.75:
                recommendations.append(
                    {
                        "scope": "simulation.riskExitOrderFlow",
                        "priority": "high" if verdict == "not_ready" else "medium",
                        "change": (
                            "Run increase-trade-count candidates for signal thresholds and runtime gates before treating low simulated PnL as a strategy conclusion."
                            if objective == "increase_trade_count"
                            else "Inspect Risk, flat-position gating, and EE state handling before treating low simulated PnL as a strategy conclusion."
                        ),
                        "reason": f"Simulation produced only {round(avg_orders, 4)} orders/day versus backtest reference {round(reference_orders, 4)} orders/day.",
                        "recommendationType": "diagnostic_required",
                    }
                )
        if (
            bool(metrics.get("targetSignalsComparable", True))
            and metrics.get("excessSignalRatio") is not None
            and float(metrics.get("excessSignalRatio") or 0.0) > 0.25
        ):
            candidate_note = self._candidate_frequency_note(baseline, candidates)
            recommendations.append(
                {
                    "scope": "strategy.signalPolicy",
                    "priority": "high" if verdict == "not_ready" else "medium",
                    "change": "Reduce signal frequency, but do not directly apply unbalanced strict-score candidates without additional sweep points.",
                    "reason": f"Baseline replay produced {metrics.get('avgSignalsPerDay')} signals/day versus target {metrics.get('targetSignalsPerDay')}. {candidate_note}",
                    "recommendationType": "next_experiment_recommendation" if not candidates else "verified_or_next_experiment",
                }
            )
        if (
            metrics.get("directionSequencePolicy") != "emits_on_direction_change_only"
            and float(metrics.get("directionAlternationRate") or 0.0) >= 0.28
        ):
            recommendations.append(
                {
                    "scope": "strategy.trendFilter",
                    "priority": "high",
                    "change": "Test ADX threshold, minBarsConfirm, slopeLookback, and multi-timeframe confirmation candidates.",
                    "reason": f"Baseline trend flip rate is {metrics.get('trendFlipRate')}, indicating unstable direction changes in historical replay.",
                    "recommendationType": "next_experiment_recommendation" if not candidates else "verified_or_next_experiment",
                }
            )
        if int(metrics.get("signalCount") or 0) == 0:
            recommendations.append(
                {
                    "scope": "strategy.signalPolicy",
                    "priority": "medium",
                    "change": "Review TrendTracker signal thresholds and run a parameter sweep before drawing Risk/EE/Order conclusions.",
                    "reason": "The selected historical window produced zero replayed signal events, so downstream Risk, Exit Engine, and Order behavior could not be meaningfully evaluated.",
                    "recommendationType": "verified_conclusion",
                }
            )
        risk_metrics = baseline.risk_metrics
        if risk_metrics.get("coverage", 0) < 1:
            recommendations.append(
                {
                    "scope": "riskPolicy",
                    "priority": "high",
                    "change": "Expose or wire Risk evaluator outputs into simulation replay before relying on Risk pass/block conclusions.",
                    "reason": f"Risk evaluator coverage is {risk_metrics.get('coverage')}; missing events are not treated as verified allows.",
                    "recommendationType": "implementation_required",
                }
            )
        if not recommendations:
            recommendations.append(
                {
                    "scope": "simulation",
                    "priority": "low",
                    "change": "Baseline replay is within configured signal/execution thresholds for the tested window.",
                    "reason": "No high-priority signal or execution pressure was detected from replay-backed diagnostics.",
                    "recommendationType": "verified_conclusion",
                }
            )
        return recommendations

    @staticmethod
    def _candidate_frequency_note(baseline: _ExperimentResult, candidates: list[_ExperimentResult]) -> str:
        if not candidates:
            return "No parameter candidates were verified in this run."
        target = StudioSimulationRunner._coerce_optional_float(baseline.order_metrics.get("referenceOrdersPerDay"))
        if target is None or target <= 0:
            return "No backtest order-frequency reference was available for candidate pacing comparison."
        baseline_avg = float(baseline.order_metrics.get("avgOrdersPerDay") or 0.0)
        baseline_gap = abs(baseline_avg - target)
        best = min(candidates, key=lambda item: abs(float(item.order_metrics.get("avgOrdersPerDay") or 0.0) - target))
        best_avg = float(best.order_metrics.get("avgOrdersPerDay") or 0.0)
        best_gap = abs(best_avg - target)
        if best_gap < baseline_gap:
            return f"Verified best candidate is {best.label} at {round(best_avg, 4)} simulated orders/day."
        zero_like = [
            item.label
            for item in candidates
            if float(item.order_metrics.get("avgOrdersPerDay") or 0.0) < max(target * 0.25, 0.1)
        ]
        if zero_like:
            return f"At least one stricter candidate over-tightened executable orders below a usable level: {zero_like[0]}."
        return "Verified candidates did not improve the backtest order-frequency reference versus baseline."

    def _resolve_stages(self, template_ids: list[str]) -> list[str]:
        stages: list[str] = []
        for template_id in template_ids:
            for stage_id in _TEMPLATE_STAGES.get(template_id, _TEMPLATE_STAGES["deployment_readiness"]):
                if stage_id not in stages:
                    stages.append(stage_id)
        if "consolidated_report" not in stages:
            stages.append("consolidated_report")
        return stages

    @staticmethod
    def _find_node(workflow: Any | None, node_type: str) -> Any | None:
        if workflow is None:
            return None
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "type", "") or "") == node_type:
                return node
        return None

    @staticmethod
    def _find_node_by_id(workflow: Any | None, node_id: str) -> Any | None:
        if workflow is None or not node_id:
            return None
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "node_id", "") or "") == node_id:
                return node
        return None

    @staticmethod
    def _node_id(node: Any | None) -> str:
        if node is None:
            return ""
        return str(getattr(node, "node_id", "") or getattr(node, "nodeId", "") or "").strip()

    def _primary_indicator_node(self, workflow: Any) -> Any | None:
        fallback = None
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "type", "") or "") != "feature.indicator_pack":
                continue
            config = dict(getattr(node, "config", {}) or {})
            if fallback is None:
                fallback = node
            if not str(config.get("timeframe") or "").strip():
                return node
        return fallback

    def _primary_indicator_config(self, workflow: Any) -> Mapping[str, Any]:
        node = self._primary_indicator_node(workflow)
        return dict(getattr(node, "config", {}) or {}) if node is not None else {}

    def _trend_bias_at(
        self,
        bars: list[dict[str, Any]],
        timestamp: str | None,
        config: Mapping[str, Any] | None = None,
    ) -> str | None:
        bias, _status = self._trend_bias_context_at(bars, timestamp, config)
        return bias

    def _trend_bias_context_at(
        self,
        bars: list[dict[str, Any]],
        timestamp: str | None,
        config: Mapping[str, Any] | None = None,
    ) -> tuple[str | None, str]:
        context = _shared_trend_bias_context_at(bars, timestamp, config)
        return context.bias, context.status

    @staticmethod
    def _resolve_risk_spec(workflow: Any) -> dict[str, Any]:
        runtime_specs = getattr(workflow, "runtime_specs", None)
        raw = getattr(runtime_specs, "risk_spec", None) if runtime_specs is not None else None
        return dict(raw) if isinstance(raw, Mapping) else {}

    @staticmethod
    def _resolve_ee_spec(workflow: Any) -> ExitEngineSpec | None:
        runtime_specs = getattr(workflow, "runtime_specs", None)
        raw = getattr(runtime_specs, "ee_spec", None) if runtime_specs is not None else None
        if isinstance(raw, Mapping) and raw.get("schemaVersion") == "ee.v2":
            return ExitEngineSpec.model_validate(raw)
        return None

    @staticmethod
    def _resolve_raw_ee_spec(workflow: Any) -> dict[str, Any]:
        runtime_specs = getattr(workflow, "runtime_specs", None)
        raw = getattr(runtime_specs, "ee_spec", None) if runtime_specs is not None else None
        return dict(raw) if isinstance(raw, Mapping) else {}

    @staticmethod
    def _resolve_order_spec(workflow: Any) -> dict[str, Any]:
        runtime_specs = getattr(workflow, "runtime_specs", None)
        raw = getattr(runtime_specs, "order_spec", None) if runtime_specs is not None else None
        return dict(raw) if isinstance(raw, Mapping) else {}

    @staticmethod
    def _resolve_order_type(order_spec: Mapping[str, Any], request: StudioSimulationRunCreateRequest) -> str:
        defaults = order_spec.get("defaults") if isinstance(order_spec.get("defaults"), Mapping) else {}
        entry = order_spec.get("entry") if isinstance(order_spec.get("entry"), Mapping) else {}
        entry_mode = str(entry.get("mode") or "").strip().upper()
        if entry_mode in {"DIRECT_LIMIT", "MARKETABLE_LIMIT", "PASSIVE_LIMIT"}:
            return "LMT"
        raw = defaults.get("orderType") or order_spec.get("orderType")
        if not raw:
            raw = "market" if str(request.execution.fill_model).lower() == "next_bar_open" else "limit"
        normalized = str(raw).strip().lower().replace("-", "_")
        if normalized in {"market", "mkt"}:
            return "MKT"
        if normalized in {"limit", "lmt"}:
            return "LMT"
        if normalized in {"stop", "stp", "stop_market"}:
            return "STP"
        if normalized in {"stop_limit", "stp_lmt"}:
            return "STP LMT"
        return str(raw).strip().upper() or "MKT"

    @staticmethod
    def _resolve_order_mode(order_spec: Mapping[str, Any]) -> str:
        raw_modes = order_spec.get("orderModes")
        if isinstance(raw_modes, Sequence) and not isinstance(raw_modes, (str, bytes)):
            for item in raw_modes:
                text = str(item).strip()
                if text:
                    return text.upper()
        raw = order_spec.get("orderMode") or order_spec.get("mode") or "paper_or_research_only"
        return str(raw).strip().upper() or "PAPER_OR_RESEARCH_ONLY"

    def _order_pricing_decision(
        self,
        order_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        fallback_price: float,
        order_type: str,
    ) -> dict[str, Any]:
        entry = order_spec.get("entry") if isinstance(order_spec.get("entry"), Mapping) else {}
        entry_configured = bool(entry)
        entry_mode = str(entry.get("mode") or ("MARKET" if order_type == "MKT" else "DIRECT_LIMIT")).strip().upper() or "MARKET"
        limit_formula = str(entry.get("limitFormula") or ("market" if entry_mode == "MARKET" else "last")).strip().lower() or "last"
        fallback = str(entry.get("fallback") or "REJECT_IF_NO_PRICE").strip().upper() or "REJECT_IF_NO_PRICE"
        side = str(signal.get("action") or signal.get("side") or "").strip().upper()
        bid = self._coerce_optional_float(signal.get("bid") or signal.get("bidPrice"))
        ask = self._coerce_optional_float(signal.get("ask") or signal.get("askPrice"))
        source = "historical_last_proxy"
        limit_price: float | None = None
        reason = ""

        if entry_mode == "MARKET" and not entry_configured:
            return {
                "status": "priced",
                "entryMode": "MARKET",
                "limitFormula": None,
                "fallback": None,
                "fallbackApplied": False,
                "limitPrice": None,
                "effectiveEntryPrice": fallback_price,
                "pricingSource": "historical_signal_price",
                "reason": "No entry pricing policy configured; market order uses historical signal price for asset-level simulation.",
            }

        if limit_formula == "last":
            limit_price = fallback_price
        elif limit_formula == "bid_ask_mid":
            if bid is not None and ask is not None:
                limit_price = round((bid + ask) / 2.0, 8)
                source = "signal_bid_ask_mid"
            else:
                reason = "bid/ask quote unavailable for bid_ask_mid limit formula"
        elif limit_formula == "best_bid_or_offer":
            if side == "BUY" and bid is not None:
                limit_price = bid
                source = "signal_best_bid"
            elif side == "SELL" and ask is not None:
                limit_price = ask
                source = "signal_best_ask"
            else:
                reason = "required bid/ask side unavailable for best_bid_or_offer limit formula"
        else:
            reason = f"unsupported limit formula {limit_formula}"

        fallback_applied = False
        status = "priced"
        if limit_price is None:
            if fallback == "REPRICE_ONCE":
                limit_price = fallback_price
                source = "fallback_historical_last_proxy"
                fallback_applied = True
                status = "priced_with_fallback"
            else:
                status = "rejected_by_order_spec"

        return {
            "status": status,
            "entryMode": entry_mode,
            "limitFormula": limit_formula,
            "fallback": fallback,
            "fallbackApplied": fallback_applied,
            "limitPrice": limit_price,
            "effectiveEntryPrice": limit_price if limit_price is not None else fallback_price,
            "pricingSource": source if limit_price is not None else None,
            "reason": reason or ("Order pricing resolved." if status != "rejected_by_order_spec" else "OrderSpec pricing rejected the candidate."),
        }

    @classmethod
    def _max_configured_slippage_ticks(cls, request: StudioSimulationRunCreateRequest) -> float:
        raw = request.execution.slippage_ticks
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            values = [cls._coerce_float(item, 0.0) for item in raw]
            return max(values) if values else 0.0
        return cls._coerce_float(raw, 0.0)

    @staticmethod
    def _template_ids(request: StudioSimulationRunCreateRequest) -> list[str]:
        raw = [str(item).strip() for item in getattr(request.template, "template_ids", []) if str(item).strip()]
        if not raw:
            raw = [str(request.template.template_id or "").strip()]
        if raw == ["all_templates"]:
            return list(_ALL_TEMPLATE_IDS)
        return list(dict.fromkeys(raw or _ALL_TEMPLATE_IDS))

    @staticmethod
    def _parse_dt(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    @classmethod
    def _timestamp_iso(cls, value: Any) -> str | None:
        parsed = cls._parse_dt(value)
        if parsed is not None:
            return parsed.astimezone(UTC).isoformat()
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _coerce_float(value: Any, default: float) -> float:
        if isinstance(value, bool):
            return float(int(value))
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            with contextlib.suppress(ValueError):
                return float(value.strip())
        return default

    @staticmethod
    def _coerce_optional_float(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            with contextlib.suppress(ValueError):
                return float(value.strip())
        return None

    @staticmethod
    def _coerce_bool(value: Any, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            text = value.strip().lower()
            if text in {"1", "true", "yes", "y", "on"}:
                return True
            if text in {"0", "false", "no", "n", "off"}:
                return False
        return default

    @staticmethod
    def _coerce_positive_int(value: Any, default: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return max(parsed, 0)

    @staticmethod
    def _resolve_execution_mode(value: str | None) -> str:
        normalized = str(value or "").strip().lower()
        if normalized in {"inline", "in_process", "in-process"}:
            return "inline"
        return "subprocess"

    @staticmethod
    def _version_from_timestamp(value: datetime | None) -> int:
        if value is None:
            return 0
        timestamp = value
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return int(timestamp.timestamp() * 1000)

    @staticmethod
    def _process_memory_diagnostics() -> dict[str, Any]:
        max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        max_rss_mb = max_rss / (1024 * 1024) if sys.platform == "darwin" else max_rss / 1024
        return {"pid": os.getpid(), "maxRssMb": round(max_rss_mb, 2)}

    async def _log(self, run_id: str, level: str, message: str, context: Mapping[str, Any]) -> None:
        await self._repository.append_log(
            log_id=f"slog_{uuid4().hex[:16]}",
            run_id=run_id,
            level=level,
            message=message,
            context=context,
        )

    def _spawn_run_worker(self, run_id: str) -> None:
        self._terminate_worker(run_id)
        if self._worker_container_mode() == "docker":
            process = self._spawn_run_worker_container(run_id)
            self._worker_processes[run_id] = process
            monitor_task = self._worker_monitor_tasks.pop(run_id, None)
            if monitor_task is not None and not monitor_task.done():
                monitor_task.cancel()
            self._worker_monitor_tasks[run_id] = asyncio.create_task(self._monitor_run_worker(run_id, process))
            return
        env = dict(os.environ)
        env.update(
            {
                "STUDIO_SIMULATION_WORKER_MODE": "1",
                "STUDIO_SIM_EXECUTION_MODE": "inline",
                "STUDIO_SIM_SKIP_INTERRUPTED_MARK": "1",
                "STRATEGY_STUDIO_SERVICE_REGISTRY_ENABLED": "false",
            }
        )
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "src.strategy_studio_service.simulation_worker",
                run_id,
            ],
            cwd=os.getcwd(),
            env=env,
            start_new_session=True,
        )
        self._worker_processes[run_id] = process
        monitor_task = self._worker_monitor_tasks.pop(run_id, None)
        if monitor_task is not None and not monitor_task.done():
            monitor_task.cancel()
        self._worker_monitor_tasks[run_id] = asyncio.create_task(self._monitor_run_worker(run_id, process))

    def _spawn_run_worker_container(self, run_id: str) -> subprocess.Popen[Any]:
        image = str(os.getenv("STRATEGY_STUDIO_WORKER_IMAGE") or "").strip()
        if not image:
            raise RuntimeError("STRATEGY_STUDIO_WORKER_IMAGE is required when worker container mode is docker")
        container_name = self._worker_container_name(run_id)
        self._worker_container_names[run_id] = container_name
        command = self._worker_container_command(run_id, image=image, container_name=container_name)
        return subprocess.Popen(command, cwd=os.getcwd(), start_new_session=True)

    @staticmethod
    def _worker_container_mode() -> str:
        return str(
            os.getenv("STRATEGY_STUDIO_WORKER_CONTAINER_MODE")
            or os.getenv("STUDIO_SIM_WORKER_CONTAINER_MODE")
            or "process"
        ).strip().lower()

    @staticmethod
    def _worker_container_name(run_id: str) -> str:
        safe_run_id = re.sub(r"[^a-zA-Z0-9_.-]+", "-", str(run_id or "run")).strip("-")[:48] or "run"
        return f"strategy-studio-worker-{safe_run_id}"

    def _worker_container_command(self, run_id: str, *, image: str, container_name: str) -> list[str]:
        command = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(self._coerce_positive_int(os.getenv("STRATEGY_STUDIO_WORKER_PIDS_LIMIT"), 256) or 256),
            "--memory",
            str(os.getenv("STRATEGY_STUDIO_WORKER_MEMORY") or "1024m"),
            "--cpus",
            str(os.getenv("STRATEGY_STUDIO_WORKER_CPUS") or "1.0"),
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=256m",
        ]
        network = str(os.getenv("STRATEGY_STUDIO_WORKER_NETWORK") or "").strip()
        command.extend(["--network", network or "none"])
        if self._env_flag("STRATEGY_STUDIO_WORKER_MOUNT_APP"):
            command.extend(["-v", f"{os.getcwd()}:/app:ro", "-w", "/app"])
        for key, value in self._worker_container_env(run_id).items():
            command.extend(["-e", f"{key}={value}"])
        command.extend(
            [
                image,
                "python",
                "-m",
                "src.strategy_studio_service.simulation_worker",
                run_id,
            ]
        )
        return command

    @staticmethod
    def _worker_container_env(run_id: str) -> dict[str, str]:
        allowed_names = {
            "LOG_DIR",
            "MARIADB_URL",
            "PYTHONPATH",
            "REDIS_URL",
            "STRATEGY_STUDIO_CODED_SIGNAL_EXECUTION_MODE",
            "STRATEGY_STUDIO_SERVICE_DB_SCHEMA",
            "STRATEGY_STUDIO_SERVICE_REGISTRY_ENABLED",
        }
        env = {key: str(os.environ[key]) for key in allowed_names if os.environ.get(key)}
        env.update(
            {
                "STUDIO_SIMULATION_WORKER_MODE": "1",
                "STUDIO_SIM_EXECUTION_MODE": "inline",
                "STUDIO_SIM_SKIP_INTERRUPTED_MARK": "1",
                "STRATEGY_STUDIO_SERVICE_REGISTRY_ENABLED": "false",
                "STUDIO_WORKER_RUN_ID": run_id,
            }
        )
        return env

    def list_external_workers(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for run_id, process in self._worker_processes.items():
            container_name = self._worker_container_names.get(run_id)
            stats = self._docker_container_stats(container_name) if container_name else {}
            items.append(
                {
                    "id": container_name or f"process:{process.pid}",
                    "runId": run_id,
                    "jobType": "simulation_run",
                    "runtime": "docker" if container_name else "process",
                    "status": "running" if process.poll() is None else "exited",
                    "pid": process.pid,
                    "containerName": container_name,
                    "cpuPercent": stats.get("cpuPercent"),
                    "memoryUsageBytes": stats.get("memoryUsageBytes"),
                    "memoryLimitBytes": stats.get("memoryLimitBytes"),
                    "memoryPercent": stats.get("memoryPercent"),
                    "networkRxBytes": stats.get("networkRxBytes"),
                    "networkTxBytes": stats.get("networkTxBytes"),
                }
            )
        return items

    async def close_external_worker(self, worker_id: str) -> bool:
        normalized = str(worker_id or "").strip()
        if not normalized:
            return False
        for run_id, process in list(self._worker_processes.items()):
            container_name = self._worker_container_names.get(run_id)
            process_id = f"process:{process.pid}"
            if normalized in {run_id, process_id, str(container_name or "")}:
                self._terminate_worker(run_id)
                await self._repository.mark_run_failed(
                    run_id,
                    status_message="Simulation worker closed by administrator.",
                    error_message="Simulation worker closed by administrator.",
                )
                await self._log(run_id, "warning", "Simulation worker closed by administrator", {"workerId": normalized})
                await self._notify(run_id)
                return True
        return False

    @staticmethod
    def _docker_container_stats(container_name: str | None) -> dict[str, Any]:
        if not container_name:
            return {}
        try:
            result = subprocess.run(
                ["docker", "stats", "--no-stream", "--format", "json", container_name],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            return {}
        if result.returncode != 0:
            return {}
        line = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
        if not line:
            return {}
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            return {}
        return {
            "cpuPercent": StudioSimulationRunner._parse_percent(payload.get("CPUPerc")),
            "memoryUsageBytes": StudioSimulationRunner._parse_size_pair(payload.get("MemUsage"))[0],
            "memoryLimitBytes": StudioSimulationRunner._parse_size_pair(payload.get("MemUsage"))[1],
            "memoryPercent": StudioSimulationRunner._parse_percent(payload.get("MemPerc")),
            "networkRxBytes": StudioSimulationRunner._parse_size_pair(payload.get("NetIO"))[0],
            "networkTxBytes": StudioSimulationRunner._parse_size_pair(payload.get("NetIO"))[1],
        }

    @staticmethod
    def _parse_percent(value: Any) -> float | None:
        text = str(value or "").strip().rstrip("%")
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    @staticmethod
    def _parse_size_pair(value: Any) -> tuple[int | None, int | None]:
        text = str(value or "").strip()
        if "/" not in text:
            return (None, None)
        left, right = text.split("/", 1)
        return (
            StudioSimulationRunner._parse_size_bytes(left),
            StudioSimulationRunner._parse_size_bytes(right),
        )

    @staticmethod
    def _parse_size_bytes(value: Any) -> int | None:
        text = str(value or "").strip()
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?i?B|B)?", text, re.IGNORECASE)
        if not match:
            return None
        amount = float(match.group(1))
        unit = (match.group(2) or "B").lower()
        multiplier_by_unit = {
            "b": 1,
            "kb": 1000,
            "kib": 1024,
            "mb": 1000**2,
            "mib": 1024**2,
            "gb": 1000**3,
            "gib": 1024**3,
            "tb": 1000**4,
            "tib": 1024**4,
        }
        multiplier = multiplier_by_unit.get(unit)
        if multiplier is None:
            return None
        return int(amount * multiplier)

    @staticmethod
    def _env_flag(name: str) -> bool:
        return str(os.getenv(name) or "").strip().lower() in {"1", "true", "yes", "on"}

    async def _monitor_run_worker(self, run_id: str, process: subprocess.Popen[Any]) -> None:
        try:
            return_code = await asyncio.to_thread(process.wait)
            if self._worker_processes.get(run_id) is process:
                self._worker_processes.pop(run_id, None)
            run = await self._repository.get_run(run_id)
            if run is None or run.status in {"completed", "failed", "cancelled"}:
                await self._notify(run_id)
                return
            if return_code == 0:
                await self._repository.mark_run_failed(
                    run_id,
                    status_message="Simulation worker exited before marking the run complete.",
                    error_message="Simulation worker exited with code 0 while run remained non-terminal.",
                )
            else:
                signal_name = "SIGKILL" if return_code == -signal.SIGKILL else None
                detail = (
                    f"Simulation worker exited with code {return_code}"
                    + (f" ({signal_name}; likely external kill or container memory pressure)." if signal_name else ".")
                )
                await self._repository.mark_run_failed(
                    run_id,
                    status_message="Simulation worker exited unexpectedly.",
                    error_message=detail,
                )
            await self._log(
                run_id,
                "error",
                "Simulation worker exited before completion",
                {"returnCode": return_code, "signal": "SIGKILL" if return_code == -signal.SIGKILL else None},
            )
            await self._notify(run_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await self._log(run_id, "error", f"Simulation worker monitor failed: {exc}", {})
            await self._notify(run_id)
        finally:
            if self._worker_monitor_tasks.get(run_id) is asyncio.current_task():
                self._worker_monitor_tasks.pop(run_id, None)

    def _terminate_worker(self, run_id: str) -> None:
        container_name = self._worker_container_names.pop(run_id, None)
        if container_name:
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["docker", "kill", container_name],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
        process = self._worker_processes.pop(run_id, None)
        if process is None:
            return
        if process.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2)

    def _new_replay_executor(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(max_workers=self._replay_workers)

    def _shutdown_replay_executor(self, *, terminate: bool) -> None:
        if terminate:
            processes = getattr(self._replay_executor, "_processes", None) or {}
            for process in list(processes.values()):
                if process.is_alive():
                    process.terminate()
        self._replay_executor.shutdown(wait=False, cancel_futures=True)

    def _restart_replay_executor(self) -> None:
        self._shutdown_replay_executor(terminate=True)
        self._replay_executor = self._new_replay_executor()

    def _condition(self, run_id: str) -> asyncio.Condition:
        condition = self._conditions.get(run_id)
        if condition is None:
            condition = asyncio.Condition()
            self._conditions[run_id] = condition
        return condition

    async def _notify(self, run_id: str) -> None:
        self._stream_versions[run_id] = self._stream_versions.get(run_id, 0) + 1
        condition = self._condition(run_id)
        async with condition:
            condition.notify_all()

    async def _push_result_notification(self, run_id: str, *, error: str | None = None) -> None:
        manager = self._notification_manager
        if manager is None:
            return
        run = await self._repository.get_run(run_id)
        request = await self._repository.get_request(run_id)
        if run is None:
            return
        status = str(run.status)
        level = "error" if status == "failed" else ("warning" if status == "cancelled" else "info")
        title = {
            "failed": "Simulation failed",
            "cancelled": "Simulation cancelled",
            "completed": "Simulation completed",
        }.get(status, "Simulation finished")
        detail = error or getattr(run, "error", None)
        message = f"{title}: {run_id}"
        if detail:
            message = f"{message} - {detail}"
        notification = await manager.push(
            message,
            level=level,
            category="strategy_studio.simulation",
            title=title,
            metadata={
                "event": "simulation.run.finished",
                "tenantId": _worker_context_value(getattr(request, "worker_context", {}) or {}, "__cloudTenantId__", "cloudTenantId", default="public-cloud"),
                "userId": _worker_context_value(getattr(request, "worker_context", {}) or {}, "__cloudUserId__", "cloudUserId", default="guest"),
                "runId": run_id,
                "workflowId": getattr(run, "workflow_id", None) or getattr(request, "workflow_id", None),
                "status": status,
                "statusMessage": getattr(run, "status_message", None),
                "error": detail,
                "verdict": getattr(run, "verdict", None),
                "confidenceScore": getattr(run, "confidence_score", None),
                "symbols": list(getattr(request, "symbols", []) or []) if request is not None else [],
                "timeframe": getattr(request, "timeframe", None),
            },
        )
        if self._publisher is not None:
            with contextlib.suppress(Exception):
                await self._publisher.publish(STUDIO_NOTIFICATIONS_REDIS_CHANNEL, notification.to_dict())


__all__ = ["StudioSimulationRunner"]
