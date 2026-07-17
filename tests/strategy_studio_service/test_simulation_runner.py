from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import src.strategy_studio_service.simulation_runner as simulation_runner_module
from src.sim_service.schemas import SimEstimateRequest, SimEstimateResponse
from src.strategy_studio_service.backtest_runner import StudioBacktestRunner
from src.strategy_studio_service.backtest_schemas import StudioBacktestRunCreateRequest
from src.strategy_studio_service.monte_carlo_inputs import build_studio_simulation_monte_carlo_input
from src.strategy_studio_service.schemas import StrategyStudioWorkflowDefinition
from src.strategy_studio_service.simulation_runner import _BarSubscription, _ExperimentResult, _ReplayData, StudioSimulationRunner
from src.strategy_studio_service.simulation_schemas import (
    StudioSimulationReportResponse,
    StudioSimulationRunCreateRequest,
    StudioSimulationRunSummary,
    StudioSimulationStageResult,
)
from src.strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine


class _CapturingAssetSimulationService:
    def __init__(self) -> None:
        self.requests: list[SimEstimateRequest] = []

    async def estimate(self, payload: SimEstimateRequest) -> SimEstimateResponse:
        self.requests.append(payload)
        return SimEstimateResponse(
            status="ok",
            sim_run_id="sr_test",
            exec_plan_id="ep_test",
            cache_hit=False,
            summary={
                "expected_slippage": 1.0,
                "fill_prob_30s": 0.95,
                "p_loss": 0.12,
            },
            recommendations={
                "suggested_exec_plan": {
                    "plan_type": "time_sliced",
                    "order_type": "LIMIT",
                }
            },
            diagnostics={"latency_ms": 1},
        )


def _request() -> StudioSimulationRunCreateRequest:
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    return StudioSimulationRunCreateRequest(
        workflowId="wf-test",
        workflowVersion=1,
        symbols=["MNQ"],
        timeframe="5m",
        timeframes=["5m", "1h", "1d"],
        startTime=start,
        endTime=start + timedelta(days=1),
        execution={
            "defaultQuantity": 2,
            "commissionModel": "IBKR_DEFAULT",
            "fillModel": "next_bar_open",
            "slippageTicks": [0, 1, 2],
        },
    )


def _request_payload(**template_overrides: object) -> dict[str, object]:
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    template = {
        "templateId": "all_templates",
        "templateIds": ["deployment_readiness", "signal_diagnostics", "execution_readiness"],
        "parameterSweep": {"enabled": True, "candidates": []},
    }
    template.update(template_overrides)
    return {
        "workflowId": "wf-test",
        "workflowVersion": 1,
        "symbols": ["MNQ"],
        "timeframe": "5m",
        "timeframes": ["5m", "1h", "1d"],
        "startTime": start,
        "endTime": start + timedelta(days=1),
        "template": template,
    }


def test_simulation_worker_container_command_is_hardened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRATEGY_STUDIO_WORKER_NETWORK", "studio-workers")
    monkeypatch.setenv("STRATEGY_STUDIO_WORKER_MEMORY", "512m")
    monkeypatch.setenv("STRATEGY_STUDIO_WORKER_CPUS", "0.5")
    monkeypatch.setenv("MARIADB_URL", "mariadb://worker:secret@db:3306/algo")
    command = StudioSimulationRunner._worker_container_command(
        object.__new__(StudioSimulationRunner),
        "ssim_test",
        image="algo-worker:test",
        container_name="strategy-studio-worker-ssim-test",
    )

    assert command[:3] == ["docker", "run", "--rm"]
    assert "--read-only" in command
    assert command[command.index("--cap-drop") + 1] == "ALL"
    assert command[command.index("--security-opt") + 1] == "no-new-privileges"
    assert command[command.index("--network") + 1] == "studio-workers"
    assert command[command.index("--memory") + 1] == "512m"
    assert command[command.index("--cpus") + 1] == "0.5"
    assert "-v" not in command
    assert "STUDIO_BACKTEST_SKIP_INTERRUPTED_MARK=1" in command
    assert "algo-worker:test" in command
    assert command[-4:] == [
        "python",
        "-m",
        "src.strategy_studio_service.simulation_worker",
        "ssim_test",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method_name",
    ["_run_via_user_worker_queue", "_spawn_run_worker_via_user_queue"],
)
async def test_simulation_scheduler_uses_worker_context_keyword(method_name: str) -> None:
    request = _request()
    request.worker_context = {"__cloudTenantId__": "tenant-1", "__cloudUserId__": "user-1"}
    captured: dict[str, object] = {}

    class StudioService:
        def resolve_worker_user_key(
            self,
            *,
            worker_context: dict[str, object] | None = None,
        ) -> str:
            captured["workerContext"] = worker_context
            return "tenant-1:user-1"

        async def enqueue_user_worker_job(self, **kwargs: object) -> None:
            captured["enqueue"] = kwargs

    runner = object.__new__(StudioSimulationRunner)
    runner._studio_service = StudioService()

    await getattr(runner, method_name)("ssim-test", request)

    assert captured["workerContext"] == request.worker_context
    assert captured["enqueue"]["user_key"] == "tenant-1:user-1"  # type: ignore[index]
    assert captured["enqueue"]["job_type"] == "simulation_run"  # type: ignore[index]


@pytest.mark.asyncio
async def test_simulation_scheduler_failure_marks_queued_run_failed() -> None:
    request = _request()
    captured: dict[str, object] = {}

    class Repository:
        async def mark_run_failed(
            self,
            run_id: str,
            *,
            status_message: str,
            error_message: str,
        ) -> None:
            captured["failed"] = {
                "runId": run_id,
                "statusMessage": status_message,
                "errorMessage": error_message,
            }

    async def fail_before_enqueue(*_args: object, **_kwargs: object) -> None:
        raise TypeError("scheduler contract mismatch")

    async def capture_log(run_id: str, level: str, message: str, context: dict[str, object]) -> None:
        captured["log"] = {"runId": run_id, "level": level, "message": message, "context": context}

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    runner = object.__new__(StudioSimulationRunner)
    runner._execution_mode = "inline"
    runner._studio_service = SimpleNamespace(is_worker_pool_enabled=lambda: False)
    runner._repository = Repository()
    runner._run_via_user_worker_queue = fail_before_enqueue  # type: ignore[method-assign]
    runner._log = capture_log  # type: ignore[method-assign]
    runner._notify = noop  # type: ignore[method-assign]
    runner._credit_terminal_report = noop  # type: ignore[method-assign]
    runner._push_result_notification = noop  # type: ignore[method-assign]

    await runner._run_scheduled("ssim-test", request)

    assert captured["failed"] == {
        "runId": "ssim-test",
        "statusMessage": "Simulation scheduler failed.",
        "errorMessage": "scheduler contract mismatch",
    }
    assert captured["log"]["level"] == "error"  # type: ignore[index]


def test_simulation_worker_effective_coded_signal_mode_enables_worker_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUDIO_SIMULATION_WORKER_MODE", "1")
    monkeypatch.setenv("STRATEGY_STUDIO_CODED_SIGNAL_EXECUTION_MODE", "disabled")

    assert simulation_runner_module._effective_worker_coded_signal_execution_mode() == "in_process"


def test_simulation_signal_diagnostics_include_replay_sources_and_workflow_cache_fingerprint() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    workflow_a = SimpleNamespace(
        workflow_id="wf-test",
        nodes=[
            SimpleNamespace(
                node_id="signal",
                type="decision.signal_rule_engine",
                config={"rules": [{"signal": "long"}]},
            )
        ],
    )
    workflow_b = SimpleNamespace(
        workflow_id="wf-test",
        nodes=[
            SimpleNamespace(
                node_id="signal",
                type="decision.signal_rule_engine",
                config={"rules": [{"signal": "short"}]},
            )
        ],
    )
    signals = [
        {"action": "BUY", "timestamp": request.start_time.isoformat(), "replaySource": "simulation_runner_ae_smf"},
        {"action": "SELL", "timestamp": request.end_time.isoformat(), "replaySource": "simulation_runner_ae_smf"},
    ]

    metrics = runner._signal_metrics(signals, request, workflow_a)
    diagnostics = runner._signal_replay_diagnostics(signals)

    assert metrics["replaySources"] == {"simulation_runner_ae_smf": 2}
    assert diagnostics["replaySources"] == {"simulation_runner_ae_smf": 2}
    assert runner._backtest_target_cache_key(request, workflow_a) != runner._backtest_target_cache_key(request, workflow_b)


@pytest.mark.asyncio
async def test_simulation_resolves_persisted_workflow_snapshot_before_version_store() -> None:
    runner = _runner(_CapturingAssetSimulationService())

    class FailingStudioService:
        async def get_workflow_version_detail(self, workflow_id: str, version: int) -> object:
            raise AssertionError("version store should not be consulted when workflowSnapshot is present")

        def _resolve_workflow_definition(self, **_: object) -> object:
            raise AssertionError("active workflow store should not be consulted when workflowSnapshot is present")

    runner._studio_service = FailingStudioService()
    request = _request()
    request.workflow_snapshot = StrategyStudioWorkflowDefinition(
        workflowId=request.workflow_id,
        name="Snapshot Workflow",
        nodes=[
            {
                "nodeId": "signal",
                "type": "decision.signal_rule_engine",
                "title": "Signal",
                "config": {"rules": [{"signal": "long"}]},
            }
        ],
    )

    workflow = await runner._resolve_workflow_for_request(request)

    assert workflow.workflow_id == request.workflow_id
    assert workflow.nodes[0].config["rules"][0]["signal"] == "long"
    assert workflow is not request.workflow_snapshot


@pytest.mark.asyncio
async def test_simulation_new_run_uses_active_workflow_when_request_version_is_current() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    active_workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-test",
        name="Active Workflow",
        nodes=[
            {
                "nodeId": "signal",
                "type": "decision.signal_rule_engine",
                "title": "Signal",
                "config": {"rules": [{"signal": "long"}]},
            }
        ],
    )

    class StudioService:
        async def get_workflow_detail(self, workflow_id: str) -> SimpleNamespace:
            return SimpleNamespace(version_number=3, workflow=active_workflow)

        async def get_workflow_version_detail(self, workflow_id: str, version: int) -> object:
            raise AssertionError("current-version simulation runs should use the active workflow snapshot")

        def _resolve_workflow_definition(self, **_: object) -> object:
            raise AssertionError("active workflow detail should satisfy current-version simulation runs")

    runner._studio_service = StudioService()
    request = _request()
    request.workflow_version = 3

    workflow = await runner._resolve_workflow_for_new_run(request)

    assert request.workflow_version == 3
    assert workflow.nodes[0].config["rules"][0]["signal"] == "long"
    assert workflow is not active_workflow


def test_simulation_main_effective_coded_signal_mode_keeps_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STUDIO_SIMULATION_WORKER_MODE", raising=False)
    monkeypatch.setenv("STRATEGY_STUDIO_CODED_SIGNAL_EXECUTION_MODE", "disabled")

    assert simulation_runner_module._effective_worker_coded_signal_execution_mode() == "disabled"


def test_simulation_submission_rejects_disabled_simulation_spec() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-test",
        name="Test",
        simulationSpec={"enabled": False},
    )
    runner = object.__new__(StudioSimulationRunner)
    runner._studio_service = SimpleNamespace(
        validate_workflow=lambda _request: SimpleNamespace(
            issues=[],
            normalized_workflow=workflow,
        )
    )

    with pytest.raises(ValueError, match="simulationSpec must be enabled"):
        runner._require_valid_workflow(workflow)


def _workflow(
    order_spec: dict[str, object],
    risk_spec: dict[str, object] | None = None,
    ee_spec: dict[str, object] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(runtime_specs=SimpleNamespace(order_spec=order_spec, risk_spec=risk_spec or {}, ee_spec=ee_spec or {}))


def _signal() -> dict[str, object]:
    return {
        "timestamp": "2026-04-27T04:35:00+00:00",
        "symbol": "MNQ",
        "action": "BUY",
        "price": 27536.75,
    }


def _signal_with(**overrides: object) -> dict[str, object]:
    signal = _signal()
    signal.update(overrides)
    return signal


def _runner(asset_service: _CapturingAssetSimulationService) -> StudioSimulationRunner:
    runner = object.__new__(StudioSimulationRunner)
    runner._asset_simulation_service = asset_service
    return runner


def test_workflow_definition_rejects_preset_origin_from_stored_versions() -> None:
    with pytest.raises(ValueError, match="origin.sourceType"):
        StrategyStudioWorkflowDefinition.model_validate(
            {
                "workflowId": "wf-preset-origin",
                "name": "Preset Origin Workflow",
                "origin": {"sourceType": "preset"},
            }
        )


def test_workflow_definition_normalizes_strategy_intent_origin_from_agent_drafts() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-agent-draft-origin",
            "name": "Agent Draft Origin Workflow",
            "origin": {"sourceType": "strategy_intent"},
        }
    )

    assert workflow.origin.source_type == "agent_generated"


def _reverse_signal_ee(policy: str = "close_immediately"):
    return simulation_runner_module.ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "strategyEESpec": {
                "layers": {
                    "risk": [],
                    "profit": [],
                    "state": [
                        {
                            "ruleId": "reverse_signal.reduce_then_close",
                            "layer": "state",
                            "type": "reverseSignal",
                            "enabled": True,
                            "params": {"policy": policy},
                        }
                    ],
                }
            },
        }
    )


class _StreamRepository:
    def __init__(self, run: StudioSimulationRunSummary, stages: list[StudioSimulationStageResult] | None = None) -> None:
        self.run = run
        self.stages = stages or []

    async def get_run(self, run_id: str) -> StudioSimulationRunSummary | None:
        return self.run if run_id == self.run.run_id else None

    async def get_logs(self, run_id: str) -> list[object]:
        return []

    async def get_stages(self, run_id: str) -> list[StudioSimulationStageResult]:
        return self.stages if run_id == self.run.run_id else []


class _DeleteRepository:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def delete_runs(
        self,
        run_ids: list[str],
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> list[str]:
        self.calls.append(run_ids)
        return run_ids

    async def get_run(self, run_id: str) -> None:
        return None


class _SuggestedSweepRepository:
    def __init__(
        self,
        requests: dict[str, StudioSimulationRunCreateRequest],
        report: StudioSimulationReportResponse,
    ) -> None:
        self.requests = requests
        self.report = report

    async def get_request(self, run_id: str) -> StudioSimulationRunCreateRequest | None:
        return self.requests.get(run_id)

    async def get_report(self, run_id: str) -> StudioSimulationReportResponse | None:
        return self.report if run_id in self.requests else None


class _RecommendationPatchRepository(_SuggestedSweepRepository):
    def __init__(
        self,
        request: StudioSimulationRunCreateRequest,
        report: StudioSimulationReportResponse,
        run: StudioSimulationRunSummary,
    ) -> None:
        super().__init__({run.run_id: request}, report)
        self.run = run

    async def get_run(self, run_id: str) -> StudioSimulationRunSummary | None:
        return self.run if run_id == self.run.run_id else None


def _bars(count: int, *, start: datetime | None = None, step: timedelta = timedelta(minutes=5), base: float = 100.0) -> list[dict[str, object]]:
    start_time = start or datetime(2026, 4, 13, tzinfo=timezone.utc)
    return [
        {
            "timestamp": start_time + step * index,
            "time": start_time + step * index,
            "open": base + index,
            "high": base + index + 1,
            "low": base + index - 1,
            "close": base + index + 0.5,
            "volume": 1000 + index,
        }
        for index in range(count)
    ]


def _dsl_signal_workflow() -> StrategyStudioWorkflowDefinition:
    return StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-dsl-parity",
            "name": "DSL Parity",
            "executionProfile": {"mode": "backtest", "symbol": "MNQ", "timeframe": "5m"},
            "universeSpec": {"symbols": ["MNQ"], "instrumentType": "futures", "primaryTimeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 20},
                },
                {
                    "nodeId": "features",
                    "type": "feature.indicator_pack",
                    "title": "Features",
                    "config": {"hmaLen": 4, "rsiLen": 3, "adxLen": 3, "adxSmooth": 3},
                },
                {
                    "nodeId": "signal",
                    "type": "decision.signal_rule_engine",
                    "title": "Signal",
                    "config": {
                        "version": "signal_rule_engine.dsl.v1",
                        "direction": "long_only",
                        "combine": "all",
                        "entryRules": [
                            {
                                "id": "close_above_open",
                                "left": {"type": "bar", "field": "close"},
                                "operator": "gt",
                                "right": {"type": "bar", "field": "open"},
                            }
                        ],
                        "exitRules": [],
                    },
                },
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "signal", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "signal", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
            ],
            "outputNodeId": "signals",
        }
    )


def test_simulation_bar_subscriptions_project_request_symbol_and_keep_secondary_timeframes() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    request.symbols = ["MES"]
    request.timeframes = ["5m", "1h", "1d"]
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="bars_5m", type="source.market_bars", enabled=True, config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="bars_1h", type="input.market_bars", enabled=True, config={"symbol": "NQ", "timeframe": "1h"}),
            SimpleNamespace(node_id="quote", type="source.market_quote", enabled=True, config={"symbol": "MNQ"}),
        ],
        execution_profile=SimpleNamespace(
            subscription_targets=[
                SimpleNamespace(symbol="MNQ", stream="bars", timeframe="1d"),
                SimpleNamespace(symbol="NQ", stream="ticker", timeframe=None),
            ]
        ),
    )

    subscriptions = runner._derive_bar_subscriptions(workflow, request)

    assert ("bars_5m", "MES", "5m") in [(item.node_id, item.symbol, item.timeframe) for item in subscriptions]
    assert ("bars_1h", "MES", "1h") in [(item.node_id, item.symbol, item.timeframe) for item in subscriptions]
    assert {(item.symbol, item.timeframe) for item in subscriptions} == {
        ("MES", "5m"),
        ("MES", "1h"),
        ("MES", "1d"),
    }


def test_signal_rule_engine_dsl_backtest_and_simulation_replay_emit_same_timestamps() -> None:
    bars = _bars(8)
    workflow = _dsl_signal_workflow()
    request = _request()
    request.timeframe = "5m"
    request.timeframes = ["5m"]
    backtest_request = StudioBacktestRunCreateRequest(
        workflowId="wf-dsl-parity",
        symbols=["MNQ"],
        timeframe="5m",
        startTime=request.start_time,
        endTime=request.end_time,
    )
    backtest_runner = object.__new__(StudioBacktestRunner)
    backtest_runner._studio_service = SimpleNamespace(_workflow_engine=StrategyStudioWorkflowEngine())
    simulation_runner = _runner(_CapturingAssetSimulationService())
    replay_data = _ReplayData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=bars,
        subscriptions=[_BarSubscription(node_id=None, symbol="MNQ", timeframe="5m")],
        bars_by_key={("MNQ", "5m"): bars},
        bars_by_node={},
    )

    backtest_signals = backtest_runner._try_compute_full_workflow_signal_rows(
        workflow,
        bars,  # type: ignore[arg-type]
        backtest_request,
    )
    simulation_signals = simulation_runner._compute_strategy_replay_signals(workflow, replay_data, request, "baseline")

    assert backtest_signals is not None
    def _iso(value: object) -> str:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.isoformat()

    backtest_timestamps = [_iso(item.get("timestamp")) for item in backtest_signals if item is not None]
    simulation_timestamps = [_iso(item.get("timestamp")) for item in simulation_signals]
    assert backtest_timestamps
    assert backtest_timestamps == simulation_timestamps


def test_simulation_secondary_timeframe_loads_warmup_history() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    start = request.start_time
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="bars_5m", type="source.market_bars", enabled=True, config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="bars_1d", type="source.market_bars", enabled=True, config={"symbol": "MNQ", "timeframe": "1d"}),
            SimpleNamespace(
                node_id="guardrails",
                type="risk.trend_guardrails",
                config={
                    "requireMtfAlignment": True,
                    "mtfAlignment": {"requiredTimeframes": ["1d"], "trendFeatureRefs": [{"nodeId": "ind_1d", "timeframe": "1d"}]},
                },
            ),
            SimpleNamespace(node_id="ind_1d", type="feature.indicator_pack", enabled=True, config={"timeframe": "1d", "hmaLen": 55}),
        ],
    )
    subscriptions = runner._derive_bar_subscriptions(workflow, request)
    primary = next(item for item in subscriptions if item.timeframe == "5m" and item.node_id is None)
    daily = next(item for item in subscriptions if item.timeframe == "1d" and item.node_id == "bars_1d")

    assert runner._subscription_history_start(primary, request, workflow) == start
    assert runner._subscription_history_start(daily, request, workflow) == start - timedelta(days=165)


def test_market_data_coverage_allows_trailing_higher_timeframe_gap() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    primary_start = datetime(2026, 6, 12, 13, 30, tzinfo=timezone.utc)
    primary_end = datetime(2026, 6, 14, 23, 50, tzinfo=timezone.utc)
    daily_start = datetime(2026, 6, 12, 4, 0, tzinfo=timezone.utc)

    warnings = runner._validate_market_data_coverage(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        bars_by_key={
            ("MNQ", "5m"): [
                {"timestamp": primary_start},
                {"timestamp": primary_end},
            ],
            ("MNQ", "1d"): [{"timestamp": daily_start}],
        },
    )

    assert len(warnings) == 1
    assert "Trailing historical bars for MNQ 1d" in warnings[0]


def test_market_data_coverage_still_rejects_missing_warmup_start() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    primary_start = datetime(2026, 6, 12, 13, 30, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="first bar"):
        runner._validate_market_data_coverage(
            primary_symbol="MNQ",
            primary_timeframe="5m",
            bars_by_key={
                ("MNQ", "5m"): [{"timestamp": primary_start}],
                ("MNQ", "1d"): [{"timestamp": primary_start + timedelta(days=2)}],
            },
        )


@pytest.mark.asyncio
async def test_delete_runs_calls_repository_once_for_batch() -> None:
    repository = _DeleteRepository()
    runner = object.__new__(StudioSimulationRunner)
    runner._repository = repository
    runner._tasks = {}
    runner._worker_processes = {}
    runner._worker_container_names = {}
    runner._worker_monitor_tasks = {}
    runner._cancel_requested = set()
    runner._conditions = {}
    runner._stream_versions = {}

    deleted = await runner.delete_runs(["ssim_1", "ssim_2", "ssim_1", ""])

    assert deleted == ["ssim_1", "ssim_2"]
    assert repository.calls == [["ssim_1", "ssim_2"]]


def test_simulation_signal_target_prefers_workflow_simulation_spec() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = SimpleNamespace(
        simulation_spec={"targets": {"targetSignalsPerDay": 1.25}},
        metadata={},
        nodes=[SimpleNamespace(node_id="signal", type="decision.signal_rule_engine", config={"strategyType": "swing"})],
    )

    target, source = runner._target_signals_per_day(_request(), workflow)

    assert target == 1.25
    assert source == "workflow.simulationSpec.targets.targetSignalsPerDay"


def test_simulation_signal_target_is_unconfigured_without_explicit_or_backtest_baseline() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    request.timeframe = "1h"
    workflow = SimpleNamespace(
        simulation_spec={},
        metadata={},
        nodes=[SimpleNamespace(node_id="signal", type="decision.signal_rule_engine", config={"strategyType": "generic"})],
    )

    target, source = runner._target_signals_per_day(request, workflow)

    assert target is None
    assert source == "not_configured"


def test_rerun_enables_legacy_default_monte_carlo_stress() -> None:
    request = StudioSimulationRunCreateRequest.model_validate(
        {
            **_request_payload(),
            "postRunAnalyses": {"monteCarloStress": {"enabled": False}},
        }
    )

    StudioSimulationRunner._enable_legacy_default_monte_carlo_stress(request)

    assert request.post_run_analyses.monte_carlo_stress.enabled is True


def test_rerun_preserves_user_disabled_monte_carlo_stress() -> None:
    request = StudioSimulationRunCreateRequest.model_validate(
        {
            **_request_payload(),
            "postRunAnalyses": {"monteCarloStress": {"enabled": False, "disabledByUser": True}},
        }
    )

    StudioSimulationRunner._enable_legacy_default_monte_carlo_stress(request)

    assert request.post_run_analyses.monte_carlo_stress.enabled is False


def test_signal_metrics_reports_average_per_250_trading_days() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    request.start_time = datetime(2025, 1, 1, tzinfo=timezone.utc)
    request.end_time = request.start_time + timedelta(days=365.25)
    workflow = SimpleNamespace(simulation_spec={}, metadata={}, nodes=[])
    signals = [{"timestamp": request.start_time.isoformat(), "action": "BUY"} for _ in range(250)]

    metrics = runner._signal_metrics(signals, request, workflow)

    assert metrics["annualizedSignals"] == 250.0
    assert metrics["tradingDaysPerYear"] == 250.0
    assert metrics["avgSignalsPerDay"] == 1.0


def test_report_counts_signal_target_shortfall_as_readiness_pressure() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    workflow = SimpleNamespace(
        name="Strategy",
        workflow_id="wf-test",
        workflow_version=1,
        metadata={},
        runtime_specs=SimpleNamespace(order_spec={}, risk_spec={}, ee_spec={}),
        nodes=[],
    )
    baseline = _ExperimentResult(
        experiment_id="baseline",
        label="baseline",
        kind="baseline",
        workflow=workflow,
        signals=[],
        signal_metrics={
            "signalCount": 1446,
            "avgSignalsPerDay": 2.8281,
            "targetSignalsPerDay": 4.5,
            "targetSignalsSource": "request.template.parameterSweep.targetSignalsPerDay",
            "targetSignalsComparable": True,
            "directionAlternationRate": 0.0,
            "directionSequencePolicy": "emits_on_direction_change_only",
        },
        risk_events=[],
        risk_metrics={"evaluatedEvents": 1446, "allowed": 1446, "blocked": 0},
        exit_events=[],
        exit_metrics={"exitEvents": 0},
        order_events=[],
        order_metrics={"orderEvents": 1304, "avgOrdersPerDay": 2.5504, "avgExpectedSlippage": 1.0},
        trade_events=[],
        trade_metrics={"closedTrades": 1295, "tradesPerYear": 436.867477, "totalPnl": 11098.824995},
        warnings=[],
    )

    report = runner._build_report(
        "ssim_target_shortfall",
        request,
        workflow,
        ["deployment_readiness"],
        _ReplayData(primary_symbol="MNQ", primary_timeframe="5m", primary_bars=[], subscriptions=[]),
        baseline,
        [],
    )

    confidence_model = report.signal_diagnostics["confidenceModel"]
    components = {item["key"]: item for item in confidence_model["components"]}
    assert report.verdict == "watch"
    assert report.confidence_score == 0.78
    assert components["signal_target_deviation_pressure"]["value"] == 0.3715


def test_inline_monte_carlo_input_uses_runtime_detail_events() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    report = StudioSimulationReportResponse(
        runId="ssim_inline_mc",
        workflow={"workflowId": "wf-test", "workflowVersion": 1, "name": "Strategy"},
        window={},
        template={},
        verdict="ready",
        confidenceScore=0.83,
        signalDiagnostics={},
        riskDiagnostics={},
        exitDiagnostics={},
        orderDiagnostics={},
        generatedAt=datetime(2026, 6, 16, tzinfo=timezone.utc),
    )
    baseline = _ExperimentResult(
        experiment_id="baseline",
        label="baseline",
        kind="baseline",
        workflow=SimpleNamespace(),
        signals=[{"timestamp": "2026-01-01T00:00:00Z", "symbol": "MNQ", "action": "BUY"}],
        signal_metrics={},
        risk_events=[{"timestamp": "2026-01-01T00:00:00Z", "symbol": "MNQ", "side": "BUY", "decision": "allow"}],
        risk_metrics={},
        exit_events=[],
        exit_metrics={},
        order_events=[
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "symbol": "MNQ",
                "side": "BUY",
                "status": "simulated",
                "assetSimulation": {"summary": {"expected_slippage": 1.0, "fill_prob_30s": 0.95, "p_loss": 0.1}},
            }
        ],
        order_metrics={},
        trade_events=[],
        trade_metrics={"commission": 2.4},
        warnings=[],
    )

    input_set = runner._monte_carlo_input_from_runtime_details(
        run_id="ssim_inline_mc",
        request=request,
        report=report,
        baseline=baseline,
    )

    assert input_set.metadata["source"] == "simulation_runtime_details"
    assert len(input_set.order_events) == 1
    assert input_set.order_events[0]["payload"]["status"] == "simulated"
    assert input_set.order_events[0]["payload"]["commission"] == 2.4
    assert input_set.risk_events[0]["eventTime"] == "2026-01-01T00:00:00Z"


@pytest.mark.asyncio
async def test_persist_baseline_events_writes_runtime_rows() -> None:
    class _Repository:
        def __init__(self) -> None:
            self.signal_events: list[dict[str, object]] = []
            self.risk_events: list[dict[str, object]] = []
            self.exit_events: list[dict[str, object]] = []
            self.order_events: list[dict[str, object]] = []

        async def append_signal_events(self, events: list[dict[str, object]]) -> None:
            self.signal_events = events

        async def append_risk_events(self, events: list[dict[str, object]]) -> None:
            self.risk_events = events

        async def append_exit_events(self, events: list[dict[str, object]]) -> None:
            self.exit_events = events

        async def append_order_events(self, events: list[dict[str, object]]) -> None:
            self.order_events = events

    repository = _Repository()
    runner = object.__new__(StudioSimulationRunner)
    runner._repository = repository
    baseline = _ExperimentResult(
        experiment_id="baseline",
        label="baseline",
        kind="baseline",
        workflow=SimpleNamespace(),
        signals=[{"timestamp": "2026-01-01T00:00:00Z", "symbol": "MNQ", "action": "BUY"}],
        signal_metrics={},
        risk_events=[{"timestamp": "2026-01-01T00:00:00Z", "symbol": "MNQ", "side": "BUY", "decision": "allow"}],
        risk_metrics={},
        exit_events=[{"timestamp": "2026-01-01T00:05:00Z", "symbol": "MNQ", "side": "SELL"}],
        exit_metrics={},
        order_events=[{"timestamp": "2026-01-01T00:00:00Z", "symbol": "MNQ", "side": "BUY", "status": "simulated"}],
        order_metrics={},
        trade_events=[],
        trade_metrics={"commission": 2.4},
        warnings=[],
    )

    await StudioSimulationRunner._persist_baseline_events(runner, "ssim_persist", baseline)

    assert repository.signal_events[0]["signal_id"] == "ssim_persist_runtime_signal_1"
    assert repository.risk_events[0]["event_id"] == "ssim_persist_runtime_risk_1"
    assert repository.exit_events[0]["event_id"] == "ssim_persist_runtime_exit_1"
    assert repository.order_events[0]["event_id"] == "ssim_persist_runtime_order_1"
    assert repository.order_events[0]["payload"]["commission"] == 2.4


@pytest.mark.asyncio
async def test_persisted_simulation_monte_carlo_input_uses_saved_events() -> None:
    request = _request()
    run = StudioSimulationRunSummary(
        runId="ssim_persisted_mc",
        workflowId="wf-test",
        workflowVersion=7,
        strategyName="Strategy",
        templateId="deployment_readiness",
        symbols=["MNQ"],
        timeframe="5m",
        timeframes=["5m"],
        startTime=request.start_time,
        endTime=request.end_time,
        status="completed",
        progress=1.0,
        statusMessage="completed",
        verdict="ready",
        confidenceScore=0.83,
        createdAt=datetime(2026, 6, 16, tzinfo=timezone.utc),
        updatedAt=datetime(2026, 6, 16, tzinfo=timezone.utc),
    )
    report = StudioSimulationReportResponse(
        runId="ssim_persisted_mc",
        workflow={"workflowId": "wf-test", "workflowVersion": 7, "name": "Strategy"},
        window={},
        template={},
        verdict="ready",
        confidenceScore=0.83,
        signalDiagnostics={},
        riskDiagnostics={},
        exitDiagnostics={},
        orderDiagnostics={},
        generatedAt=datetime(2026, 6, 16, tzinfo=timezone.utc),
    )

    class _Repository:
        async def get_run(self, run_id: str) -> StudioSimulationRunSummary:
            assert run_id == "ssim_persisted_mc"
            return run

        async def get_request(self, run_id: str) -> StudioSimulationRunCreateRequest:
            assert run_id == "ssim_persisted_mc"
            return request

        async def get_report(self, run_id: str) -> StudioSimulationReportResponse:
            assert run_id == "ssim_persisted_mc"
            return report

        async def get_signal_events(self, run_id: str, *, limit: int = 500) -> list[dict[str, object]]:
            return [{"id": "sig_1", "eventTime": "2026-01-01T00:00:00Z", "payload": {"action": "BUY"}}]

        async def get_risk_events(self, run_id: str, *, limit: int = 500) -> list[dict[str, object]]:
            return [{"id": "risk_1", "eventTime": "2026-01-01T00:00:00Z", "payload": {"decision": "allow"}}]

        async def get_exit_events(self, run_id: str, *, limit: int = 500) -> list[dict[str, object]]:
            return []

        async def get_order_events(self, run_id: str, *, limit: int = 500) -> list[dict[str, object]]:
            return [{"id": "order_1", "eventTime": "2026-01-01T00:00:00Z", "payload": {"status": "simulated"}}]

    input_set = await build_studio_simulation_monte_carlo_input(
        repository=_Repository(),
        run_id="ssim_persisted_mc",
    )

    assert input_set.source_type == "studio_simulation"
    assert input_set.source_run_id == "ssim_persisted_mc"
    assert len(input_set.order_events) == 1
    assert input_set.simulation_report["runId"] == "ssim_persisted_mc"
    assert input_set.metadata["orderRunnerExitProtection"]["planned"] == 0


def test_backtest_order_reference_uses_trades_per_year_divided_by_250(tmp_path, monkeypatch) -> None:
    base = tmp_path / "data" / "strategy-studio" / "backtests" / "sbt_1"
    base.mkdir(parents=True)
    (base / "report_summary.json").write_text(
        json.dumps(
            {
                "workflow": {"workflowId": "wf-test"},
                "universe": {"symbols": ["MNQ"]},
                "trades": {"total": 10, "tradesPerYear": 500.0},
                "window": {
                    "startTime": "2026-01-01T00:00:00Z",
                    "endTime": "2026-01-11T00:00:00Z",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    runner = _runner(_CapturingAssetSimulationService())
    workflow = SimpleNamespace(workflow_id="wf-test")

    assert runner._backtest_baseline_trades_per_day(_request(), workflow) == (
        2.0,
        "latest_matching_backtest_file.sbt_1.tradesPerYear=500.0",
    )


@pytest.mark.asyncio
async def test_backtest_order_reference_uses_latest_matching_backtest_runner() -> None:
    class _BacktestRunner:
        def list_runs(self, workflow_id: str | None = None) -> list[SimpleNamespace]:
            assert workflow_id == "wf-test"
            return [
                SimpleNamespace(
                    run_id="sbt_latest",
                    workflow_id="wf-test",
                    workflow_version=1,
                    status="completed",
                    symbols=["MNQ"],
                    timeframe="5m",
                )
            ]

        async def get_report_summary_async(self, run_id: str) -> SimpleNamespace:
            assert run_id == "sbt_latest"
            return SimpleNamespace(
                trades={"tradesPerYear": 1308.8945621957448},
                window={
                    "startTime": "2024-06-03T04:00:00+00:00",
                    "endTime": "2026-06-15T03:59:59+00:00",
                },
            )

    runner = _runner(_CapturingAssetSimulationService())
    runner._backtest_runner = _BacktestRunner()
    runner._backtest_signal_target_cache = {}
    request = _request()
    request.workflow_id = "wf-test"
    request.workflow_version = 1
    workflow = SimpleNamespace(workflow_id="wf-test")

    await runner._prime_backtest_signal_target(request, workflow)

    assert runner._target_signals_per_day(request, workflow) == (None, "not_configured")
    assert runner._backtest_baseline_trades_per_day(request, workflow) == (
        5.2356,
        "latest_matching_backtest.sbt_latest.tradesPerYear=1308.8946",
    )


@pytest.mark.asyncio
async def test_backtest_order_reference_falls_back_to_latest_workflow_backtest_when_version_changed() -> None:
    class _BacktestRunner:
        def list_runs(self, workflow_id: str | None = None) -> list[SimpleNamespace]:
            assert workflow_id == "wf-test"
            return [
                SimpleNamespace(
                    run_id="sbt_previous_version",
                    workflow_id="wf-test",
                    workflow_version=25,
                    status="completed",
                    symbols=["MNQ"],
                    timeframe="5m",
                )
            ]

        async def get_report_summary_async(self, run_id: str) -> SimpleNamespace:
            assert run_id == "sbt_previous_version"
            return SimpleNamespace(
                trades={"tradesPerYear": 1321.389},
                window={
                    "startTime": "2024-06-03T04:00:00+00:00",
                    "endTime": "2026-06-15T03:59:59+00:00",
                },
            )

    runner = _runner(_CapturingAssetSimulationService())
    runner._backtest_runner = _BacktestRunner()
    runner._backtest_signal_target_cache = {}
    request = _request()
    request.workflow_id = "wf-test"
    request.workflow_version = 26
    workflow = SimpleNamespace(workflow_id="wf-test")

    await runner._prime_backtest_signal_target(request, workflow)

    assert runner._target_signals_per_day(request, workflow) == (None, "not_configured")
    assert runner._backtest_baseline_trades_per_day(request, workflow) == (
        5.2856,
        "latest_matching_backtest.sbt_previous_version.tradesPerYear=1321.389;workflowVersion=25",
    )


@pytest.mark.asyncio
async def test_backtest_order_reference_marks_risk_disabled_backtest_informational() -> None:
    class _BacktestRunner:
        def list_runs(self, workflow_id: str | None = None) -> list[SimpleNamespace]:
            assert workflow_id == "wf-test"
            return [
                SimpleNamespace(
                    run_id="sbt_ee_only",
                    workflow_id="wf-test",
                    workflow_version=1,
                    status="completed",
                    symbols=["MNQ"],
                    timeframe="5m",
                )
            ]

        async def get_report_summary_async(self, run_id: str) -> SimpleNamespace:
            assert run_id == "sbt_ee_only"
            return SimpleNamespace(
                trades={"tradesPerYear": 1250.0},
                request={"risk": {"enabled": False, "reason": "studio_backtest_runs_ee_only"}},
            )

    runner = _runner(_CapturingAssetSimulationService())
    runner._backtest_runner = _BacktestRunner()
    runner._backtest_signal_target_cache = {}
    request = _request()
    request.workflow_id = "wf-test"
    request.workflow_version = 1
    workflow = SimpleNamespace(
        workflow_id="wf-test",
        nodes=[SimpleNamespace(type="risk.trend_guardrails", config={"requireMtfAlignment": True})],
    )

    await runner._prime_backtest_signal_target(request, workflow)
    metrics = runner._signal_metrics([_signal_with(action="BUY"), _signal_with(action="SELL")], request, workflow)
    baseline = _ExperimentResult(
        experiment_id="baseline",
        label="baseline",
        kind="baseline",
        workflow=workflow,
        signals=[],
        signal_metrics=metrics,
        risk_events=[],
        risk_metrics={},
        exit_events=[],
        exit_metrics={},
        order_events=[],
        order_metrics={"orderEvents": 2, "avgOrdersPerDay": 1.0, "annualizedOrders": 250.0},
        trade_events=[],
        trade_metrics={"closedTrades": 0, "tradesPerYear": 0.0},
        warnings=[],
    )
    activity = runner._activity_diagnostics(request, workflow, baseline, [])

    assert metrics["targetSignalsPerDay"] is None
    assert metrics["excessSignalRatio"] is None
    assert activity["orderActivity"]["referenceOrdersPerDay"] == 5.0
    assert activity["orderActivity"]["referenceComparable"] is False
    assert "riskPolicy=incompatible" in activity["orderActivity"]["referenceOrdersSource"]


@pytest.mark.asyncio
async def test_simulation_stream_wait_returns_none_when_no_backend_update() -> None:
    run = StudioSimulationRunSummary(
        runId="ssim_stream",
        workflowId="wf-test",
        workflowVersion=1,
        strategyName="Strategy",
        templateId="all_templates",
        symbols=["MNQ"],
        timeframe="5m",
        timeframes=["5m"],
        status="running",
        progress=0.2,
        createdAt=datetime(2026, 4, 13, tzinfo=timezone.utc),
        updatedAt=datetime(2026, 4, 13, tzinfo=timezone.utc),
    )
    runner = _runner(_CapturingAssetSimulationService())
    runner._repository = _StreamRepository(run)
    runner._conditions = {}
    runner._stream_versions = {}

    initial = await runner.progress_payload("ssim_stream")
    payload = await runner.wait_for_update(
        "ssim_stream",
        last_version=int(initial["streamVersion"]),
        timeout=0.01,
    )

    assert payload is None


@pytest.mark.asyncio
async def test_simulation_stream_payload_includes_stage_updates() -> None:
    run_updated_at = datetime(2026, 4, 13, tzinfo=timezone.utc)
    stage_updated_at = run_updated_at + timedelta(seconds=10)
    run = StudioSimulationRunSummary(
        runId="ssim_stream",
        workflowId="wf-test",
        workflowVersion=1,
        strategyName="Strategy",
        templateId="all_templates",
        symbols=["MNQ"],
        timeframe="5m",
        timeframes=["5m"],
        status="running",
        progress=0.2,
        createdAt=run_updated_at,
        updatedAt=run_updated_at,
    )
    stage = StudioSimulationStageResult(
        stageId="experiment_baseline",
        status="running",
        progress=0.5,
        summary={"experimentIndex": 3, "experimentTotal": 4},
        diagnostics={"phase": "asset_execution_simulation"},
        updatedAt=stage_updated_at,
    )
    runner = _runner(_CapturingAssetSimulationService())
    runner._repository = _StreamRepository(run, [stage])
    runner._stream_versions = {}

    payload = await runner.progress_payload("ssim_stream")

    assert payload["stages"][0]["stageId"] == "experiment_baseline"
    assert payload["stages"][0]["summary"]["experimentIndex"] == 3
    assert int(payload["streamVersion"]) == int(stage_updated_at.timestamp() * 1000)


@pytest.mark.asyncio
async def test_order_spec_guard_fields_are_passed_to_asset_simulation() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "mode": "paper_or_research_only",
            "channel": "paper",
            "defaults": {
                "orderType": "market",
                "timeInForce": "GTC",
                "allowLiveOrders": False,
                "requiresHumanReview": True,
            },
            "entry": {
                "mode": "DIRECT_LIMIT",
                "limitFormula": "last",
                "fallback": "REJECT_IF_NO_PRICE",
            },
            "riskGuards": {
                "maxSlippageTicks": 1,
                "rejectIfStaleQuoteSeconds": 10,
            },
        }
    )

    events = await runner._build_order_events("ssim_test", [_signal()], _request(), workflow, "baseline")

    assert len(events) == 1
    event = events[0]
    assert event["orderType"] == "LMT"
    assert event["timeInForce"] == "GTC"
    assert event["orderMode"] == "PAPER_OR_RESEARCH_ONLY"
    assert event["channel"] == "paper"
    assert event["orderGuard"] == {
        "maxSlippageTicks": 1.0,
        "rejectIfStaleQuoteSeconds": 10.0,
    }
    assert event["orderPricing"]["status"] == "priced"
    assert event["orderPricing"]["entryMode"] == "DIRECT_LIMIT"
    assert event["orderPricing"]["limitFormula"] == "last"
    assert event["orderPricing"]["limitPrice"] == 27536.75
    assert event["status"] == "simulated"
    assert event["assetSimulation"]["simRunId"] == "sr_test"

    assert len(asset_service.requests) == 1
    payload = asset_service.requests[0]
    assert payload.trade_candidate["order_type"] == "LMT"
    assert payload.trade_candidate["time_in_force"] == "GTC"
    assert payload.trade_candidate["order_mode"] == "PAPER_OR_RESEARCH_ONLY"
    assert payload.trade_candidate["channel"] == "paper"
    assert payload.trade_candidate["max_slippage_ticks"] == 1.0
    assert payload.trade_candidate["reject_stale_quote_seconds"] == 10.0
    assert payload.trade_candidate["limit_price"] == 27536.75
    assert payload.trade_candidate["pricing_policy"] == "DIRECT_LIMIT"
    assert payload.payoff_spec["commission_model"] == "IBKR_DEFAULT"
    assert payload.payoff_spec["max_slippage_ticks"] == 1.0


@pytest.mark.asyncio
async def test_order_spec_exit_protection_uses_common_runner_plan_in_simulation() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "orderSpecId": "order.mnq.exit.v1",
            "enabled": True,
            "mode": "paper_or_research_only",
            "defaults": {"orderType": "market", "timeInForce": "DAY"},
            "capabilities": {"allowedOrderTypes": ["MKT", "LMT"]},
            "exitProtection": {
                "enabled": True,
                "tickSize": 0.25,
                "trigger": {"mode": "pre_cross", "preExitTicks": 4},
                "execution": {
                    "primaryOrderType": "LMT",
                    "maxInitialSlippageTicks": 8,
                    "retry": {"enabled": True, "timeoutMs": 400, "maxAttempts": 3, "widenTicksPerAttempt": 4},
                    "marketFallback": {"enabled": False, "requiresHumanReview": True},
                },
            },
        }
    )
    signal = _signal_with(
        action="SELL",
        price=30929.25,
        bid=30920.0,
        ask=30920.25,
        positionSide="LONG",
        targetStopPrice=30931.5,
    )

    events = await runner._build_order_events("ssim_test", [signal], _request(), workflow, "baseline")

    assert len(events) == 1
    event = events[0]
    assert event["orderType"] == "LMT"
    assert event["orderRunnerPlan"]["status"] == "planned"
    assert event["orderRunnerPlan"]["runtimeAdapter"] == "simulation"
    assert event["orderRunnerPlan"]["limitPrice"] == 30929.5
    assert event["orderPricing"]["entryMode"] == "ORDER_RUNNER_EXIT_PROTECTION"
    assert event["orderPricing"]["limitPrice"] == 30929.5
    assert len(asset_service.requests) == 1
    payload = asset_service.requests[0]
    assert payload.trade_candidate["order_type"] == "LMT"
    assert payload.trade_candidate["limit_price"] == 30929.5
    assert payload.trade_candidate["order_runner_plan"]["limitPrice"] == 30929.5


def test_order_spec_exit_protection_augments_monte_carlo_stress() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    stress: dict[str, object] = {}

    runner._augment_order_runner_stress(
        stress,
        [
            {
                "orderRunnerPlan": {"status": "planned", "attempt": 1},
                "orderSpec": {
                    "exitProtection": {
                        "execution": {
                            "maxInitialSlippageTicks": 8,
                            "retry": {"maxAttempts": 3, "widenTicksPerAttempt": 4},
                            "marketFallback": {"enabled": False},
                        }
                    }
                },
            }
        ],
    )

    assert stress["maxInitialSlippageTicks"] == [6.0, 8.0, 10.0]
    assert stress["retryMaxAttempts"] == [2, 3, 4]
    assert stress["widenTicksPerAttempt"] == [3.0, 4.0, 5.0]
    assert stress["marketFallbackEnabled"] == [False]


@pytest.mark.asyncio
async def test_order_spec_guard_defaults_to_max_slippage_sweep_value() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "mode": "paper_or_research_only",
            "defaults": {
                "orderType": "market",
                "timeInForce": "DAY",
                "allowLiveOrders": "false",
                "requiresHumanReview": "true",
            },
        }
    )

    events = await runner._build_order_events("ssim_test", [_signal()], _request(), workflow, "baseline")

    assert events[0]["orderType"] == "MKT"
    assert events[0]["allowLiveOrders"] is False
    assert events[0]["requiresHumanReview"] is True
    assert events[0]["orderGuard"]["maxSlippageTicks"] == 2.0
    assert events[0]["orderPricing"]["entryMode"] == "MARKET"
    assert events[0]["orderPricing"]["limitPrice"] is None
    assert asset_service.requests[0].trade_candidate["max_slippage_ticks"] == 2.0


@pytest.mark.asyncio
async def test_order_pricing_rejects_unpriced_bid_ask_formula_without_fallback_simulation() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "defaults": {"orderType": "market", "timeInForce": "DAY"},
            "entry": {
                "mode": "MARKETABLE_LIMIT",
                "limitFormula": "bid_ask_mid",
                "fallback": "REJECT_IF_NO_PRICE",
            },
        }
    )

    events = await runner._build_order_events("ssim_test", [_signal()], _request(), workflow, "baseline")

    assert len(events) == 1
    assert events[0]["status"] == "rejected_by_order_spec"
    assert events[0]["assetSimulation"] is None
    assert events[0]["orderPricing"]["status"] == "rejected_by_order_spec"
    assert "bid/ask quote unavailable" in events[0]["rejectionReason"]
    assert asset_service.requests == []


@pytest.mark.asyncio
async def test_order_pricing_reprice_once_uses_historical_last_proxy() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "defaults": {"orderType": "market", "timeInForce": "DAY"},
            "entry": {
                "mode": "MARKETABLE_LIMIT",
                "limitFormula": "bid_ask_mid",
                "fallback": "REPRICE_ONCE",
            },
        }
    )

    events = await runner._build_order_events("ssim_test", [_signal()], _request(), workflow, "baseline")

    assert events[0]["status"] == "simulated"
    assert events[0]["orderPricing"]["status"] == "priced_with_fallback"
    assert events[0]["orderPricing"]["fallbackApplied"] is True
    assert events[0]["orderPricing"]["limitPrice"] == 27536.75
    assert asset_service.requests[0].trade_candidate["pricing_fallback"] == "REPRICE_ONCE"
    assert asset_service.requests[0].trade_candidate["limit_price"] == 27536.75


@pytest.mark.asyncio
async def test_order_lifecycle_marks_marketable_limit_when_replay_quote_is_available() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "defaults": {"orderType": "market", "timeInForce": "DAY"},
            "entry": {
                "mode": "DIRECT_LIMIT",
                "limitFormula": "last",
                "fallback": "REJECT_IF_NO_PRICE",
            },
        }
    )

    events = await runner._build_order_events(
        "ssim_test",
        [_signal_with(price=100, entryPrice=100, bid=99.5, ask=99.75)],
        _request(),
        workflow,
        "baseline",
    )

    assert events[0]["status"] == "simulated"
    assert events[0]["orderLifecycle"]["state"] == "submitted"
    assert events[0]["orderLifecycle"]["fillability"]["status"] == "marketable_at_signal"
    assert events[0]["orderLifecycle"]["fillability"]["observedQuote"] == {"bid": 99.5, "ask": 99.75}


@pytest.mark.asyncio
async def test_order_broker_validation_rejects_stale_quote_without_asset_simulation() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "defaults": {"orderType": "market", "timeInForce": "DAY"},
            "riskGuards": {"rejectIfStaleQuoteSeconds": 30},
        }
    )
    signal = _signal_with(
        timestamp="2026-04-27T14:35:00+00:00",
        quoteTimestamp="2026-04-27T14:34:00+00:00",
    )

    events = await runner._build_order_events("ssim_test", [signal], _request(), workflow, "baseline")

    assert events[0]["status"] == "rejected_by_broker_simulation"
    assert events[0]["assetSimulation"] is None
    assert events[0]["brokerValidation"]["decision"] == "reject"
    assert events[0]["orderLifecycle"]["state"] == "rejected"
    assert "quote age" in events[0]["rejectionReason"]
    assert asset_service.requests == []


def test_order_quote_freshness_delegates_to_shared_runtime_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    def fake_evaluate_runtime_risk_rule(rule, *, scope, signal, **_kwargs):
        calls.append((scope, str(rule["type"])))
        assert signal["symbol"] == "MNQ"
        return {
            "ruleId": rule["ruleId"],
            "type": rule["type"],
            "scope": scope,
            "decision": "block",
            "reason": "shared stale quote blocked",
            "metrics": {"sharedRuntime": 1},
        }

    monkeypatch.setattr(simulation_runner_module, "evaluate_runtime_risk_rule", fake_evaluate_runtime_risk_rule)
    runner = _runner(_CapturingAssetSimulationService())

    validation = runner._quote_freshness_validation(
        _signal_with(symbol="MNQ"),
        30.0,
        {"requireFreshQuote": True},
    )

    assert calls == [("order", "stale_quote_reject")]
    assert validation["decision"] == "reject"
    assert validation["reason"] == "shared stale quote blocked"
    assert validation["metrics"]["sharedRuntime"] == 1


@pytest.mark.asyncio
async def test_order_broker_validation_rejects_live_channel_when_live_orders_not_allowed() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "channel": "live",
            "defaults": {"orderType": "market", "timeInForce": "DAY", "allowLiveOrders": False},
        }
    )

    events = await runner._build_order_events("ssim_test", [_signal()], _request(), workflow, "baseline")

    assert events[0]["status"] == "rejected_by_broker_simulation"
    assert "allowLiveOrders is false" in events[0]["rejectionReason"]
    assert asset_service.requests == []


@pytest.mark.asyncio
async def test_order_spec_bracket_generates_attached_stop_and_take_profit_plan() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "defaults": {"orderType": "market", "timeInForce": "DAY"},
            "bracket": {
                "stopLoss": {"points": 10},
                "takeProfit": {"rr": 2},
            },
        }
    )

    events = await runner._build_order_events("ssim_test", [_signal_with(price=100, entryPrice=100, quantity=2)], _request(), workflow, "baseline")

    assert events[0]["status"] == "simulated"
    assert events[0]["orderLifecycle"]["state"] == "submitted"
    assert events[0]["attachedOrders"] == [
        {
            "role": "STOP_LOSS",
            "orderType": "STP",
            "triggerPrice": 90,
            "quantity": 2,
            "state": "planned",
            "source": "signal_or_order_spec",
        },
        {
            "role": "TAKE_PROFIT",
            "orderType": "LMT",
            "limitPrice": 120,
            "quantity": 2,
            "state": "planned",
            "targetIndex": 1,
            "source": "signal_or_order_spec",
        },
    ]


@pytest.mark.asyncio
async def test_disabled_order_spec_fails_instead_of_silent_order_simulation() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow({"schemaVersion": "order.v2", "enabled": False})

    with pytest.raises(RuntimeError, match="OrderSpec is disabled"):
        await runner._build_order_events("ssim_test", [_signal()], _request(), workflow, "baseline")

    assert asset_service.requests == []


def test_parameter_sweep_candidates_accept_valid_node_overrides() -> None:
    request = StudioSimulationRunCreateRequest.model_validate(
        _request_payload(
            parameterSweep={
                "enabled": True,
                "candidates": [
                    {
                        "id": "strict_score",
                        "description": "Raise signal score",
                        "nodeOverrides": {
                            "star_filtered_signal": {
                                "signalRules": {
                                    "BUY": {"minScore": 5},
                                },
                            },
                        },
                    },
                ],
            }
        )
    )

    assert request.template.parameter_sweep["candidates"][0]["id"] == "strict_score"


def test_parameter_sweep_candidates_accept_runtime_spec_overrides() -> None:
    request = StudioSimulationRunCreateRequest.model_validate(
        _request_payload(
            parameterSweep={
                "enabled": True,
                "candidates": [
                    {
                        "id": "risk_daily_limit_2",
                        "description": "Tighten risk daily trade limit",
                        "runtimeSpecOverrides": {
                            "riskSpec": {
                                "rules": {
                                    "preEntry": [
                                        {
                                            "ruleId": "daily_trade_limit.default",
                                            "type": "daily_trade_limit",
                                            "enabled": True,
                                            "params": {"maxTradesPerDay": 2},
                                        }
                                    ]
                                }
                            }
                        },
                    },
                ],
            }
        )
    )

    assert request.template.parameter_sweep["candidates"][0]["runtimeSpecOverrides"]["riskSpec"]["rules"]["preEntry"][0]["params"]["maxTradesPerDay"] == 2


def test_system_generated_candidates_include_runtime_spec_patches_and_apply_them() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {
            "schemaVersion": "order.v2",
            "enabled": True,
            "riskGuards": {"maxSlippageTicks": 2},
        },
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "preEntry": [
                    {
                        "ruleId": "daily_trade_limit.default",
                        "type": "daily_trade_limit",
                        "enabled": True,
                        "params": {"maxTradesPerDay": 3},
                    }
                ]
            },
        },
        {
            "schemaVersion": "ee.v2",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "rules": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.fixed_points",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 10},
                        }
                    ]
                }
            },
        },
    )

    candidates = runner._system_generated_runtime_spec_candidates(workflow)
    candidate_ids = {candidate["id"] for candidate in candidates}
    patched = runner._apply_candidate_patch(
        workflow,
        next(candidate for candidate in candidates if candidate["id"] == "system_order_tighter_slippage_guard"),
    )

    assert {
        "system_order_tighter_slippage_guard",
        "system_ee_tighter_hard_stop",
    }.issubset(candidate_ids)
    assert "system_risk_lower_daily_trade_limit" not in candidate_ids
    patched_order = patched.runtime_specs.order_spec
    assert patched_order["riskGuards"]["maxSlippageTicks"] == 1
    assert workflow.runtime_specs.risk_spec["rules"]["preEntry"][0]["params"]["maxTradesPerDay"] == 3


def test_auto_candidates_follow_signal_target_when_increasing_trade_count() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    request.optimization_objective = "increase_trade_count"
    workflow = SimpleNamespace(
        runtime_specs=SimpleNamespace(order_spec={}, risk_spec={}, ee_spec={}),
        nodes=[
            SimpleNamespace(
                node_id="star_filtered_signal",
                type="decision.signal_rule_engine",
                config={
                    "strategyType": "mnq_trend_tracker_pro",
                    "signalRules": {
                        "BUY": {"minScore": 4, "conditions": ["price_above_hma", "hma_slope_positive", "adx_above_threshold", "rsi_not_overbought"]},
                        "SELL": {"minScore": 4, "conditions": ["price_below_hma", "hma_slope_negative", "adx_above_threshold", "rsi_not_oversold"]},
                    },
                },
            ),
            SimpleNamespace(node_id="trend_guardrails", type="risk.trend_guardrails", config={"minAdx": 20}),
        ],
    )
    baseline = _ExperimentResult(
        experiment_id="baseline",
        label="baseline",
        kind="baseline",
        workflow=workflow,
        signals=[],
        signal_metrics={
            "avgSignalsPerDay": 2.8281,
            "targetSignalsPerDay": 4.5,
            "targetSignalsComparable": True,
        },
        risk_events=[],
        risk_metrics={},
        exit_events=[],
        exit_metrics={},
        order_events=[],
        order_metrics={},
        trade_events=[],
        trade_metrics={},
        warnings=[],
    )

    candidate_ids = {str(candidate.get("id")) for candidate in runner._parameter_candidates(request, workflow, baseline=baseline)}

    assert "system_looser_signal_score" not in candidate_ids
    assert "system_trend_guardrail_adx_minus_2" not in candidate_ids
    assert "system_stricter_signal_score" not in candidate_ids
    assert "system_trend_guardrail_adx_plus_2" not in candidate_ids


def test_auto_candidates_do_not_increase_when_signal_activity_exceeds_target() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    request.optimization_objective = "increase_trade_count"
    workflow = SimpleNamespace(
        runtime_specs=SimpleNamespace(order_spec={}, risk_spec={}, ee_spec={}),
        nodes=[
            SimpleNamespace(
                node_id="star_filtered_signal",
                type="decision.signal_rule_engine",
                config={
                    "strategyType": "mnq_trend_tracker_pro",
                    "signalRules": {
                        "BUY": {"minScore": 3, "conditions": ["a", "b", "c", "d"]},
                        "SELL": {"minScore": 3, "conditions": ["a", "b", "c", "d"]},
                    },
                },
            ),
            SimpleNamespace(node_id="trend_guardrails", type="risk.trend_guardrails", config={"minAdx": 20}),
        ],
    )
    baseline = _ExperimentResult(
        experiment_id="baseline",
        label="baseline",
        kind="baseline",
        workflow=workflow,
        signals=[],
        signal_metrics={
            "avgSignalsPerDay": 6.0,
            "targetSignalsPerDay": 4.5,
            "targetSignalsComparable": True,
        },
        risk_events=[],
        risk_metrics={},
        exit_events=[],
        exit_metrics={},
        order_events=[],
        order_metrics={},
        trade_events=[],
        trade_metrics={},
        warnings=[],
    )

    candidate_ids = {str(candidate.get("id")) for candidate in runner._parameter_candidates(request, workflow, baseline=baseline)}

    assert "system_stricter_signal_score" not in candidate_ids
    assert "system_trend_guardrail_adx_plus_2" not in candidate_ids
    assert "system_looser_signal_score" not in candidate_ids
    assert "system_trend_guardrail_adx_minus_2" not in candidate_ids


def test_suggested_next_sweep_skips_mechanical_hma_adx_and_adds_structural_candidates() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = SimpleNamespace(
        runtime_specs=SimpleNamespace(order_spec={}, risk_spec={}, ee_spec={}),
        nodes=[
            SimpleNamespace(
                node_id="star_filtered_signal",
                type="decision.signal_rule_engine",
                config={
                    "strategyType": "mnq_trend_tracker_pro",
                    "signalRules": {
                        "BUY": {"minScore": 4, "conditions": ["price_above_hma", "hma_slope_positive", "adx_above_threshold", "rsi_not_overbought"]},
                        "SELL": {"minScore": 4, "conditions": ["price_below_hma", "hma_slope_negative", "adx_above_threshold", "rsi_not_oversold"]},
                    },
                },
            ),
            SimpleNamespace(node_id="trend_guardrails", type="risk.trend_guardrails", config={"minAdx": 20, "requireMtfAlignment": True}),
            SimpleNamespace(node_id="ind_5m", type="feature.indicator_pack", config={"hmaLen": 55, "rsiLen": 14, "adxLen": 14}),
        ],
    )

    candidates = runner._suggested_next_sweep_candidates(
        _request(),
        workflow,
        metrics={"signalCount": 5588, "avgSignalsPerDay": 7.54, "targetSignalsPerDay": 2.85},
        comparisons=[
            {
                "experimentId": "system_stricter_signal_score",
                "signalCount": 1,
                "comparable": False,
            }
        ],
    )
    candidate_ids = {str(candidate.get("id")) for candidate in candidates}

    assert "suggested_signal_score_plus_1" not in candidate_ids
    assert not any(candidate_id.startswith("suggested_guardrail_adx_plus_") for candidate_id in candidate_ids)
    assert not any(candidate_id.startswith("suggested_primary_hma_len_") for candidate_id in candidate_ids)
    assert "suggested_block_missing_htf_context" in candidate_ids
    assert "suggested_trend_persistence_confirmation" not in candidate_ids
    assert "suggested_stronger_slope_state" not in candidate_ids


def test_suggested_next_sweep_excludes_already_tested_structural_candidates() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = SimpleNamespace(
        runtime_specs=SimpleNamespace(order_spec={}, risk_spec={}, ee_spec={}),
        nodes=[
            SimpleNamespace(
                node_id="star_filtered_signal",
                type="decision.signal_rule_engine",
                config={
                    "strategyType": "mnq_trend_tracker_pro",
                    "signalRules": {
                        "BUY": {"minScore": 4, "conditions": ["price_above_hma", "hma_slope_positive", "adx_above_threshold", "rsi_not_overbought"]},
                        "SELL": {"minScore": 4, "conditions": ["price_below_hma", "hma_slope_negative", "adx_above_threshold", "rsi_not_oversold"]},
                    },
                },
            ),
            SimpleNamespace(node_id="trend_guardrails", type="risk.trend_guardrails", config={"minAdx": 20, "requireMtfAlignment": True}),
            SimpleNamespace(node_id="ind_5m", type="feature.indicator_pack", config={"hmaLen": 55, "rsiLen": 14, "adxLen": 14}),
        ],
    )
    request = _request()
    request.template.parameter_sweep = {
        "enabled": True,
        "mode": "suggested_next_sweep",
        "candidates": [
            {
                "id": "suggested_trend_persistence_confirmation",
                "nodeOverrides": {"star_filtered_signal": {"minBarsConfirm": 2, "slopeLookback": 6, "trendHystPct": 3.0}},
            },
        ],
    }

    candidates = runner._suggested_next_sweep_candidates(
        request,
        workflow,
        metrics={"signalCount": 5588, "avgSignalsPerDay": 7.531, "targetSignalsPerDay": 2.8577},
        comparisons=[
            {"experimentId": "suggested_trend_persistence_confirmation", "avgSignalsPerDay": 6.7749, "comparable": True},
        ],
    )

    candidate_ids = {str(candidate.get("id")) for candidate in candidates}
    assert "suggested_trend_persistence_confirmation" not in candidate_ids
    assert "suggested_stronger_slope_state" not in candidate_ids
    assert "suggested_block_missing_htf_context" in candidate_ids
    assert not any(candidate_id.startswith("suggested_guardrail_adx_plus_") for candidate_id in candidate_ids)
    assert not any(candidate_id.startswith("suggested_primary_hma_len_") for candidate_id in candidate_ids)


@pytest.mark.asyncio
async def test_suggested_sweep_stops_after_two_rounds_when_patch_is_available() -> None:
    workflow = SimpleNamespace(
        workflow_id="wf-test",
        name="TrendTracker",
        runtime_specs=SimpleNamespace(order_spec={}, risk_spec={}, ee_spec={}),
        nodes=[
            SimpleNamespace(
                node_id="star_filtered_signal",
                type="decision.signal_rule_engine",
                config={"strategyType": "mnq_trend_tracker_pro"},
            ),
            SimpleNamespace(node_id="trend_guardrails", type="risk.trend_guardrails", config={"minAdx": 20, "requireMtfAlignment": True}),
            SimpleNamespace(node_id="ind_5m", type="feature.indicator_pack", config={"hmaLen": 55}),
        ],
    )
    root_request = _request()
    first_request = _request()
    first_request.template.parameter_sweep = {
        "enabled": True,
        "mode": "suggested_next_sweep",
        "sourceRunId": "ssim_root",
        "candidates": [{"id": "suggested_primary_hma_len_66", "nodeOverrides": {"ind_5m": {"hmaLen": 66}}}],
    }
    current_request = _request()
    current_request.template.parameter_sweep = {
        "enabled": True,
        "mode": "suggested_next_sweep",
        "sourceRunId": "ssim_first",
        "candidates": [{"id": "suggested_primary_hma_len_89", "nodeOverrides": {"ind_5m": {"hmaLen": 89}}}],
    }
    report = StudioSimulationReportResponse(
        runId="ssim_current",
        workflow={},
        window={},
        template={},
        verdict="not_ready",
        confidenceScore=0.58,
        signalDiagnostics={
            "metrics": {"avgSignalsPerDay": 7.531, "targetSignalsPerDay": 2.8577},
            "candidateComparisons": [
                    {
                        "experimentId": "suggested_primary_hma_len_89",
                        "avgSignalsPerDay": 5.6739,
                        "avgOrdersPerDay": 5.2,
                        "comparable": True,
                    }
            ],
            },
            riskDiagnostics={},
            exitDiagnostics={},
            orderDiagnostics={"avgOrdersPerDay": 6.0},
            activityDiagnostics={
                "orderActivity": {
                    "avgOrdersPerDay": 6.0,
                    "referenceOrdersPerDay": 5.0,
                    "referenceOrdersSource": "latest_matching_backtest.sbt_test.tradesPerYear=1250.0",
                }
            },
            generatedAt=datetime(2026, 6, 14, tzinfo=timezone.utc),
        )
    runner = object.__new__(StudioSimulationRunner)
    runner._repository = _SuggestedSweepRepository(
        {"ssim_root": root_request, "ssim_first": first_request, "ssim_current": current_request},
        report,
    )
    runner._studio_service = SimpleNamespace(_resolve_workflow_definition=lambda **_: workflow)

    preview = await runner.build_suggested_sweep_preview("ssim_current")

    assert preview["available"] is False
    assert preview["reason"] == "automatic_sweep_limit_reached"
    assert preview["candidates"] == []
    with pytest.raises(ValueError, match="Automatic suggested sweep limit reached"):
        await runner.rerun_with_suggested_sweep("ssim_current")


@pytest.mark.asyncio
async def test_recommendation_patch_does_not_default_missing_target_to_four() -> None:
    now = datetime(2026, 6, 15, tzinfo=timezone.utc)
    request = _request()
    report = StudioSimulationReportResponse(
        runId="ssim_missing_target",
        workflow={},
        window={},
        template={},
        verdict="watch",
        confidenceScore=0.62,
        signalDiagnostics={
            "metrics": {"avgSignalsPerDay": 8.2895},
            "candidateComparisons": [
                {
                    "experimentId": "system_trend_guardrail_adx_plus_2",
                    "avgSignalsPerDay": 8.2895,
                    "signalCount": 4210,
                }
            ],
        },
        riskDiagnostics={},
        exitDiagnostics={},
        orderDiagnostics={},
        generatedAt=now,
    )
    run = StudioSimulationRunSummary(
        runId="ssim_missing_target",
        workflowId="wf-test",
        workflowVersion=1,
        strategyName="TrendTracker",
        templateId="deployment_readiness",
        symbols=["MNQ"],
        timeframe="5m",
        timeframes=["5m"],
        startTime=request.start_time,
        endTime=request.end_time,
        status="completed",
        progress=1.0,
        createdAt=now,
        updatedAt=now,
    )
    workflow = SimpleNamespace(workflow_id="wf-test", nodes=[])
    runner = object.__new__(StudioSimulationRunner)
    runner._repository = _RecommendationPatchRepository(request, report, run)
    runner._studio_service = SimpleNamespace(_resolve_workflow_definition=lambda **_: workflow)

    patch = await runner.build_recommendation_patch("ssim_missing_target")

    assert patch.applicable is False
    assert patch.operations == []
    assert patch.patch == {}
    assert "order-frequency reference" in patch.reason
    assert "4.0" not in f"{patch.summary} {patch.reason}"
    assert runner._has_improving_applicable_candidate(request, workflow, report) is False


@pytest.mark.asyncio
async def test_recommendation_patch_validates_candidate_against_run_workflow_version() -> None:
    now = datetime(2026, 6, 15, tzinfo=timezone.utc)
    request = _request()
    request.optimization_objective = "increase_trade_count"
    request.template.parameter_sweep = {
        "enabled": True,
        "mode": "suggested_next_sweep",
        "candidates": [
            {
                "id": "suggested_faster_trend_confirmation",
                "nodeOverrides": {
                    "star_filtered_signal": {
                        "minBarsConfirm": 1,
                        "slopeLookback": 3,
                        "trendHystPct": 1.5,
                    }
                },
            }
        ],
    }
    report = StudioSimulationReportResponse(
        runId="ssim_versioned_patch",
        workflow={},
        window={},
        template={},
        verdict="watch",
        confidenceScore=0.62,
        signalDiagnostics={
            "metrics": {"avgSignalsPerDay": 8.2895},
            "candidateComparisons": [
                {
                    "experimentId": "suggested_faster_trend_confirmation",
                    "avgOrdersPerDay": 2.5538,
                    "comparable": True,
                }
            ],
        },
        riskDiagnostics={},
        exitDiagnostics={},
        orderDiagnostics={},
        activityDiagnostics={
            "orderActivity": {
                "avgOrdersPerDay": 2.5049,
                "referenceOrdersPerDay": 1.9238,
            }
        },
        generatedAt=now,
    )
    run = StudioSimulationRunSummary(
        runId="ssim_versioned_patch",
        workflowId="wf-test",
        workflowVersion=1,
        strategyName="TrendTracker",
        templateId="deployment_readiness",
        symbols=["MNQ"],
        timeframe="5m",
        timeframes=["5m"],
        startTime=request.start_time,
        endTime=request.end_time,
        status="completed",
        progress=1.0,
        createdAt=now,
        updatedAt=now,
    )
    versioned_workflow = SimpleNamespace(
        workflow_id="wf-test",
        nodes=[
            SimpleNamespace(
                node_id="actual_four_star_signal_filter",
                type="decision.signal_rule_engine",
                config={"strategyType": "mnq_trend_tracker_pro"},
            )
        ],
    )
    current_workflow = SimpleNamespace(
        workflow_id="wf-test",
        nodes=[
            SimpleNamespace(
                node_id="star_filtered_signal",
                type="decision.signal_rule_engine",
                config={"strategyType": "mnq_trend_tracker_pro"},
            )
        ],
    )

    class _VersionedWorkflowService:
        async def get_workflow_version_detail(self, workflow_id: str, version: int) -> SimpleNamespace:
            assert workflow_id == "wf-test"
            assert version == 1
            return SimpleNamespace(workflow=versioned_workflow)

        def _resolve_workflow_definition(self, **_: object) -> SimpleNamespace:
            return current_workflow

    runner = object.__new__(StudioSimulationRunner)
    runner._repository = _RecommendationPatchRepository(request, report, run)
    runner._studio_service = _VersionedWorkflowService()

    patch = await runner.build_recommendation_patch("ssim_versioned_patch")

    assert patch.applicable is False
    assert patch.operations == []
    assert "no applicable nodeOverrides" in patch.reason


def test_suggested_sweep_rerun_allows_only_parameter_sweep_changes() -> None:
    original = _request()
    original.template.stages = ["historical_data_load", "signal_replay", "parameter_sweep"]
    original.execution.initial_cash = 250000
    suggested = original.model_copy(deep=True)
    suggested.template.parameter_sweep = {
        "enabled": True,
        "mode": "suggested_next_sweep",
        "sourceRunId": "ssim_source",
        "candidates": [{"id": "candidate", "nodeOverrides": {"trend_guardrails": {"minAdx": 21}}}],
    }

    StudioSimulationRunner._assert_suggested_sweep_preserves_run_parameters(original, suggested)

    suggested_changed_window = original.model_copy(deep=True)
    suggested_changed_window.template.parameter_sweep = suggested.template.parameter_sweep
    suggested_changed_window.start_time = original.start_time - timedelta(days=30)

    with pytest.raises(ValueError, match="unexpected changes: startTime"):
        StudioSimulationRunner._assert_suggested_sweep_preserves_run_parameters(original, suggested_changed_window)

    suggested_changed_stage = original.model_copy(deep=True)
    suggested_changed_stage.template.parameter_sweep = suggested.template.parameter_sweep
    suggested_changed_stage.template.stages = [*original.template.stages, "extra_stage"]

    with pytest.raises(ValueError, match="unexpected changes: template"):
        StudioSimulationRunner._assert_suggested_sweep_preserves_run_parameters(original, suggested_changed_stage)


def test_runtime_risk_spec_max_order_quantity_blocks_signal_before_order_simulation() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.test",
            "enabled": True,
            "fallbackPolicy": {"whenRuleUnsupported": "reject_spec"},
            "rules": {
                "order": [
                    {
                        "ruleId": "max_order_quantity.default",
                        "type": "max_order_quantity",
                        "enabled": True,
                        "params": {"maxQuantity": 1},
                    }
                ]
            },
        },
    )

    risk_events = runner._build_risk_events([_signal()], "baseline", workflow, _request())
    allowed = runner._allowed_signals([_signal()], risk_events)

    assert risk_events[0]["decision"] == "block"
    assert risk_events[0]["source"] == "runtime_risk_spec"
    assert risk_events[0]["ruleResults"][0]["ruleId"] == "max_order_quantity.default"
    assert "exceeds max" in risk_events[0]["reasons"][0]
    assert allowed == []


def test_runtime_risk_spec_max_risk_per_trade_blocks_signal_with_stop_distance() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.test",
            "enabled": True,
            "fallbackPolicy": {"whenRuleUnsupported": "reject_spec"},
            "rules": {
                "order": [
                    {
                        "ruleId": "max_risk_per_trade.default",
                        "type": "max_risk_per_trade",
                        "enabled": True,
                        "params": {"maxRiskPerTrade": 10, "stopDistancePoints": 8, "pointValue": 2},
                    }
                ]
            },
        },
    )

    risk_events = runner._build_risk_events([_signal_with(quantity=1)], "baseline", workflow, _request())

    assert risk_events[0]["decision"] == "block"
    result = risk_events[0]["ruleResults"][0]
    assert result["ruleId"] == "max_risk_per_trade.default"
    assert result["metrics"]["estimatedRisk"] == 16
    assert result["metrics"]["maxRiskPerTrade"] == 10


def test_runtime_risk_spec_slippage_guard_uses_shared_runtime_inputs() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.test",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "slippage.default",
                        "type": "slippage_guard",
                        "enabled": True,
                        "params": {"maxSlippageTicks": 1},
                    }
                ]
            },
        },
    )

    risk_events = runner._build_risk_events(
        [_signal_with(estimatedSlippageTicks=2)],
        "baseline",
        workflow,
        _request(),
    )

    assert risk_events[0]["decision"] == "block"
    result = risk_events[0]["ruleResults"][0]
    assert result["ruleId"] == "slippage.default"
    assert result["metrics"]["slippageTicks"] == 2
    assert "OrderSpec/asset execution simulation" not in result.get("reason", "")


def test_runtime_risk_spec_max_risk_per_trade_uses_exit_engine_hard_stop_distance() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.test",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "max_risk_per_trade.default",
                        "type": "max_risk_per_trade",
                        "enabled": True,
                        "params": {"maxRiskPerTrade": 20, "pointValue": 2},
                    }
                ]
            },
        },
        {
            "schemaVersion": "ee.v2",
            "enabled": True,
            "strategyEESpec": {
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.fixed_points",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 8},
                        }
                    ],
                    "profit": [],
                    "time": [],
                    "state": [],
                }
            },
        },
    )

    risk_events = runner._build_risk_events([_signal_with(quantity=1)], "baseline", workflow, _request())

    assert risk_events[0]["decision"] == "allow"
    result = risk_events[0]["ruleResults"][0]
    assert result["ruleId"] == "max_risk_per_trade.default"
    assert result["metrics"]["estimatedRisk"] == 16


def test_runtime_risk_spec_max_risk_per_trade_uses_signal_rule_engine_atr_multiple() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.test",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "max_risk_per_trade.default",
                        "type": "max_risk_per_trade",
                        "enabled": True,
                        "params": {"maxRiskPerTrade": 20, "pointValue": 2},
                    }
                ]
            },
        },
        {
            "schemaVersion": "ee.v2",
            "enabled": True,
            "strategyEESpec": {
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"mode": "atr_multiple", "value": 1.25},
                        }
                    ],
                    "profit": [],
                    "time": [],
                    "state": [],
                }
            },
        },
    )

    risk_events = runner._build_risk_events([_signal_with(quantity=1, atr=4.0)], "baseline", workflow, _request())

    assert risk_events[0]["decision"] == "allow"
    result = risk_events[0]["ruleResults"][0]
    assert result["ruleId"] == "max_risk_per_trade.default"
    assert result["metrics"]["estimatedRisk"] == 10


def test_mnq_signal_rule_engine_replay_requires_dsl_not_trendtracker_strategy_type() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(220)
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="signal", type="decision.signal_rule_engine", config={"strategyType": "mnq_trend_tracker_pro"}),
            SimpleNamespace(node_id="ind_5m", type="feature.indicator_pack", config={"hmaLen": 10, "rsiLen": 5, "adxLen": 5, "adxSmooth": 5}),
        ]
    )
    replay_data = _ReplayData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=bars,
        subscriptions=[_BarSubscription(node_id=None, symbol="MNQ", timeframe="5m")],
        bars_by_key={("MNQ", "5m"): bars},
        bars_by_node={},
    )

    with pytest.raises(Exception, match="universe_spec|config.version|entryRules"):
        runner._compute_strategy_replay_signals(workflow, replay_data, request, "baseline")


def test_quadratic_projection_replay_requires_dsl_not_rule_engine_id() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(120)
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(
                node_id="quadratic_projection_feature_pack",
                type="feature.indicator_pack",
                config={
                    "featureSetId": "quadratic_projection_features",
                    "features": [
                        {"type": "quadratic_regression_projection", "params": {"lookback": 20, "projectionLength": 10, "weightStrength": 1}},
                        {"type": "regression_confidence", "params": {"threshold": 0.5}},
                        {"type": "ema", "params": {"length": 20}},
                        {"type": "candle_volume_delta", "params": {"lookback": 5}},
                        {"type": "atr_projection_bands", "params": {"atrLength": 14, "dynamicAtrLookback": 20, "volatilityFactorClampMin": 0.5, "volatilityFactorClampMax": 2}},
                    ],
                },
            ),
            SimpleNamespace(
                node_id="projection_signal_rules",
                type="decision.signal_rule_engine",
                config={
                    "ruleEngineId": "quadratic_projection_bias_rules",
                    "directions": ["long", "short"],
                    "confidenceThreshold": 0.5,
                },
            ),
        ]
    )
    replay_data = _ReplayData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=bars,
        subscriptions=[_BarSubscription(node_id=None, symbol="MNQ", timeframe="5m")],
        bars_by_key={("MNQ", "5m"): bars},
        bars_by_node={},
    )

    with pytest.raises(Exception, match="universe_spec|config.version|entryRules"):
        runner._compute_strategy_replay_signals(workflow, replay_data, request, "baseline")


def test_tension_flow_bos_replay_requires_signal_rule_dsl() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    start = datetime(2026, 1, 5, 14, 29, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    for index in range(90):
        if index == 0:
            open_price, close, high, low = 100.0, 100.0, 101.0, 99.0
        elif index < 45:
            price = 100.0 - index * 0.9
            open_price, close, high, low = price + 0.2, price, price + 0.7, price - 0.5
        elif index < 55:
            price = 60.0 + (index - 45) * 1.0
            open_price, close, high, low = price + 0.1, price, price + 0.4, price - 0.3
        elif index == 55:
            open_price, close, high, low = 66.0, 72.0, 126.0, 65.0
        elif index < 70:
            open_price = 72.0 + (index - 55) * 0.2
            close, high, low = open_price + 0.1, open_price + 0.4, open_price - 0.3
        else:
            open_price = 104.0 - (index - 70) * 0.2
            close = open_price - 0.1
            high, low = open_price + 0.3, close - 0.3
        bars.append({"timestamp": start + timedelta(minutes=index), "open": open_price, "high": high, "low": low, "close": close, "volume": 1000})
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(
                node_id="indicator_pack_tension_bos",
                type="feature.indicator_pack",
                config={
                    "timeframe": "1m",
                    "timezone": "America/New_York",
                    "indicators": [
                        {"name": "HMA", "length": 10},
                        {"name": "fair_price_929_body_midpoint", "captureTime": "09:29", "timezone": "America/New_York"},
                        {"name": "bos_structure", "structureLength": 5, "lookbackOffset": 1},
                    ],
                    "derivedFeatures": {
                        "stretchedBelowFairPrice": "deviationFromFairPrice <= -25.0",
                        "stretchedAboveFairPrice": "deviationFromFairPrice >= 25.0",
                        "longTensionFlow": "confirmed_close and hma50_slope > 0 and close_crosses_above_hma50 and not current_or_previous_hma_slope_flip",
                        "shortTensionFlow": "confirmed_close and hma50_slope < 0 and close_crosses_below_hma50 and not current_or_previous_hma_slope_flip",
                        "bosLongWithStretch": "bullishBos and close > open and stretchedBelowFairPrice",
                        "bosShortWithStretch": "bearishBos and close < open and stretchedAboveFairPrice",
                    },
                },
            ),
            SimpleNamespace(
                node_id="signal_rule_engine_combined",
                type="decision.signal_rule_engine",
                config={
                    "direction": "long_short",
                    "sessionFilter": {"enabled": True, "timezone": "America/New_York", "start": "09:29", "end": "11:00"},
                    "cooldown": {"enabled": True, "bars": 30},
                    "rules": {"long": {"action": "buy"}, "short": {"action": "sell"}},
                },
            ),
        ]
    )
    replay_data = _ReplayData(
        primary_symbol="MNQ",
        primary_timeframe="1m",
        primary_bars=bars,
        subscriptions=[_BarSubscription(node_id=None, symbol="MNQ", timeframe="1m")],
        bars_by_key={("MNQ", "1m"): bars},
        bars_by_node={},
    )

    with pytest.raises(Exception, match="universe_spec|config.version|entryRules"):
        runner._compute_strategy_replay_signals(workflow, replay_data, request, "baseline")


def test_mnq_signal_rule_engine_replay_does_not_emit_per_bar_same_direction_candidates() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(220)
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="signal", type="decision.signal_rule_engine", config={"strategyType": "mnq_trend_tracker_pro"}),
            SimpleNamespace(
                node_id="ind_5m",
                type="feature.indicator_pack",
                config={"hmaLen": 10, "rsiLen": 5, "adxLen": 5, "adxSmooth": 5},
            ),
        ]
    )
    replay_data = _ReplayData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=bars,
        subscriptions=[_BarSubscription(node_id=None, symbol="MNQ", timeframe="5m")],
        bars_by_key={("MNQ", "5m"): bars},
        bars_by_node={},
    )

    with pytest.raises(Exception, match="universe_spec|config.version|entryRules"):
        runner._compute_strategy_replay_signals(workflow, replay_data, request, "baseline")


def test_simulation_normalizes_workflow_signal_bar_time_before_generated_timestamp() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(5)
    generated_time = "2026-06-23T07:47:12.043319+00:00"
    row = {
        "timestamp": generated_time,
        "barTime": bars[2]["timestamp"].isoformat(),
        "symbol": "MNQ",
        "action": "OPEN",
        "side": "BUY",
        "referencePrice": 101.0,
    }

    signals = runner._normalize_signals([row], request, "baseline")

    assert len(signals) == 1
    assert signals[0]["timestamp"] == bars[2]["timestamp"].isoformat()
    assert runner._signals_align_to_replay_bars(signals, bars)


def test_flat_entry_filter_skips_same_direction_candidates_while_position_open() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(5)
    signals = [
        _signal_with(timestamp=bars[index]["timestamp"].isoformat(), action="BUY", side="BUY", price=100 + index, entryPrice=100 + index)
        for index in range(4)
    ]

    executable = runner._filter_flat_entry_signals(signals, bars, None, request)

    assert len(executable) == 1
    assert executable[0]["timestamp"] == bars[0]["timestamp"].isoformat()


def test_flat_entry_filter_ignores_opposite_signal_without_reverse_rule() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(5)
    signals = [
        _signal_with(timestamp=bars[0]["timestamp"].isoformat(), action="BUY", side="BUY", price=100, entryPrice=100),
        _signal_with(timestamp=bars[1]["timestamp"].isoformat(), action="SELL", side="SELL", price=99, entryPrice=99),
        _signal_with(timestamp=bars[2]["timestamp"].isoformat(), action="SELL", side="SELL", price=98, entryPrice=98),
    ]

    executable = runner._filter_flat_entry_signals(signals, bars, None, request)

    assert [signal["timestamp"] for signal in executable] == [bars[0]["timestamp"].isoformat()]


def test_flat_entry_filter_reverse_signal_policy_allows_same_bar_reversal() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(5)
    signals = [
        _signal_with(timestamp=bars[0]["timestamp"].isoformat(), action="BUY", side="BUY", price=100, entryPrice=100),
        _signal_with(timestamp=bars[1]["timestamp"].isoformat(), action="SELL", side="SELL", price=99, entryPrice=99),
    ]

    executable = runner._filter_flat_entry_signals(signals, bars, _reverse_signal_ee("close_immediately"), request)

    assert [signal["timestamp"] for signal in executable] == [
        bars[0]["timestamp"].isoformat(),
        bars[1]["timestamp"].isoformat(),
    ]


def test_flat_entry_filter_reverse_signal_ignore_policy_keeps_position_open() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(5)
    signals = [
        _signal_with(timestamp=bars[0]["timestamp"].isoformat(), action="BUY", side="BUY", price=100, entryPrice=100),
        _signal_with(timestamp=bars[1]["timestamp"].isoformat(), action="SELL", side="SELL", price=99, entryPrice=99),
    ]

    executable = runner._filter_flat_entry_signals(signals, bars, _reverse_signal_ee("ignore"), request)

    assert [signal["timestamp"] for signal in executable] == [bars[0]["timestamp"].isoformat()]


def test_trend_guardrail_uses_mtf_alignment_required_timeframes() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    bars_5m = _bars(40, start=start, step=timedelta(minutes=5), base=100)
    bars_1h = _bars(20, start=start, step=timedelta(hours=1), base=100)
    bars_1d = _bars(20, start=start - timedelta(days=19), step=timedelta(days=1), base=100)
    for bars in (bars_1h, bars_1d):
        for index, bar in enumerate(bars):
            close = 100.0 + float(index * index)
            bar["open"] = close - 0.5
            bar["high"] = close + 1.0
            bar["low"] = close - 1.0
            bar["close"] = close
    replay_data = _ReplayData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=bars_5m,
        subscriptions=[
            _BarSubscription(node_id=None, symbol="MNQ", timeframe="5m"),
            _BarSubscription(node_id="bars_1h", symbol="MNQ", timeframe="1h"),
            _BarSubscription(node_id="bars_1d", symbol="MNQ", timeframe="1d"),
        ],
        bars_by_key={("MNQ", "5m"): bars_5m, ("MNQ", "1h"): bars_1h, ("MNQ", "1d"): bars_1d},
        bars_by_node={"bars_1h": bars_1h, "bars_1d": bars_1d},
    )
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="signal", type="decision.signal_rule_engine", config={"strategyType": "mnq_trend_tracker_pro"}),
            SimpleNamespace(
                node_id="guardrails",
                type="risk.trend_guardrails",
                config={
                    "minAdx": 20,
                    "requireMtfAlignment": True,
                    "mtfAlignment": {"requiredTimeframes": ["1h", "1d"]},
                },
            ),
            SimpleNamespace(node_id="ind_1h", type="feature.indicator_pack", config={"timeframe": "1h", "hmaLen": 8}),
            SimpleNamespace(node_id="ind_1d", type="feature.indicator_pack", config={"timeframe": "1d", "hmaLen": 8}),
        ]
    )

    risk = runner._evaluate_trend_guardrail_for_signal(
        workflow,
        replay_data,
        "BUY",
        (start + timedelta(hours=19)).isoformat(),
        130.0,
        30.0,
    )

    assert risk["decision"] == "allow"
    assert risk["ruleResults"]["mtf_alignment"] == "pass"
    assert risk["diagnostics"]["higherTimeframeBiases"] == ["long", "long"]


def test_trend_guardrail_missing_htf_is_node_property_driven() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    bars_5m = _bars(40, start=start, step=timedelta(minutes=5), base=100)
    replay_data = _ReplayData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=bars_5m,
        subscriptions=[
            _BarSubscription(node_id=None, symbol="MNQ", timeframe="5m"),
            _BarSubscription(node_id="bars_1h", symbol="MNQ", timeframe="1h"),
        ],
        bars_by_key={("MNQ", "5m"): bars_5m, ("MNQ", "1h"): []},
        bars_by_node={"bars_1h": []},
    )
    guardrail = SimpleNamespace(
        node_id="guardrails",
        type="risk.trend_guardrails",
        config={
            "minAdx": 20,
            "requireMtfAlignment": True,
            "blockOnMissingHtf": True,
            "mtfAlignment": {"requiredTimeframes": ["1h"]},
        },
    )
    workflow = SimpleNamespace(nodes=[guardrail])

    blocked = runner._evaluate_trend_guardrail_for_signal(
        workflow,
        replay_data,
        "BUY",
        (start + timedelta(hours=2)).isoformat(),
        130.0,
        30.0,
    )
    assert blocked["decision"] == "block"
    assert blocked["ruleResults"]["mtf_alignment"] == "missing"
    assert blocked["diagnostics"]["higherTimeframeBiases"] == [None]

    guardrail.config["blockOnMissingHtf"] = False
    allowed = runner._evaluate_trend_guardrail_for_signal(
        workflow,
        replay_data,
        "BUY",
        (start + timedelta(hours=2)).isoformat(),
        130.0,
        30.0,
    )
    assert allowed["decision"] != "block"
    assert allowed["diagnostics"]["higherTimeframeBiases"] == [None]


def test_signal_rule_engine_replay_precomputes_mtf_trend_context(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    bars_5m = _bars(80, start=start, step=timedelta(minutes=5), base=100)
    bars_1h = _bars(30, start=start - timedelta(hours=10), step=timedelta(hours=1), base=100)
    bars_1d = _bars(30, start=start - timedelta(days=29), step=timedelta(days=1), base=100)
    replay_data = _ReplayData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=bars_5m,
        subscriptions=[
            _BarSubscription(node_id=None, symbol="MNQ", timeframe="5m"),
            _BarSubscription(node_id="bars_1h", symbol="MNQ", timeframe="1h"),
            _BarSubscription(node_id="bars_1d", symbol="MNQ", timeframe="1d"),
        ],
        bars_by_key={("MNQ", "5m"): bars_5m, ("MNQ", "1h"): bars_1h, ("MNQ", "1d"): bars_1d},
        bars_by_node={"bars_1h": bars_1h, "bars_1d": bars_1d},
    )
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="signal", type="decision.signal_rule_engine", config={"strategyType": "mnq_trend_tracker_pro"}),
            SimpleNamespace(
                node_id="guardrails",
                type="risk.trend_guardrails",
                config={"minAdx": 10, "requireMtfAlignment": True, "mtfAlignment": {"requiredTimeframes": ["1h", "1d"]}},
            ),
            SimpleNamespace(node_id="ind_5m", type="feature.indicator_pack", config={"hmaLen": 10, "rsiLen": 5, "adxLen": 5, "adxSmooth": 5}),
            SimpleNamespace(node_id="ind_1h", type="feature.indicator_pack", config={"timeframe": "1h", "hmaLen": 8}),
            SimpleNamespace(node_id="ind_1d", type="feature.indicator_pack", config={"timeframe": "1d", "hmaLen": 8}),
        ]
    )
    calls: list[int] = []

    def fake_compute_trend_bias_series(bars: list[dict[str, object]], config: dict[str, object]) -> list[SimpleNamespace]:
        calls.append(len(bars))
        return [
            SimpleNamespace(timestamp=bar["timestamp"], bias="long")
            for bar in bars
            if bar.get("timestamp") is not None
        ]

    monkeypatch.setattr(simulation_runner_module, "_shared_compute_trend_bias_series", fake_compute_trend_bias_series)
    with pytest.raises(Exception, match="universe_spec|config.version|entryRules"):
        runner._compute_strategy_replay_signals(workflow, replay_data, request, "baseline")
    assert calls == []


def test_runtime_risk_spec_daily_trade_limit_blocks_after_configured_count() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.test",
            "enabled": True,
            "rules": {
                "preEntry": [
                    {
                        "ruleId": "daily_trade_limit.default",
                        "type": "daily_trade_limit",
                        "enabled": True,
                        "params": {"maxTradesPerDay": 1},
                    }
                ]
            },
        },
    )
    signals = [
        _signal_with(timestamp="2026-04-27T04:35:00+00:00"),
        _signal_with(timestamp="2026-04-27T04:40:00+00:00"),
    ]

    risk_events = runner._build_risk_events(signals, "baseline", workflow, _request())

    assert [event["decision"] for event in risk_events] == ["allow", "block"]
    assert risk_events[1]["ruleResults"][0]["metrics"]["currentTradesForDay"] == 1


def test_runtime_risk_spec_time_window_gate_blocks_outside_window() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "preEntry": [
                    {
                        "ruleId": "time_window.rth",
                        "type": "time_window_gate",
                        "enabled": True,
                        "params": {"startTime": "14:30", "endTime": "21:00"},
                    }
                ]
            },
        },
    )

    risk_events = runner._build_risk_events([_signal_with(timestamp="2026-04-27T04:35:00+00:00")], "baseline", workflow, _request())

    assert risk_events[0]["decision"] == "block"
    assert risk_events[0]["ruleResults"][0]["ruleId"] == "time_window.rth"
    assert "outside allowed" in risk_events[0]["reasons"][0]


def test_runtime_risk_spec_cooldown_after_order_blocks_repeated_signal() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "cooldown.default",
                        "type": "cooldown_after_order",
                        "enabled": True,
                        "params": {"cooldownSeconds": 600},
                    }
                ]
            },
        },
    )
    signals = [
        _signal_with(timestamp="2026-04-27T14:35:00+00:00"),
        _signal_with(timestamp="2026-04-27T14:40:00+00:00"),
    ]

    risk_events = runner._build_risk_events(signals, "baseline", workflow, _request())

    assert [event["decision"] for event in risk_events] == ["allow", "block"]
    assert risk_events[1]["ruleResults"][0]["metrics"]["elapsedSeconds"] == 300


def test_runtime_risk_spec_max_open_positions_blocks_after_allowed_signal() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "position": [
                    {
                        "ruleId": "position.max_open",
                        "type": "max_open_positions",
                        "enabled": True,
                        "params": {"maxOpenPositions": 1},
                    }
                ]
            },
        },
    )
    signals = [
        _signal_with(symbol="MNQ", timestamp="2026-04-27T14:35:00+00:00", quantity=1),
        _signal_with(symbol="MES", timestamp="2026-04-27T14:40:00+00:00", quantity=1),
    ]

    risk_events = runner._build_risk_events(signals, "baseline", workflow, _request())

    assert [event["decision"] for event in risk_events] == ["allow", "block"]
    result = risk_events[1]["ruleResults"][0]
    assert result["ruleId"] == "position.max_open"
    assert result["metrics"]["currentOpenPositions"] == 1
    assert result["metrics"]["proposedOpenPositions"] == 2


def test_runtime_risk_spec_max_symbol_position_uses_adjusted_quantity_for_replay_position() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "position": [
                    {
                        "ruleId": "position.max_symbol",
                        "type": "max_symbol_position",
                        "enabled": True,
                        "params": {"maxSymbolPosition": 2},
                    }
                ]
            },
        },
    )
    signals = [
        _signal_with(symbol="MNQ", timestamp="2026-04-27T14:35:00+00:00", quantity=1),
        _signal_with(symbol="MNQ", timestamp="2026-04-27T14:40:00+00:00", quantity=4, riskAdjustedQuantity=1),
        _signal_with(symbol="MNQ", timestamp="2026-04-27T14:45:00+00:00", quantity=4, riskAdjustedQuantity=1),
    ]

    risk_events = runner._build_risk_events(signals, "baseline", workflow, _request())

    assert [event["decision"] for event in risk_events] == ["allow", "allow", "block"]
    second = risk_events[1]["ruleResults"][0]["metrics"]
    third = risk_events[2]["ruleResults"][0]["metrics"]
    assert second["quantity"] == pytest.approx(1)
    assert second["proposedPosition"] == pytest.approx(2)
    assert third["currentPosition"] == pytest.approx(2)
    assert third["proposedPosition"] == pytest.approx(3)


@pytest.mark.asyncio
async def test_runtime_risk_spec_reduce_on_risk_score_degrades_order_quantity() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True, "defaults": {"orderType": "market"}},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "position": [
                    {
                        "ruleId": "position.reduce_risk_score",
                        "type": "reduce_on_risk_score",
                        "enabled": True,
                        "params": {
                            "degradeThreshold": 0.7,
                            "blockThreshold": 0.9,
                            "degradePositionMultiplier": 0.25,
                        },
                    }
                ]
            },
        },
    )
    signal = _signal_with(riskScore=0.8, quantity=4)

    risk_events = runner._build_risk_events([signal], "baseline", workflow, _request())
    allowed = runner._allowed_signals([signal], risk_events)
    order_events = await runner._build_order_events("ssim_test", allowed, _request(), workflow, "baseline")

    assert risk_events[0]["decision"] == "degrade"
    assert risk_events[0]["ruleResults"][0]["ruleId"] == "position.reduce_risk_score"
    assert risk_events[0]["adjustments"]["effectiveQuantity"] == 1
    assert allowed[0]["riskAdjustedQuantity"] == 1
    assert order_events[0]["quantity"] == 1
    assert asset_service.requests[0].trade_candidate["quantity"] == 1


@pytest.mark.asyncio
async def test_runtime_risk_spec_entry_location_degrade_reduces_order_simulation_quantity() -> None:
    asset_service = _CapturingAssetSimulationService()
    runner = _runner(asset_service)
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True, "defaults": {"orderType": "market"}},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "preEntry": [
                    {
                        "ruleId": "entry_location.default",
                        "type": "entry_location_gate",
                        "enabled": True,
                        "params": {
                            "referencePrice": 100,
                            "degradeDistancePoints": 2,
                            "maxDistancePoints": 10,
                            "degradePositionMultiplier": 0.25,
                        },
                    }
                ]
            },
        },
    )
    signal = _signal_with(price=105, entryPrice=105, quantity=4)

    risk_events = runner._build_risk_events([signal], "baseline", workflow, _request())
    allowed = runner._allowed_signals([signal], risk_events)
    order_events = await runner._build_order_events("ssim_test", allowed, _request(), workflow, "baseline")

    assert risk_events[0]["decision"] == "degrade"
    assert risk_events[0]["adjustments"]["effectiveQuantity"] == 1
    assert allowed[0]["riskAdjustedQuantity"] == 1
    assert order_events[0]["quantity"] == 1
    assert asset_service.requests[0].trade_candidate["quantity"] == 1


def test_runtime_risk_spec_account_daily_loss_is_not_evaluated_without_pnl_input() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "account": [
                    {
                        "ruleId": "account.daily_max_loss",
                        "type": "daily_max_loss",
                        "enabled": True,
                        "params": {"dailyMaxLoss": 500},
                    }
                ]
            },
        },
    )

    risk_events = runner._build_risk_events([_signal()], "baseline", workflow, _request())

    assert risk_events[0]["decision"] == "allow"
    assert risk_events[0]["ruleResults"][0]["decision"] == "not_evaluated"
    assert "PnL input unavailable" in risk_events[0]["ruleResults"][0]["reason"]


def test_runtime_risk_spec_position_lifecycle_rules_use_shared_runtime_inputs() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "position": [
                    {
                        "ruleId": "position.max_unrealized_loss",
                        "type": "max_unrealized_loss",
                        "enabled": True,
                        "params": {"maxUnrealizedLoss": 500},
                    },
                    {
                        "ruleId": "position.max_age",
                        "type": "max_position_age",
                        "enabled": True,
                        "params": {"maxAgeMinutes": 30},
                    },
                ]
            },
        },
    )
    signal = _signal_with(
        unrealizedPnl=-750,
        entryTimestamp="2026-04-27T14:00:00+00:00",
        timestamp="2026-04-27T14:45:00+00:00",
    )

    risk_events = runner._build_risk_events([signal], "baseline", workflow, _request())

    assert risk_events[0]["decision"] == "block"
    assert [result["decision"] for result in risk_events[0]["ruleResults"]] == ["block", "block"]
    assert risk_events[0]["ruleResults"][0]["ruleId"] == "position.max_unrealized_loss"
    assert risk_events[0]["ruleResults"][1]["metrics"]["positionAgeSeconds"] == 2700


def test_runtime_risk_spec_account_rules_use_shared_runtime_inputs() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    workflow = _workflow(
        {"schemaVersion": "order.v2", "enabled": True},
        {
            "schemaVersion": "risk.v2",
            "enabled": True,
            "rules": {
                "account": [
                    {
                        "ruleId": "account.max_drawdown",
                        "type": "max_drawdown",
                        "enabled": True,
                        "params": {"maxDrawdownPct": 0.1},
                    },
                    {
                        "ruleId": "account.global_halt",
                        "type": "global_halt",
                        "enabled": True,
                        "params": {},
                    },
                ]
            },
        },
    )
    signal = _signal_with(drawdownPct=0.12, globalHaltActive=True)

    risk_events = runner._build_risk_events([signal], "baseline", workflow, _request())

    assert risk_events[0]["decision"] == "block"
    assert [result["decision"] for result in risk_events[0]["ruleResults"]] == ["block", "block"]
    assert "drawdown" in risk_events[0]["ruleResults"][0]["reason"]
    assert risk_events[0]["ruleResults"][1]["metrics"]["globalHaltActive"] is True


def test_trade_ledger_closes_trade_and_computes_performance() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    signal = _signal_with(timestamp="2026-04-13T14:00:00+00:00", price=100.0, entryPrice=100.0, quantity=2)
    order_events = [
        {
            "experimentId": "baseline",
            "timestamp": signal["timestamp"],
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 2,
            "status": "simulated",
            "orderType": "MKT",
            "timeInForce": "DAY",
            "entryPrice": 100.0,
            "orderPricing": {"effectiveEntryPrice": 100.0},
            "assetSimulation": {"summary": {"expected_slippage": 1.0, "fill_prob_30s": 0.95, "p_loss": 0.1}},
        }
    ]
    bars = [
        {"timestamp": "2026-04-13T14:00:00+00:00", "close": 100.0},
        {"timestamp": "2026-04-13T14:05:00+00:00", "close": 102.0},
    ]

    trades = runner._build_trade_events([signal], order_events, "baseline", bars, None, request)
    metrics = runner._trade_metrics(trades, request)

    assert len(trades) == 1
    assert trades[0]["exitReason"] == "end_of_window"
    assert trades[0]["grossPnl"] == 8.0
    assert trades[0]["commission"] == 2.48
    assert trades[0]["pnl"] == 5.52
    assert metrics["closedTrades"] == 1
    assert metrics["totalPnl"] == 5.52
    assert metrics["winRate"] == 1.0
    assert metrics["tradesPerYear"] == 252.0


def test_trade_ledger_uses_ee_stop_and_take_profit_targets() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    ee_spec = {
        "schemaVersion": "ee.v2",
        "strategyEESpec": {
            "layers": {
                "risk": [
                    {
                        "ruleId": "hard_stop.fixed_points",
                        "layer": "risk",
                        "type": "hard_stop",
                        "enabled": True,
                        "params": {"points": 10},
                    }
                ],
                "profit": [
                    {
                        "ruleId": "take_profit.rr",
                        "layer": "profit",
                        "type": "take_profit",
                        "enabled": True,
                        "params": {"rr": 1},
                    }
                ],
                "protective": [],
                "time": [],
                "portfolio": [],
            }
        },
    }
    parsed_ee = simulation_runner_module.ExitEngineSpec.model_validate(ee_spec)
    signals = [
        _signal_with(timestamp="2026-04-13T14:00:00+00:00", price=100.0, entryPrice=100.0, quantity=1),
        _signal_with(timestamp="2026-04-13T14:10:00+00:00", price=112.0, entryPrice=112.0, quantity=1),
    ]
    order_events = [
        {
            "experimentId": "baseline",
            "timestamp": signal["timestamp"],
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1,
            "status": "simulated",
            "orderType": "MKT",
            "timeInForce": "DAY",
            "entryPrice": signal["entryPrice"],
            "orderPricing": {"effectiveEntryPrice": signal["entryPrice"]},
            "assetSimulation": {"summary": {"expected_slippage": 1.0, "fill_prob_30s": 0.95, "p_loss": 0.1}},
        }
        for signal in signals
    ]
    bars = [
        {"timestamp": "2026-04-13T14:00:00+00:00", "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0},
        {"timestamp": "2026-04-13T14:05:00+00:00", "open": 100.0, "high": 111.0, "low": 99.0, "close": 110.0},
        {"timestamp": "2026-04-13T14:10:00+00:00", "open": 112.0, "high": 112.0, "low": 112.0, "close": 112.0},
        {"timestamp": "2026-04-13T14:15:00+00:00", "open": 112.0, "high": 123.0, "low": 111.0, "close": 122.0},
    ]

    trades = runner._build_trade_events(signals, order_events, "baseline", bars, parsed_ee, request)

    assert [trade["exitReason"] for trade in trades] == ["take_profit_rr", "take_profit_rr"]
    assert [trade["exitPrice"] for trade in trades] == [110.0, 122.0]


def test_trade_ledger_opposite_signal_is_ignored_without_reverse_rule() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = [
        {"timestamp": "2026-04-13T14:00:00+00:00", "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0},
        {"timestamp": "2026-04-13T14:05:00+00:00", "open": 99.0, "high": 99.0, "low": 99.0, "close": 99.0},
        {"timestamp": "2026-04-13T14:10:00+00:00", "open": 98.0, "high": 98.0, "low": 98.0, "close": 98.0},
        {"timestamp": "2026-04-13T14:15:00+00:00", "open": 97.0, "high": 97.0, "low": 97.0, "close": 97.0},
    ]
    signals = [
        _signal_with(timestamp="2026-04-13T14:00:00+00:00", action="BUY", side="BUY", price=100.0, entryPrice=100.0),
        _signal_with(timestamp="2026-04-13T14:05:00+00:00", action="SELL", side="SELL", price=99.0, entryPrice=99.0),
        _signal_with(timestamp="2026-04-13T14:10:00+00:00", action="SELL", side="SELL", price=98.0, entryPrice=98.0),
    ]
    order_events = [
        {
            "experimentId": "baseline",
            "timestamp": "2026-04-13T14:00:00+00:00",
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1,
            "status": "simulated",
            "orderType": "MKT",
            "timeInForce": "DAY",
            "entryPrice": 100.0,
            "orderPricing": {"effectiveEntryPrice": 100.0},
            "assetSimulation": {},
        },
        {
            "experimentId": "baseline",
            "timestamp": "2026-04-13T14:10:00+00:00",
            "symbol": "MNQ",
            "side": "SELL",
            "quantity": 1,
            "status": "simulated",
            "orderType": "MKT",
            "timeInForce": "DAY",
            "entryPrice": 98.0,
            "orderPricing": {"effectiveEntryPrice": 98.0},
            "assetSimulation": {},
        },
    ]

    trades = runner._build_trade_events(signals, order_events, "baseline", bars, None, request)

    assert [trade["side"] for trade in trades] == ["LONG"]
    assert trades[0]["entryTime"] == "2026-04-13T14:00:00+00:00"
    assert trades[0]["exitReason"] == "end_of_window"


def test_trade_ledger_reverse_signal_policy_closes_and_reopens_same_bar() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = [
        {"timestamp": "2026-04-13T14:00:00+00:00", "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0},
        {"timestamp": "2026-04-13T14:05:00+00:00", "open": 99.0, "high": 99.0, "low": 99.0, "close": 99.0},
        {"timestamp": "2026-04-13T14:10:00+00:00", "open": 98.0, "high": 98.0, "low": 98.0, "close": 98.0},
    ]
    signals = [
        _signal_with(timestamp="2026-04-13T14:00:00+00:00", action="BUY", side="BUY", price=100.0, entryPrice=100.0),
        _signal_with(timestamp="2026-04-13T14:05:00+00:00", action="SELL", side="SELL", price=99.0, entryPrice=99.0),
    ]
    order_events = [
        {
            "experimentId": "baseline",
            "timestamp": signal["timestamp"],
            "symbol": "MNQ",
            "side": signal["side"],
            "quantity": 1,
            "status": "simulated",
            "orderType": "MKT",
            "timeInForce": "DAY",
            "entryPrice": signal["entryPrice"],
            "orderPricing": {"effectiveEntryPrice": signal["entryPrice"]},
            "assetSimulation": {},
        }
        for signal in signals
    ]

    trades = runner._build_trade_events(signals, order_events, "baseline", bars, _reverse_signal_ee("close_immediately"), request)

    assert [trade["side"] for trade in trades] == ["LONG", "SHORT"]
    assert [trade["entryTime"] for trade in trades] == [
        "2026-04-13T14:00:00+00:00",
        "2026-04-13T14:05:00+00:00",
    ]
    assert trades[0]["exitReason"] == "reverse_signal"
    assert trades[0]["exitTime"] == "2026-04-13T14:05:00+00:00"


def test_exit_events_pass_atr_to_ee_for_trailing_atr_rules() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    ee_spec = {
        "schemaVersion": "ee.v2",
        "strategyEESpec": {
            "layers": {
                "risk": [
                    {
                        "ruleId": "hard_stop.atr_multiple",
                        "layer": "risk",
                        "type": "hard_stop",
                        "enabled": True,
                        "params": {"value": 1, "atrPeriod": 1},
                    }
                ],
                "profit": [
                    {
                        "ruleId": "take_profit.rr",
                        "layer": "profit",
                        "type": "take_profit",
                        "enabled": True,
                        "params": {"rr": 2},
                    },
                    {
                        "ruleId": "trailing_stop.atr",
                        "layer": "profit",
                        "type": "trailing_stop",
                        "enabled": True,
                        "params": {"activateAtRR": 1, "atrMultiple": 0.5, "monotonic": True},
                    },
                ],
                "protective": [],
                "time": [],
                "portfolio": [],
            }
        },
    }
    parsed_ee = simulation_runner_module.ExitEngineSpec.model_validate(ee_spec)
    signals = [_signal_with(timestamp="2026-04-13T14:05:00+00:00", price=100.0, entryPrice=100.0)]
    bars = [
        {"timestamp": "2026-04-13T14:00:00+00:00", "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0},
        {"timestamp": "2026-04-13T14:05:00+00:00", "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0},
        {"timestamp": "2026-04-13T14:10:00+00:00", "open": 100.0, "high": 102.0, "low": 101.0, "close": 102.0},
        {"timestamp": "2026-04-13T14:15:00+00:00", "open": 102.0, "high": 103.0, "low": 102.0, "close": 103.0},
    ]

    events = runner._build_exit_events(signals, "baseline", bars, parsed_ee)
    actions = [
        (
            event["decision"]["action"]["type"],
            event["decision"]["source"]["ruleId"],
            event["decision"]["explanation"]["initialRiskPoints"],
        )
        for event in events
    ]

    assert actions[0] == ("PLACE_STOP", "hard_stop.atr_multiple", 1.0)
    assert ("MOVE_STOP", "trailing_stop.atr", 1.0) in actions


def test_runtime_ee_priority_strips_signal_embedded_exit_targets() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    ee_spec = simulation_runner_module.ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "enabled": True,
            "strategyEESpec": {
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"mode": "atr_multiple", "value": 2, "unit": "atr", "atrPeriod": 1},
                        }
                    ],
                    "profit": [],
                    "state": [],
                }
            },
        }
    )
    signal = _signal_with(
        stopLoss=99.0,
        takeProfits=[102.0],
        takeProfit=102.0,
        atrMultiple=1.3,
        riskAdjustedQuantity=1,
    )

    [normalized] = runner._apply_runtime_exit_priority([signal], ee_spec)
    attached_orders = runner._attached_order_plan({}, normalized, quantity=1, entry_price=100.0)

    assert normalized["exitPrioritySource"] == "runtime_ee_spec"
    assert "stopLoss" not in normalized
    assert "takeProfits" not in normalized
    assert "atrMultiple" not in normalized
    assert attached_orders == []


def test_trade_ledger_uses_runtime_ee_stop_distance() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    signal = _signal_with(timestamp="2026-04-13T14:05:00+00:00", price=100.0, entryPrice=100.0)
    order_events = [
        {
            "experimentId": "baseline",
            "timestamp": signal["timestamp"],
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1,
            "status": "simulated",
            "orderType": "MKT",
            "timeInForce": "DAY",
            "entryPrice": signal["entryPrice"],
            "orderPricing": {"effectiveEntryPrice": signal["entryPrice"]},
            "assetSimulation": {},
        }
    ]
    bars = [
        {"timestamp": "2026-04-13T14:00:00+00:00", "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0},
        {"timestamp": "2026-04-13T14:05:00+00:00", "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0},
        {"timestamp": "2026-04-13T14:10:00+00:00", "open": 100.0, "high": 100.5, "low": 98.5, "close": 99.0},
        {"timestamp": "2026-04-13T14:15:00+00:00", "open": 99.0, "high": 101.0, "low": 99.0, "close": 101.0},
    ]

    def ee_spec(multiplier: float):
        return simulation_runner_module.ExitEngineSpec.model_validate(
            {
                "schemaVersion": "ee.v2",
                "strategyEESpec": {
                    "layers": {
                        "risk": [
                            {
                                "ruleId": "hard_stop.atr_multiple",
                                "layer": "risk",
                                "type": "hardStop",
                                "enabled": True,
                                "params": {"mode": "atr_multiple", "value": multiplier, "unit": "atr", "atrPeriod": 1},
                            }
                        ],
                        "profit": [],
                        "state": [],
                    }
                },
            }
        )

    tight = runner._build_trade_events([signal], order_events, "tight", bars, ee_spec(1.0), request)
    wide = runner._build_trade_events([signal], order_events, "wide", bars, ee_spec(2.0), request)

    assert tight[0]["exitReason"] == "stop_loss"
    assert wide[0]["exitReason"] == "end_of_window"


def test_trade_and_exit_events_precompute_ee_atr_once(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    ee_spec = {
        "schemaVersion": "ee.v2",
        "strategyEESpec": {
            "layers": {
                "risk": [
                    {
                        "ruleId": "hard_stop.atr_multiple",
                        "layer": "risk",
                        "type": "hard_stop",
                        "enabled": True,
                        "params": {"value": 1, "atrPeriod": 1},
                    }
                ],
                "profit": [],
                "protective": [],
                "time": [],
                "portfolio": [],
            }
        },
    }
    parsed_ee = simulation_runner_module.ExitEngineSpec.model_validate(ee_spec)
    signal = _signal_with(timestamp="2026-04-13T14:05:00+00:00", price=100.0, entryPrice=100.0)
    order_events = [
        {
            "experimentId": "baseline",
            "timestamp": signal["timestamp"],
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1,
            "status": "simulated",
            "orderType": "MKT",
            "timeInForce": "DAY",
            "entryPrice": signal["entryPrice"],
            "orderPricing": {"effectiveEntryPrice": signal["entryPrice"]},
            "assetSimulation": {},
        }
    ]
    bars = [
        {"timestamp": "2026-04-13T14:00:00+00:00", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
        {"timestamp": "2026-04-13T14:05:00+00:00", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
        {"timestamp": "2026-04-13T14:10:00+00:00", "open": 100.0, "high": 102.0, "low": 100.0, "close": 101.0},
    ]
    calls = 0

    def fake_estimate_ee_atr_series(_bars: list[dict[str, object]], _ee_spec: object) -> list[float | None]:
        nonlocal calls
        calls += 1
        return [None, 1.0, 1.0]

    monkeypatch.setattr(simulation_runner_module, "estimate_ee_atr_series", fake_estimate_ee_atr_series)

    runner._build_exit_events([signal], "baseline", bars, parsed_ee)
    runner._build_trade_events([signal], order_events, "baseline", bars, parsed_ee, request)

    assert calls == 2


@pytest.mark.parametrize(
    ("parameter_sweep", "message"),
    [
        ("not-json-object", "Input should be a valid dictionary"),
        ({"enabled": True, "candidates": "not-array"}, "parameterSweep.candidates must be an array"),
        ({"enabled": True, "candidates": ["bad"]}, "parameterSweep.candidates\\[0\\] must be an object"),
        ({"enabled": True, "candidates": [{"id": "   "}]}, "parameterSweep.candidates\\[0\\].id must not be blank"),
        (
            {"enabled": True, "candidates": [{"id": "bad", "nodeOverrides": []}]},
            "parameterSweep.candidates\\[0\\].nodeOverrides must be an object",
        ),
        (
            {"enabled": True, "candidates": [{"id": "bad", "nodeOverrides": {"": {"minScore": 5}}}]},
            "parameterSweep.candidates\\[0\\].nodeOverrides contains a blank node id",
        ),
        (
            {"enabled": True, "candidates": [{"id": "bad", "nodeOverrides": {"node": "bad"}}]},
            "parameterSweep.candidates\\[0\\].nodeOverrides.node must be an object",
        ),
        (
            {"enabled": True, "candidates": [{"id": "bad", "runtimeSpecOverrides": {"badSpec": {}}}]},
            "parameterSweep.candidates\\[0\\].runtimeSpecOverrides contains unsupported key badSpec",
        ),
    ],
)
def test_parameter_sweep_candidates_reject_invalid_shapes(parameter_sweep: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        StudioSimulationRunCreateRequest.model_validate(_request_payload(parameterSweep=parameter_sweep))


@pytest.mark.parametrize("objective", ["increase_trade_count", "decrease_trade_count"])
def test_trade_count_objectives_require_target_signals_per_day(objective: str) -> None:
    missing_target_payload = _request_payload()
    missing_target_payload["optimizationObjective"] = objective
    with pytest.raises(ValueError, match="targetSignalsPerDay is required"):
        StudioSimulationRunCreateRequest.model_validate(missing_target_payload)

    valid_payload = _request_payload(parameterSweep={"enabled": True, "targetSignalsPerDay": 3, "candidates": []})
    valid_payload["optimizationObjective"] = objective
    request = StudioSimulationRunCreateRequest.model_validate(
        valid_payload
    )
    assert request.template.parameter_sweep["targetSignalsPerDay"] == 3


def test_non_trade_count_objective_allows_omitting_target_signals_per_day() -> None:
    payload = _request_payload()
    payload["optimizationObjective"] = "optimize_risk_rules"
    request = StudioSimulationRunCreateRequest.model_validate(payload)
    assert "targetSignalsPerDay" not in request.template.parameter_sweep
