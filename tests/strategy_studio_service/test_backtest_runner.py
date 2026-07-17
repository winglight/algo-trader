from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import pytest

from src.common.node_semantics_registry import BUSINESS_NODE_SEMANTICS
from src.common.ee_engine import EEContext, EEPosition
from src.common.schemas.strategy_spec import ExitEngineSpec
from src.common.strategy_semantics import evaluate_volatility_range_gate
from src.common.strategy_semantics.indicators import atr_series as shared_atr_series
from src.strategy_studio_service.monte_carlo_runner import StudioMonteCarloRunner
from src.strategy_studio_service.monte_carlo_inputs import build_backtest_monte_carlo_input
from src.strategy_studio_service.monte_carlo_schemas import StudioMonteCarloAnalysisCreateRequest
from src.strategy_studio_service.simulation_schemas import StudioSimulationRunCreateRequest
from src.strategy_studio_service.backtest_runner import StudioBacktestRunner, _BacktestMarketData, _BarSubscription, _FAST_SIGNAL_WORKFLOW_NODE_TYPES, _OpenPosition, _ReplaySession
from src.strategy_studio_service.backtest_schemas import (
    StudioBacktestBatchCreateRequest,
    StudioBacktestCompareRequest,
    StudioBacktestReportResponse,
    StudioBacktestReportSummaryResponse,
    StudioBacktestRunCreateRequest,
    StudioBacktestRunSummary,
    StudioBacktestTradeRecord,
)
from src.strategy_studio_service.schemas import StrategyStudioWorkflowDefinition, StrategyStudioWorkflowNode
from src.strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine, WorkflowExecutionContext


def _request(start: datetime) -> StudioBacktestRunCreateRequest:
    return StudioBacktestRunCreateRequest(
        workflowId="mnq_5m_buy_the_dip_mean_reversion",
        symbols=["MNQ"],
        timeframe="5m",
        startTime=start,
        endTime=start + timedelta(days=1),
    )


def test_backtest_create_request_accepts_post_run_monte_carlo_config() -> None:
    request = StudioBacktestRunCreateRequest.model_validate(
        {
            "workflowId": "wf_test",
            "symbols": ["MNQ"],
            "timeframe": "5m",
            "startTime": "2026-01-01T00:00:00Z",
            "endTime": "2026-01-02T00:00:00Z",
            "postRunAnalyses": {
                "monteCarlo": {
                    "enabled": True,
                    "seed": 7,
                    "iterationCount": 300,
                    "stress": {"slippageTicks": [0, 2]},
                }
            },
        }
    )

    assert request.post_run_analyses.monte_carlo.enabled is True
    assert request.post_run_analyses.monte_carlo.seed == 7
    assert request.post_run_analyses.monte_carlo.iteration_count == 300
    assert request.post_run_analyses.monte_carlo.stress["slippageTicks"] == [0, 2]


def test_backtest_runner_applies_node_overrides_without_mutating_workflow() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-node-overrides",
        name="Node Overrides",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="coded_signal",
                type="decision.coded_signal",
                title="Coded Signal",
                config={"parameters": {"fast": 12, "slow": 26}, "entryFunction": "generate_signal"},
            )
        ],
    )

    patched = StudioBacktestRunner._apply_node_overrides(
        workflow,
        {"coded_signal": {"parameters": {"fast": 8, "slow": 21}}},
    )

    assert workflow.nodes[0].config["parameters"] == {"fast": 12, "slow": 26}
    assert patched.nodes[0].config["entryFunction"] == "generate_signal"
    assert patched.nodes[0].config["parameters"] == {"fast": 8, "slow": 21}


def test_signal_cache_key_includes_workflow_content() -> None:
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    request.workflow_version = 1
    workflow_a = StrategyStudioWorkflowDefinition(
        workflowId=request.workflow_id,
        name="Cache Key",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="coded_signal",
                type="decision.coded_signal",
                title="Coded Signal",
                config={"sourceCode": "def generate_signal(): return 'a'"},
            )
        ],
    )
    workflow_b = workflow_a.model_copy(deep=True)
    workflow_b.nodes[0].config["sourceCode"] = "def generate_signal(): return 'b'"
    runner = object.__new__(StudioBacktestRunner)

    key_a = runner._signal_cache_key(workflow_a, request)
    key_b = runner._signal_cache_key(workflow_b, request)

    assert key_a != key_b


def test_backtest_resolves_persisted_workflow_snapshot_when_store_misses() -> None:
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    request.workflow_id = "agent-draft-ac9ad842dc"
    request.workflow_snapshot = StrategyStudioWorkflowDefinition(
        workflowId=request.workflow_id,
        name="Agent Draft Snapshot",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            )
        ],
    )

    def _resolve_workflow_definition(**kwargs):
        assert kwargs["workflow_id"] == request.workflow_id
        inline = kwargs["inline_workflow"]
        if inline is None:
            raise KeyError(request.workflow_id)
        return inline

    runner = object.__new__(StudioBacktestRunner)
    runner._studio_service = SimpleNamespace(_resolve_workflow_definition=_resolve_workflow_definition)

    workflow = asyncio.run(runner._resolve_backtest_workflow(request))

    assert workflow.workflow_id == request.workflow_id
    assert workflow.name == "Agent Draft Snapshot"


def test_backtest_resolves_selected_workflow_version_detail() -> None:
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    request.workflow_id = "wf-versioned"
    request.workflow_version = 3
    version_workflow = StrategyStudioWorkflowDefinition(
        workflowId=request.workflow_id,
        name="Versioned Workflow V3",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            )
        ],
    )
    calls: list[tuple[str, int]] = []

    async def _get_workflow_version_detail(workflow_id: str, version: int):
        calls.append((workflow_id, version))
        return SimpleNamespace(workflow=version_workflow)

    def _resolve_workflow_definition(**_kwargs):
        raise AssertionError("selected workflowVersion must resolve through version detail")

    runner = object.__new__(StudioBacktestRunner)
    runner._studio_service = SimpleNamespace(
        get_workflow_version_detail=_get_workflow_version_detail,
        _resolve_workflow_definition=_resolve_workflow_definition,
    )

    workflow = asyncio.run(runner._resolve_backtest_workflow(request))

    assert workflow.workflow_id == request.workflow_id
    assert workflow.name == "Versioned Workflow V3"
    assert calls == [("wf-versioned", 3)]


def test_get_run_request_payload_returns_prefillable_request() -> None:
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    summary = StudioBacktestRunSummary(
        runId="sbt_failed",
        workflowId=request.workflow_id,
        strategyName="Failed Backtest",
        symbols=request.symbols,
        timeframe=request.timeframe,
        timeframes=request.timeframes,
        eeVariantId="trail_atr",
        status="failed",
        progress=1.0,
        createdAt=datetime.now(UTC),
        updatedAt=datetime.now(UTC),
        error="Workflow did not produce vectorized signal rows for the requested backtest.",
    )
    runner = object.__new__(StudioBacktestRunner)
    runner._runs = {"sbt_failed": SimpleNamespace(request=request, summary=summary)}

    payload = runner.get_run_request_payload("sbt_failed")

    assert payload["workflowId"] == request.workflow_id
    assert payload["symbols"] == ["MNQ"]
    assert payload["exitEngine"]["source"] == "spec"


def test_apply_signal_uses_risk_adjusted_quantity_for_position_size() -> None:
    runner = object.__new__(StudioBacktestRunner)
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    state = SimpleNamespace(request=request, markers=[], bars=[])
    bar = {"timestamp": datetime(2026, 1, 1, 14, 35, tzinfo=UTC)}

    position, cash = StudioBacktestRunner._apply_signal(
        runner,
        state=state,
        signal={"action": "BUY", "quantity": 4, "riskAdjustedQuantity": 1},
        bar=bar,
        bar_index=0,
        fill_price=100.0,
        cash=10_000.0,
        position=None,
        ee_spec=None,
        ee_atr=None,
        point_value=2.0,
    )

    assert cash == pytest.approx(10_000.0)
    assert position is not None
    assert position.quantity == pytest.approx(1)


def test_backtest_runner_concurrency_env_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRATEGY_STUDIO_BACKTEST_CONCURRENCY", "4")
    assert StudioBacktestRunner._configured_concurrency() == 4

    monkeypatch.setenv("STRATEGY_STUDIO_BACKTEST_CONCURRENCY", "999")
    assert StudioBacktestRunner._configured_concurrency() == 8

    monkeypatch.setenv("STRATEGY_STUDIO_BACKTEST_CONCURRENCY", "invalid")
    assert StudioBacktestRunner._configured_concurrency() == 1


def _report_for_evaluation(
    *,
    total_pnl: float,
    profit_factor: float,
    max_drawdown_pct: float,
    trade_count: int,
    first_trade_delay_days: int = 1,
) -> StudioBacktestReportResponse:
    start = datetime(2020, 6, 1, tzinfo=UTC)
    trades = [
        StudioBacktestTradeRecord(
            tradeId=f"trade_{index + 1}",
            symbol="SPY",
            side="LONG",
            quantity=100,
            entryTime=start + timedelta(days=first_trade_delay_days, hours=index),
            entryPrice=100.0,
            exitTime=start + timedelta(days=first_trade_delay_days, hours=index + 1),
            exitPrice=101.0,
            pnl=10.0,
            exitReason="test_exit",
            holdingSeconds=3600.0,
        )
        for index in range(trade_count)
    ]
    return StudioBacktestReportResponse(
        runId="sbt_eval",
        workflow={"workflowId": "wf_eval", "name": "Eval"},
        window={"startTime": start.isoformat(), "endTime": (start + timedelta(days=365)).isoformat()},
        universe={"symbols": ["SPY"], "timeframe": "1h"},
        execution={"totalPnl": total_pnl, "maxDrawdownPct": max_drawdown_pct},
        orders={"total": trade_count * 2},
        trades={"total": trade_count, "profitFactor": profit_factor, "winRate": 0.6},
        exitEngine={"variantId": "fixed"},
        request={},
        curves={},
        chart={},
        tradeList=trades,
        logs=[],
        notes=[],
        generatedAt=start,
    )


def test_backtest_result_evaluation_passes_profitable_active_run() -> None:
    report = _report_for_evaluation(
        total_pnl=1200.0,
        profit_factor=1.4,
        max_drawdown_pct=0.08,
        trade_count=35,
    )

    evaluation = StudioBacktestRunner._evaluate_backtest_result(report)

    assert evaluation["passed"] is True
    assert evaluation["reasons"] == []


def test_backtest_result_evaluation_rejects_bad_or_stale_run() -> None:
    report = _report_for_evaluation(
        total_pnl=-10.0,
        profit_factor=0.9,
        max_drawdown_pct=0.2,
        trade_count=2,
        first_trade_delay_days=150,
    )

    evaluation = StudioBacktestRunner._evaluate_backtest_result(report)

    assert evaluation["passed"] is False
    assert any("trades <" in reason for reason in evaluation["reasons"])
    assert any("totalPnl <=" in reason for reason in evaluation["reasons"])
    assert any("firstTradeEntryTime more than" in reason for reason in evaluation["reasons"])


def test_simulation_create_request_accepts_post_run_monte_carlo_stress_config() -> None:
    request = StudioSimulationRunCreateRequest.model_validate(
        {
            "workflowId": "wf_test",
            "symbols": ["MNQ"],
            "timeframe": "5m",
            "startTime": "2026-01-01T00:00:00Z",
            "endTime": "2026-01-02T00:00:00Z",
            "postRunAnalyses": {
                "monteCarloStress": {
                    "enabled": True,
                    "seed": 11,
                    "iterationCount": 500,
                    "stress": {"commissionMultipliers": [1, 2]},
                }
            },
        }
    )

    assert request.post_run_analyses.monte_carlo_stress.enabled is True
    assert request.post_run_analyses.monte_carlo_stress.seed == 11
    assert request.post_run_analyses.monte_carlo_stress.iteration_count == 500
    assert request.post_run_analyses.monte_carlo_stress.stress["commissionMultipliers"] == [1, 2]


def test_simulation_create_request_enables_monte_carlo_stress_by_default() -> None:
    request = StudioSimulationRunCreateRequest.model_validate(
        {
            "workflowId": "wf_test",
            "symbols": ["MNQ"],
            "timeframe": "5m",
            "startTime": "2026-01-01T00:00:00Z",
            "endTime": "2026-01-02T00:00:00Z",
        }
    )

    assert request.post_run_analyses.monte_carlo_stress.enabled is True
    assert request.post_run_analyses.monte_carlo_stress.profile == "execution_readiness"


def test_order_spec_exit_protection_uses_common_runner_plan_in_backtest() -> None:
    runner = object.__new__(StudioBacktestRunner)

    plan = StudioBacktestRunner._order_runner_exit_plan(
        runner,
        order_spec={
            "schemaVersion": "order.v2",
            "orderSpecId": "spec_runner_bt",
            "capabilities": {
                "allowedOrderTypes": ["MKT", "LMT"],
                "brokerSupportsStopOrders": False,
                "brokerSupportsTakeProfitOrders": False,
            },
            "defaults": {"orderType": "limit", "timeInForce": "DAY"},
            "exitProtection": {
                "enabled": True,
                "tickSize": 0.25,
                "trigger": {"mode": "pre_cross", "preExitTicks": 4},
                "execution": {
                    "primaryOrderType": "LMT",
                    "maxInitialSlippageTicks": 8,
                    "retry": {"enabled": True, "timeoutMs": 750, "maxAttempts": 3, "widenTicksPerAttempt": 4},
                    "marketFallback": {"enabled": False, "requiresHumanReview": True},
                },
            },
        },
        signal={
            "id": "bt_signal_1",
            "symbol": "MNQ",
            "action": "SELL",
            "positionSide": "LONG",
            "targetStopPrice": 30931.5,
            "triggerPrice": 30929.25,
            "bid": 30914.0,
            "ask": 30914.25,
            "reason": "current_stop_crossed",
        },
        quantity=4,
        price=30929.25,
    )

    assert plan is not None
    assert plan["runtimeAdapter"] == "backtest"
    assert plan["status"] == "planned"
    assert plan["orderType"] == "LMT"
    assert plan["limitPrice"] == 30929.5
    assert plan["targetStopPrice"] == 30931.5
    assert plan["trace"]["max_initial_slippage_ticks"] == 8.0


def test_order_spec_exit_protection_backtest_retry_without_fallback_keeps_position_open() -> None:
    runner = object.__new__(StudioBacktestRunner)

    fill_price, plan = StudioBacktestRunner._resolve_order_runner_backtest_fill(
        runner,
        order_spec={
            "schemaVersion": "order.v2",
            "orderSpecId": "spec_runner_retry",
            "capabilities": {"allowedOrderTypes": ["MKT", "LMT"]},
            "defaults": {"orderType": "limit", "timeInForce": "DAY"},
            "exitProtection": {
                "enabled": True,
                "tickSize": 0.25,
                "trigger": {"mode": "pre_cross", "preExitTicks": 4},
                "execution": {
                    "primaryOrderType": "LMT",
                    "maxInitialSlippageTicks": 8,
                    "retry": {"enabled": True, "timeoutMs": 100, "maxAttempts": 2, "widenTicksPerAttempt": 4},
                    "marketFallback": {"enabled": False, "requiresHumanReview": True},
                },
            },
        },
        signal={
            "id": "bt_signal_retry",
            "symbol": "MNQ",
            "action": "SELL",
            "positionSide": "LONG",
            "targetStopPrice": 30931.5,
            "triggerPrice": 30929.25,
            "bid": 30920.0,
            "ask": 30920.25,
        },
        quantity=4,
        price=30929.25,
        bar={"high": 30928.0, "low": 30910.0, "close": 30929.25},
    )

    assert fill_price is None
    assert plan is not None
    assert plan["status"] == "rejected"
    assert plan["reason"] == "retry_exhausted_without_fallback"
    assert plan["filled"] is False
    assert plan["attempts"] == 2


def test_order_spec_exit_protection_backtest_market_fallback_can_fill_after_retries() -> None:
    runner = object.__new__(StudioBacktestRunner)

    fill_price, plan = StudioBacktestRunner._resolve_order_runner_backtest_fill(
        runner,
        order_spec={
            "schemaVersion": "order.v2",
            "orderSpecId": "spec_runner_fallback",
            "capabilities": {"allowedOrderTypes": ["MKT", "LMT"]},
            "defaults": {"orderType": "limit", "timeInForce": "DAY"},
            "exitProtection": {
                "enabled": True,
                "tickSize": 0.25,
                "trigger": {"mode": "pre_cross", "preExitTicks": 4},
                "execution": {
                    "primaryOrderType": "LMT",
                    "maxInitialSlippageTicks": 8,
                    "retry": {"enabled": True, "timeoutMs": 100, "maxAttempts": 2, "widenTicksPerAttempt": 4},
                    "marketFallback": {"enabled": True, "requiresHumanReview": False, "liveApproval": True},
                },
            },
        },
        signal={
            "id": "bt_signal_fallback",
            "symbol": "MNQ",
            "action": "SELL",
            "positionSide": "LONG",
            "targetStopPrice": 30931.5,
            "triggerPrice": 30929.25,
            "bid": 30920.0,
            "ask": 30920.25,
        },
        quantity=4,
        price=30929.25,
        bar={"high": 30928.0, "low": 30910.0, "close": 30929.25},
    )

    assert fill_price == 30929.25
    assert plan is not None
    assert plan["status"] == "planned"
    assert plan["orderType"] == "MKT"
    assert plan["fallbackUsed"] is True
    assert plan["filled"] is True
    assert plan["attempts"] == 3
    assert plan["realizedSlippageTicks"] == 9.0


@pytest.mark.asyncio
async def test_backtest_completion_callback_failure_is_logged_without_raising() -> None:
    runner = object.__new__(StudioBacktestRunner)
    logs: list[tuple[str, str, dict[str, object]]] = []

    async def _append_log(_run_id: str, level: str, message: str, context: dict[str, object]) -> None:
        logs.append((level, message, context))

    async def _callback(_run_id: str, _request: StudioBacktestRunCreateRequest) -> None:
        raise RuntimeError("mc queue unavailable")

    runner._completion_callback = _callback
    runner._append_log = _append_log

    await StudioBacktestRunner._run_completion_callback(runner, "sbt_done", _request(datetime(2026, 1, 1, tzinfo=UTC)))

    assert logs == [
        (
            "warning",
            "Post-run analysis scheduling failed",
            {"error": "mc queue unavailable", "analysis": "monte_carlo"},
        )
    ]


def _trade(sequence: int, pnl: float, *, holding_seconds: float | None = None) -> StudioBacktestTradeRecord:
    timestamp = datetime(2024, 8, 26, 13, sequence, tzinfo=UTC)
    return StudioBacktestTradeRecord(
        tradeId=f"trade_{sequence:04d}",
        symbol="MNQ",
        side="LONG",
        quantity=1,
        entryTime=timestamp,
        entryPrice=19_500 + sequence,
        exitTime=timestamp + timedelta(minutes=5),
        exitPrice=19_510 + sequence,
        pnl=pnl,
        exitReason="stop_loss",
        holdingSeconds=holding_seconds if holding_seconds is not None else float(sequence * 60),
        mae=float(sequence),
        mfe=float(sequence * 2),
    )


def test_get_trades_page_sorts_full_result_before_pagination() -> None:
    runner = object.__new__(StudioBacktestRunner)
    runner.get_trades = lambda _run_id: [_trade(1, 10), _trade(2, -5), _trade(3, 30)]  # type: ignore[method-assign]

    items, total = StudioBacktestRunner.get_trades_page(
        runner,
        "run_1",
        offset=0,
        limit=2,
        sort_by="pnl",
        sort_order="desc",
    )

    assert total == 3
    assert [item.trade_id for item in items] == ["trade_0003", "trade_0001"]


def test_get_trades_page_rejects_unsupported_sort_field() -> None:
    runner = object.__new__(StudioBacktestRunner)
    runner.get_trades = lambda _run_id: [_trade(1, 10)]  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="unsupported_trade_sort"):
        StudioBacktestRunner.get_trades_page(runner, "run_1", sort_by="raw")


def _run_summary(
    run_id: str,
    *,
    workflow_id: str,
    status: str = "completed",
    symbols: list[str] | None = None,
    created_at: datetime,
) -> StudioBacktestRunSummary:
    return StudioBacktestRunSummary(
        runId=run_id,
        workflowId=workflow_id,
        strategyName=workflow_id,
        symbols=symbols or ["MNQ"],
        timeframe="5m",
        status=status,
        progress=1.0,
        createdAt=created_at,
        updatedAt=created_at,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("worker_active", "expected_status", "persisted"),
    [(True, "running", False), (False, "failed", True)],
)
async def test_load_persisted_running_backtest_reconciles_worker_ownership(
    worker_active: bool,
    expected_status: str,
    persisted: bool,
) -> None:
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    summary = _run_summary(
        "sbt_recovery",
        workflow_id=request.workflow_id,
        status="running",
        created_at=request.start_time,
    )
    saved: list[str] = []

    class _Repository:
        async def load_states(self):
            return [(request, summary)]

    class _StudioService:
        async def is_worker_pool_job_active(self, job_type: str, run_id: str) -> bool:
            assert (job_type, run_id) == ("backtests", "sbt_recovery")
            return worker_active

    async def _persist(run_id: str) -> None:
        saved.append(run_id)

    runner = object.__new__(StudioBacktestRunner)
    runner._repository = _Repository()
    runner._studio_service = _StudioService()
    runner._runs = {}
    runner._persist_run_now = _persist  # type: ignore[method-assign]

    await runner._load_persisted_runs()

    recovered = runner._runs["sbt_recovery"].summary
    assert recovered.status == expected_status
    assert saved == (["sbt_recovery"] if persisted else [])
    if worker_active:
        assert recovered.error is None
    else:
        assert recovered.error == "No active worker owns the persisted running backtest after service restart."


def test_list_runs_page_filters_before_pagination() -> None:
    runner = object.__new__(StudioBacktestRunner)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    request = _request(base)
    runner._runs = {
        "old_mnq": SimpleNamespace(
            request=request,
            summary=_run_summary("old_mnq", workflow_id="wf_a", symbols=["MNQ"], created_at=base),
        ),
        "new_es": SimpleNamespace(
            request=request,
            summary=_run_summary("new_es", workflow_id="wf_a", symbols=["ES"], created_at=base + timedelta(minutes=2)),
        ),
        "new_mnq": SimpleNamespace(
            request=request,
            summary=_run_summary("new_mnq", workflow_id="wf_a", symbols=["MNQ"], created_at=base + timedelta(minutes=1)),
        ),
    }

    items, total = StudioBacktestRunner.list_runs_page(
        runner,
        workflow_id="wf_a",
        symbol="MNQ",
        page=1,
        page_size=1,
    )

    assert total == 2
    assert [item.run_id for item in items] == ["new_mnq"]


@pytest.mark.asyncio
async def test_list_runs_page_async_uses_repository_pagination() -> None:
    runner = object.__new__(StudioBacktestRunner)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    expected = _run_summary("repo_page", workflow_id="wf_a", symbols=["MNQ"], created_at=base)

    class _Repository:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def list_runs_page(self, **kwargs: object) -> tuple[list[StudioBacktestRunSummary], int]:
            self.calls.append(dict(kwargs))
            return [expected], 123

    repository = _Repository()
    runner._repository = repository
    runner._runs = {
        "memory_item_should_not_be_scanned": SimpleNamespace(
            request=_request(base),
            summary=_run_summary("memory_item_should_not_be_scanned", workflow_id="wf_a", created_at=base),
        )
    }

    items, total = await StudioBacktestRunner.list_runs_page_async(
        runner,
        workflow_id="wf_a",
        status="completed",
        symbol="MNQ",
        page=2,
        page_size=10,
    )

    assert total == 123
    assert items == [expected]
    assert repository.calls == [
        {
            "workflow_id": "wf_a",
            "status": "completed",
            "symbol": "MNQ",
            "tenant_id": None,
            "user_id": None,
            "page": 2,
            "page_size": 10,
        }
    ]


def test_backtest_fast_signal_path_business_node_allowlist_is_explicit() -> None:
    assert _FAST_SIGNAL_WORKFLOW_NODE_TYPES & set(BUSINESS_NODE_SEMANTICS) == {
        "decision.signal_rule_engine",
        "execution.trade_signal_batch",
        "risk.signal_guardrails",
        "risk.trend_guardrails",
        "risk.volatility_range_gate",
    }


def test_backtest_fast_signal_path_routes_unsupported_business_nodes_to_full_workflow() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars()
    sentinel = [{"timestamp": bars[0]["timestamp"], "action": "BUY"}]
    calls = {"full": 0}

    def _full_workflow_rows(*_args, **_kwargs):
        calls["full"] += 1
        return sentinel

    runner._try_compute_full_workflow_signal_rows = _full_workflow_rows  # type: ignore[method-assign]

    signals = runner._try_compute_fast_signals(
        SimpleNamespace(
            nodes=[
                SimpleNamespace(type="feature.indicator_pack", config={"hmaLen": 21, "rsiLen": 14}),
                SimpleNamespace(type="decision.signal_rule_engine", config={"strategyType": "trendtracker_2_pro"}),
                SimpleNamespace(type="exit.ee_rule", config={"ruleId": "hard_stop.fixed_points", "type": "hard_stop.fixed_points"}),
            ]
        ),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert calls["full"] == 1
    assert signals is sentinel


def _buy_the_dip_workflow(direction: str = "long_only") -> SimpleNamespace:
    return SimpleNamespace(
        nodes=[
            SimpleNamespace(
                type="feature.indicator_pack",
                config={"hmaLen": 21, "rsiLen": 14, "atrLen": 14},
            ),
            SimpleNamespace(
                type="decision.signal_rule_engine",
                config={
                    "strategyType": "mnq_5m_buy_the_dip_mean_reversion",
                    "direction": direction,
                },
            ),
        ]
    )


def _signal_rule_dsl_config(direction: str = "long_short") -> dict[str, object]:
    return {
        "version": "signal_rule_engine.dsl.v1",
        "direction": direction,
        "combine": "all",
        "entryRules": [
            {
                "id": "close_above_open",
                "side": "long",
                "left": {"type": "bar", "field": "close"},
                "operator": "gt",
                "right": {"type": "bar", "field": "open"},
            }
        ],
        "exitRules": [],
    }


def _generic_signal_workflow(config: Mapping[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        nodes=[
            SimpleNamespace(
                node_id="mnq_5m_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 300},
            ),
            SimpleNamespace(
                type="feature.indicator_pack",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            SimpleNamespace(
                type="decision.signal_rule_engine",
                config=config or _signal_rule_dsl_config(),
            ),
            SimpleNamespace(
                type="execution.trade_signal_batch",
                config={"publishable": True},
            ),
        ]
    )


def _quadratic_projection_workflow() -> SimpleNamespace:
    return SimpleNamespace(
        nodes=[
            SimpleNamespace(
                node_id="mnq_5m_market_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 300},
            ),
            SimpleNamespace(
                node_id="quadratic_projection_feature_pack",
                type="feature.indicator_pack",
                config={
                    "featureSetId": "quadratic_projection_features",
                    "timeframe": "5m",
                    "features": [
                        {"key": "weighted_quadratic_regression_projection", "type": "quadratic_regression_projection", "params": {"lookback": 20, "projectionLength": 10, "weightStrength": 1}},
                        {"key": "projection_confidence", "type": "regression_confidence", "params": {"threshold": 0.5}},
                        {"key": "ema_trend_filter", "type": "ema", "params": {"length": 20}},
                        {"key": "volume_delta_confirmation", "type": "candle_volume_delta", "params": {"lookback": 5}},
                        {"key": "atr_confidence_bands", "type": "atr_projection_bands", "params": {"atrLength": 14, "dynamicAtrLookback": 20, "volatilityFactorClampMin": 0.5, "volatilityFactorClampMax": 2}},
                    ],
                },
            ),
            SimpleNamespace(
                node_id="projection_signal_rules",
                type="decision.signal_rule_engine",
                config={
                    "ruleEngineId": "quadratic_projection_bias_rules",
                    "schemaVersion": "signal_rule_engine.config.v2",
                    "directions": ["long", "short"],
                    "confidenceThreshold": 0.5,
                },
            ),
            SimpleNamespace(
                node_id="trade_signal_batch_output",
                type="execution.trade_signal_batch",
                config={"publishable": True},
            ),
        ]
    )


def _combined_rsi_pivot_reversal_workflow(*, include_signal_guardrails: bool = False) -> SimpleNamespace:
    nodes = [
        SimpleNamespace(
            node_id="mnq_5m_bars",
            type="source.market_bars",
            enabled=True,
            config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 300},
        ),
        SimpleNamespace(
            node_id="intraday_indicator_features",
            type="feature.indicator_pack",
            enabled=True,
            config={"hmaLen": 21, "rsiLen": 14, "atrLen": 14, "adxLen": 14, "adxSmooth": 14},
        ),
        SimpleNamespace(
            node_id="rsi_pivot_reversal_rules",
            type="decision.signal_rule_engine",
            enabled=True,
            config={"strategyType": "combined_rsi_pivot_reversal", "direction": "long_short"},
        ),
    ]
    if include_signal_guardrails:
        nodes.append(
            SimpleNamespace(
                node_id="signal_guardrails",
                type="risk.signal_guardrails",
                enabled=True,
                config={"maxPositions": 1, "allowNewPositions": True},
            ),
        )
    return SimpleNamespace(
        nodes=nodes,
        execution_profile=SimpleNamespace(subscription_targets=[]),
    )


def _tension_flow_bos_workflow() -> SimpleNamespace:
    return SimpleNamespace(
        nodes=[
            SimpleNamespace(
                node_id="market_bars_mnq_1m",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1m"},
            ),
            SimpleNamespace(
                node_id="indicator_pack_tension_bos",
                type="feature.indicator_pack",
                config={
                    "timeframe": "1m",
                    "timezone": "America/New_York",
                    "indicators": [
                        {"name": "HMA", "length": 10, "source": "close"},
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
                    "schemaVersion": "signal_rule_engine.v2",
                    "direction": "long_short",
                    "sessionFilter": {"enabled": True, "timezone": "America/New_York", "start": "09:29", "end": "11:00"},
                    "cooldown": {"enabled": True, "bars": 30, "scope": "any_combined_signal"},
                    "rules": {
                        "long": {"action": "buy", "all": ["longTensionFlow", "bosLongWithStretch", "same_bar(longTensionFlow, bosLongWithStretch)", "confirmed_close", "sessionFilter.passed", "cooldown.passed"]},
                        "short": {"action": "sell", "all": ["shortTensionFlow", "bosShortWithStretch", "same_bar(shortTensionFlow, bosShortWithStretch)", "confirmed_close", "sessionFilter.passed", "cooldown.passed"]},
                    },
                },
            ),
            SimpleNamespace(node_id="trade_signal_batch_output", type="execution.trade_signal_batch", config={}),
        ],
        execution_profile=SimpleNamespace(subscription_targets=[]),
    )


def _tension_flow_bos_bars() -> list[dict[str, object]]:
    start = datetime(2026, 1, 5, 14, 29, tzinfo=UTC)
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
        bars.append(
            {
                "timestamp": start + timedelta(minutes=index),
                "open": open_price,
                "high": high,
                "low": low,
                "close": close,
                "volume": 1000,
            }
        )
    return bars


def _dip_bars(count: int = 80) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    for index in range(count):
        price = 100.0 + (index % 2) * 0.05 if index < 50 else 100.0 - ((index - 49) * 0.8)
        timestamp = start + timedelta(minutes=5 * index)
        rows.append(
            {
                "timestamp": timestamp,
                "open": price + 0.2,
                "high": price + 0.4,
                "low": price - 0.4,
                "close": price,
                "volume": 1000,
            }
        )
    return rows


def _uptrend_bars(count: int = 80) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    for index in range(count):
        price = 100.0 + (index * 0.35 if index >= 20 else (index % 2) * 0.05)
        timestamp = start + timedelta(minutes=5 * index)
        rows.append(
            {
                "timestamp": timestamp,
                "open": price - 0.2,
                "high": price + 0.4,
                "low": price - 0.4,
                "close": price,
                "volume": 1000,
            }
        )
    return rows


def _downtrend_bars(count: int = 80, minutes: int = 60) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    for index in range(count):
        price = 150.0 - index * 0.5
        timestamp = start + timedelta(minutes=minutes * index)
        rows.append(
            {
                "timestamp": timestamp,
                "open": price + 0.2,
                "high": price + 0.4,
                "low": price - 0.4,
                "close": price,
                "volume": 1000,
            }
        )
    return rows


def test_legacy_buy_the_dip_strategy_type_uses_full_workflow_rows() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _dip_bars()
    expected = [None] * len(bars)
    runner._try_compute_full_workflow_signal_rows = lambda *_args, **_kwargs: expected  # type: ignore[method-assign]

    signals = runner._try_compute_fast_signals(
        _buy_the_dip_workflow(),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert signals == expected


def test_unknown_signal_rule_engine_strategy_uses_exact_workflow_rows() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars()
    sentinel = [{"timestamp": bars[0]["timestamp"], "action": "SELL", "reason": "workflow_exact"}]
    calls = {"full": 0}

    def _full_workflow_rows(*_args, **_kwargs):
        calls["full"] += 1
        return sentinel

    runner._try_compute_full_workflow_signal_rows = _full_workflow_rows  # type: ignore[method-assign]

    signals = runner._try_compute_fast_signals(
        _generic_signal_workflow(),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert calls["full"] == 1
    assert signals is sentinel


def test_full_workflow_empty_signal_contract_replays_as_all_hold() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(3)
    workflow = SimpleNamespace(nodes=[])
    request = _request(bars[0]["timestamp"])  # type: ignore[arg-type]

    class _Engine:
        async def run(self, *_args, **_kwargs) -> SimpleNamespace:
            return SimpleNamespace(
                status="completed",
                output={"type": "trade_signal_batch", "data": {"signals": [], "runtimeSignals": [], "latestSignal": None}},
            )

    runner._studio_service = SimpleNamespace(_workflow_engine=_Engine())

    assert runner._try_compute_full_workflow_signal_rows(workflow, bars, request) == [None, None, None]


def test_full_workflow_failure_includes_failed_node_context() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(3)
    workflow = SimpleNamespace(nodes=[])
    request = _request(bars[0]["timestamp"])  # type: ignore[arg-type]

    class _Engine:
        async def run(self, *_args, **_kwargs) -> SimpleNamespace:
            return SimpleNamespace(
                status="failed",
                error="Invalid derived feature `opening_reversal_window` expression: Unknown feature `time` in derived expression.",
                node_runs=[
                    SimpleNamespace(
                        status="failed",
                        nodeId="price-action-reversal-features",
                        nodeType="feature.indicator_pack",
                        error="Invalid derived feature `opening_reversal_window` expression: Unknown feature `time` in derived expression.",
                    )
                ],
            )

    runner._studio_service = SimpleNamespace(_workflow_engine=_Engine())

    with pytest.raises(
        ValueError,
        match=r"node price-action-reversal-features \(feature\.indicator_pack\) failed: .*Unknown feature `time`",
    ):
        runner._try_compute_full_workflow_signal_rows(workflow, bars, request)


def test_empty_historical_window_is_skippable_for_virtual_backtest_chunks() -> None:
    assert StudioBacktestRunner._is_empty_historical_window_error(
        ValueError("No cached bars for symbol 'MNQ' using timeframe 'bar_1m'.")
    )
    assert StudioBacktestRunner._is_empty_historical_window_error(
        ValueError("No historical bars available for MNQ 1m in the requested date range.")
    )
    assert not StudioBacktestRunner._is_empty_historical_window_error(ValueError("Workflow graph is invalid."))


def test_empty_historical_window_detection_supports_storage_errors() -> None:
    class _StorageError(RuntimeError):
        pass

    assert StudioBacktestRunner._is_empty_historical_window_error(
        _StorageError("No cached bars for symbol 'MNQ' using timeframe 'bar_1m'.")
    )


def test_multi_timeframe_virtual_chunks_align_to_largest_bar_boundary() -> None:
    runner = object.__new__(StudioBacktestRunner)
    request = _request(datetime(2025, 1, 2, 5, tzinfo=UTC))
    request.end_time = datetime(2025, 2, 10, 5, tzinfo=UTC)
    request.timeframes = ["5m", "1d"]

    windows = runner._virtual_chunk_windows(
        request,
        [
            _BarSubscription(node_id=None, symbol="MNQ", timeframe="5m"),
            _BarSubscription(node_id="daily", symbol="MNQ", timeframe="1d"),
        ],
        limit=5000,
    )

    assert len(windows) > 1
    assert windows[0][1] + timedelta(minutes=5) == windows[1][0]
    assert windows[1][0].astimezone(ZoneInfo("America/New_York")).hour == 0
    assert windows[1][0].astimezone(ZoneInfo("America/New_York")).minute == 0


def test_single_timeframe_virtual_chunks_keep_bar_count_boundary() -> None:
    runner = object.__new__(StudioBacktestRunner)
    request = _request(datetime(2025, 1, 2, 5, tzinfo=UTC))
    request.end_time = request.start_time + timedelta(days=30)

    windows = runner._virtual_chunk_windows(
        request,
        [_BarSubscription(node_id=None, symbol="MNQ", timeframe="5m")],
        limit=5000,
    )

    assert windows[0][1] == request.start_time + timedelta(minutes=5 * 4999)


def test_daily_coverage_rejects_missing_trading_dates_but_not_market_holiday() -> None:
    missing_daily = [
        {"timestamp": datetime(2024, 12, 13, 5, tzinfo=UTC)},
        {"timestamp": datetime(2024, 12, 18, 5, tzinfo=UTC)},
    ]
    with pytest.raises(ValueError, match="2024-12-16T05:00:00\\+00:00"):
        StudioBacktestRunner._validate_daily_trading_day_coverage(
            symbol="MNQ",
            timeframe="1d",
            primary_start=datetime(2024, 12, 16, 5, tzinfo=UTC),
            primary_end=datetime(2024, 12, 18, 5, tzinfo=UTC),
            bars=missing_daily,
        )

    StudioBacktestRunner._validate_daily_trading_day_coverage(
        symbol="MNQ",
        timeframe="1d",
        primary_start=datetime(2025, 1, 17, 5, tzinfo=UTC),
        primary_end=datetime(2025, 1, 21, 5, tzinfo=UTC),
        bars=[
            {"timestamp": datetime(2025, 1, 17, 5, tzinfo=UTC)},
            {"timestamp": datetime(2025, 1, 21, 5, tzinfo=UTC)},
        ],
    )


def test_virtual_chunk_status_prefix_is_retained_for_heartbeat_updates() -> None:
    state = SimpleNamespace(virtual_chunk_index=89, virtual_chunk_total=211)
    assert StudioBacktestRunner._virtual_chunk_status_prefix(state) == "Internal batch 89/211 · "


def test_virtual_backtest_replaces_wall_clock_estimate_with_replayed_bar_count() -> None:
    runner = object.__new__(StudioBacktestRunner)
    start = datetime(2026, 1, 2, tzinfo=UTC)
    request = _request(start)
    summary = StudioBacktestRunSummary(
        runId="sbt_virtual_actual_count",
        workflowId=request.workflow_id,
        strategyName="Virtual actual count",
        symbols=request.symbols,
        timeframe=request.timeframe,
        status="running",
        progress=0.08,
        totalBars=999,
        createdAt=start,
        updatedAt=start,
    )
    state = SimpleNamespace(
        summary=summary,
        report_bars=[],
        virtual_chunk_index=0,
        virtual_chunk_total=0,
    )
    first_bars = [
        {"timestamp": start, "close": 1.0},
        {"timestamp": start + timedelta(minutes=5), "close": 2.0},
    ]
    second_bars = [{"timestamp": start + timedelta(minutes=10), "close": 3.0}]
    market_data = iter(
        [
            _BacktestMarketData(primary_symbol="MNQ", primary_timeframe="5m", primary_bars=first_bars),
            _BacktestMarketData(primary_symbol="MNQ", primary_timeframe="5m", primary_bars=second_bars),
        ]
    )

    runner._state = lambda _run_id: state  # type: ignore[method-assign]
    runner._configured_full_workflow_signal_max_bars = lambda: 2  # type: ignore[method-assign]
    runner._derive_bar_subscriptions = lambda _workflow, _request: []  # type: ignore[method-assign]
    runner._virtual_chunk_windows = lambda _request, _subscriptions, *, limit: [  # type: ignore[method-assign]
        (start, start + timedelta(minutes=5)),
        (start + timedelta(minutes=10), start + timedelta(minutes=10)),
    ]

    async def load_market_data(*_args, **_kwargs):
        return next(market_data)

    async def replay(_run_id, _workflow, loaded, _ee_spec, session=None, **_kwargs):
        processed = (session.processed_bars if session is not None else 0) + len(loaded.primary_bars)
        return _ReplaySession(cash=0.0, point_value=1.0, equity_peak=0.0, processed_bars=processed)

    async def noop(*_args, **_kwargs):
        return None

    runner._load_market_data = load_market_data  # type: ignore[method-assign]
    runner._replay = replay  # type: ignore[method-assign]
    runner._append_log = noop  # type: ignore[method-assign]
    runner._persist_run_now = noop  # type: ignore[method-assign]
    runner._notify = noop  # type: ignore[method-assign]
    runner._persist_pending_trades = noop  # type: ignore[method-assign]

    asyncio.run(
        runner._replay_virtual_chunks(
            "sbt_virtual_actual_count",
            SimpleNamespace(),
            request,
            None,
            total_bars=999,
        )
    )

    assert summary.processed_bars == 3
    assert summary.total_bars == 3


def test_final_virtual_chunk_flatten_clears_session_position_after_closing() -> None:
    runner = object.__new__(StudioBacktestRunner)
    start = datetime(2026, 1, 2, tzinfo=UTC)
    request = _request(start)
    state = SimpleNamespace(
        request=request,
        trades=[],
        markers=[],
        equity_curve=[],
        drawdown_curve=[],
        buy_and_hold_curve=[],
        daily_pnl=[],
        daily_equity={},
        max_drawdown=0.0,
        max_drawdown_pct=0.0,
        persisted_trade_count=0,
        summary=SimpleNamespace(
            processed_bars=0,
            total_bars=1,
            current_bar_time=None,
            progress=0.0,
            live_trade_count=0,
            status_message="",
            updated_at=None,
        ),
    )
    position = _OpenPosition("MNQ", "LONG", 1.0, start, 100.0)
    session = _ReplaySession(cash=100_000.0, point_value=1.0, equity_peak=100_000.0, position=position)
    closed: list[_OpenPosition] = []

    async def noop(*_args, **_kwargs):
        return None

    async def heartbeat(_run_id, done, *_args, **_kwargs):
        await done.wait()

    def close_position(*, position: _OpenPosition, cash: float, **_kwargs):
        closed.append(position)
        return None, cash

    runner._runs = {"sbt_final_flatten": state}
    runner._repository = None
    runner._signal_cache = {}
    runner._signal_locks = {}
    runner._state = lambda _run_id: state  # type: ignore[method-assign]
    runner._estimate_atr_series = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    runner._resolve_order_spec = lambda _workflow: {}  # type: ignore[method-assign]
    runner._resolve_risk_spec = lambda _workflow: {}  # type: ignore[method-assign]
    runner._market_close_protection_rule = lambda _risk_spec: None  # type: ignore[method-assign]
    runner._report_series_interval = lambda _total: 1  # type: ignore[method-assign]
    runner._signal_cache_key = lambda _workflow, _request: "signals"  # type: ignore[method-assign]
    runner._try_compute_fast_signals = lambda *_args, **_kwargs: [None]  # type: ignore[method-assign]
    runner._signal_log_context = lambda _signals: {}  # type: ignore[method-assign]
    runner._heartbeat_status = heartbeat  # type: ignore[method-assign]
    runner._append_log = noop  # type: ignore[method-assign]
    runner._update_excursion = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    runner._market_close_force_close_due = lambda *_args, **_kwargs: False  # type: ignore[method-assign]
    runner._close_if_stop_or_target_hit = lambda *, position, cash, **_kwargs: (position, cash)  # type: ignore[method-assign]
    runner._close_position = close_position  # type: ignore[method-assign]
    runner._virtual_chunk_status_prefix = lambda _state: ""  # type: ignore[method-assign]
    runner._persist_pending_trades = noop  # type: ignore[method-assign]
    runner._persist_run_now = noop  # type: ignore[method-assign]
    runner._notify = noop  # type: ignore[method-assign]

    result = asyncio.run(
        runner._replay(
            "sbt_final_flatten",
            SimpleNamespace(),
            _BacktestMarketData(
                primary_symbol="MNQ",
                primary_timeframe="5m",
                primary_bars=[{"timestamp": start, "close": 100.0}],
            ),
            None,
            session,
            final_chunk=True,
        )
    )

    assert closed == [position]
    assert result.position is None


def test_full_workflow_keeps_same_bar_entry_and_exit_candidates() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(2)
    workflow = SimpleNamespace(nodes=[])
    request = _request(bars[0]["timestamp"])  # type: ignore[arg-type]
    timestamp = bars[0]["timestamp"]

    class _Engine:
        async def run(self, *_args, **_kwargs) -> SimpleNamespace:
            rows = [
                {"timestamp": timestamp, "action": "BUY", "side": "long"},
                {"timestamp": timestamp, "action": "EXIT_SHORT", "side": "short"},
            ]
            return SimpleNamespace(
                status="completed",
                output={
                    "type": "trade_signal_batch",
                    "signals": rows,
                    "data": {"signals": rows},
                },
            )

    runner._studio_service = SimpleNamespace(_workflow_engine=_Engine())

    signals = runner._try_compute_full_workflow_signal_rows(workflow, bars, request)

    assert signals is not None
    assert [item["action"] for item in signals[0]["_backtestCandidates"]] == ["BUY", "EXIT_SHORT"]  # type: ignore[index]
    assert StudioBacktestRunner._select_backtest_signal(signals[0], position=None)["action"] == "BUY"  # type: ignore[index]
    short_position = _OpenPosition("MNQ", "SHORT", 1, bars[0]["timestamp"], 100.0)
    assert StudioBacktestRunner._select_backtest_signal(signals[0], position=short_position)["action"] == "EXIT_SHORT"  # type: ignore[index]


def test_apply_signal_closes_matching_dsl_exit_action() -> None:
    runner = object.__new__(StudioBacktestRunner)
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    state = SimpleNamespace(request=request, markers=[], trades=[], bars=[])
    bar = {"timestamp": datetime(2026, 1, 1, 14, 35, tzinfo=UTC)}
    position = _OpenPosition("MNQ", "LONG", 1, datetime(2026, 1, 1, 14, 30, tzinfo=UTC), 100.0)

    position, cash = StudioBacktestRunner._apply_signal(
        runner,
        state=state,
        signal={"action": "EXIT_LONG", "side": "long"},
        bar=bar,
        bar_index=1,
        fill_price=101.0,
        cash=10_000.0,
        position=position,
        ee_spec=None,
        ee_atr=None,
        point_value=1.0,
    )

    assert position is None
    assert cash == pytest.approx(10_001.0)
    assert len(state.trades) == 1


def test_signal_rule_engine_dsl_large_replay_respects_server_safety_limit() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(5001)

    def _full_workflow_rows(*_args, **_kwargs):
        return None

    runner._try_compute_full_workflow_signal_rows = _full_workflow_rows  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="server safety limit"):
        runner._try_compute_fast_signals(
            _generic_signal_workflow(),
            bars,
            _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
        )


def test_signal_rule_engine_dsl_uses_vectorized_rows_when_safety_limit_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS", "0")
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(1000)
    emitted_rows = [
        {"timestamp": bars[index]["timestamp"], "barIndex": index, "action": "BUY", "symbol": "MNQ", "replaySource": "signal_rule_engine_dsl_v1"}
        for index in range(0, len(bars), 250)
    ]
    calls = {"run": 0}

    class _Engine:
        async def run(self, *_args, **_kwargs) -> SimpleNamespace:
            calls["run"] += 1
            return SimpleNamespace(
                status="completed",
                output={"type": "trade_signal_batch", "data": {"signals": emitted_rows}},
            )

    runner._studio_service = SimpleNamespace(_workflow_engine=_Engine())

    signals = runner._try_compute_fast_signals(
        _generic_signal_workflow(),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert calls["run"] == 1
    assert signals is not None
    assert [index for index, item in enumerate(signals) if item is not None] == [0, 250, 500, 750]
    assert all(item is None or item.get("replaySource") == "signal_rule_engine_dsl_v1" for item in signals)


def test_missing_signal_rule_engine_dsl_fails_with_explicit_message() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(100)

    def _full_workflow_rows(*_args, **_kwargs):
        return None

    runner._try_compute_full_workflow_signal_rows = _full_workflow_rows  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="valid DSL|vectorized signal rows|compile decision.signal_rule_engine DSL"):
        runner._try_compute_fast_signals(
            _generic_signal_workflow({}),
            bars,
            _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
        )


def test_quadratic_projection_signal_rule_engine_uses_full_workflow_rows() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(120)
    expected = [None, {"timestamp": bars[1]["timestamp"], "action": "BUY"}]
    runner._try_compute_full_workflow_signal_rows = lambda *_args, **_kwargs: expected  # type: ignore[method-assign]

    signals = runner._try_compute_fast_signals(
        _quadratic_projection_workflow(),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert signals == expected


def test_tension_flow_bos_signal_rule_engine_respects_server_safety_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS", "5")
    runner = object.__new__(StudioBacktestRunner)
    bars = _tension_flow_bos_bars()

    with pytest.raises(ValueError, match="server safety limit"):
        runner._try_compute_fast_signals(
            _tension_flow_bos_workflow(),
            bars,
            _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_workflow_engine_rejects_tension_flow_bos_without_dsl() -> None:
    workflow = _tension_flow_bos_workflow()
    bars = _tension_flow_bos_bars()
    engine = StrategyStudioWorkflowEngine()
    indicator_node = next(node for node in workflow.nodes if node.type == "feature.indicator_pack")
    signal_node = next(node for node in workflow.nodes if node.type == "decision.signal_rule_engine")

    with pytest.raises(ValueError, match="config.version"):
        await engine._execute_signal_rule_engine(  # noqa: SLF001
            StrategyStudioWorkflowNode(nodeId=signal_node.node_id, type=signal_node.type, title="Signal", config=signal_node.config),
            {
                "features": {
                    "type": "feature_set",
                    "data": {"latest": {"symbol": "MNQ", "close": bars[-1]["close"], "timestamp": bars[-1]["timestamp"]}, "bars": bars},
                    "meta": {"indicatorConfig": indicator_node.config},
                }
            },
            WorkflowExecutionContext(
                workflow=StrategyStudioWorkflowDefinition(workflowId="wf-tension-flow", name="Tension Flow"),
                inputs={},
                variables={"runtimeMode": "backtest", "symbol": "MNQ", "timeframe": "1m"},
            ),
        )


def test_single_timeframe_node_scoped_bars_still_use_full_vector_run() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars()
    expected = [None] * len(bars)
    runner._try_compute_full_workflow_signal_rows = lambda *_args, **_kwargs: expected  # type: ignore[method-assign]
    request = _request(bars[0]["timestamp"])  # type: ignore[arg-type]
    workflow = _combined_rsi_pivot_reversal_workflow()
    market_data = _BacktestMarketData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=bars,
        bars_by_subscription={"mnq_5m_bars": bars},
        subscriptions=[
            _BarSubscription(node_id="mnq_5m_bars", symbol="MNQ", timeframe="5m"),
            _BarSubscription(node_id=None, symbol="MNQ", timeframe="5m"),
        ],
    )

    assert not runner._workflow_requires_full_vector_run(workflow, market_data)
    signals = runner._try_compute_fast_signals(workflow, bars, request, market_data)

    assert signals == expected


def test_full_workflow_signal_rows_are_mapped_without_per_bar_replay() -> None:
    class _Engine:
        def __init__(self, signal_timestamp: str) -> None:
            self.calls = 0
            self.signal_timestamp = signal_timestamp

        async def run(self, *_args, **_kwargs) -> SimpleNamespace:
            self.calls += 1
            return SimpleNamespace(
                status="completed",
                output={
                    "signals": [
                        {
                            "timestamp": self.signal_timestamp,
                            "symbol": "MNQ",
                            "action": "BUY",
                            "entryPrice": 101.0,
                        }
                    ]
                },
            )

    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars()
    engine = _Engine(bars[10]["timestamp"].isoformat())  # type: ignore[union-attr]
    runner._studio_service = SimpleNamespace(_workflow_engine=engine)

    signals = runner._try_compute_fast_signals(
        SimpleNamespace(nodes=[SimpleNamespace(type="strategy.trend_tracker", config={})]),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert engine.calls == 1
    assert signals is not None
    assert signals[10] is not None
    assert signals[10]["action"] == "BUY"


def test_full_workflow_signal_rows_map_bar_time_without_per_bar_replay() -> None:
    class _Engine:
        def __init__(self, signal_bar_time: str) -> None:
            self.calls = 0
            self.signal_bar_time = signal_bar_time

        async def run(self, *_args, **_kwargs) -> SimpleNamespace:
            self.calls += 1
            return SimpleNamespace(
                status="completed",
                output={
                    "signals": [
                        {
                            "timestamp": "2026-06-23T07:47:12.043319+00:00",
                            "barTime": self.signal_bar_time,
                            "symbol": "MNQ",
                            "action": "OPEN",
                            "side": "BUY",
                            "referencePrice": 101.0,
                        }
                    ]
                },
            )

    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars()
    engine = _Engine("2025-12-31T19:50:00-05:00")
    runner._studio_service = SimpleNamespace(_workflow_engine=engine)

    signals = runner._try_compute_fast_signals(
        SimpleNamespace(nodes=[SimpleNamespace(type="decision.coded_signal", config={})]),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert engine.calls == 1
    assert signals is not None
    assert signals[10] is not None
    assert signals[10]["side"] == "BUY"
    assert signals[10]["timestamp"] == bars[10]["timestamp"]


def test_full_workflow_empty_signal_contract_continues_to_per_bar_replay() -> None:
    class _Engine:
        def __init__(self) -> None:
            self.calls = 0

        async def run(self, *_args, **kwargs) -> SimpleNamespace:
            self.calls += 1
            inputs = kwargs.get("inputs") or {}
            bar = inputs.get("bar") if isinstance(inputs, dict) else None
            if isinstance(bar, dict) and bar.get("timestamp") == bars[10]["timestamp"]:
                return SimpleNamespace(
                    status="completed",
                    output={
                        "type": "trade_signal_batch",
                        "data": {
                            "signals": [
                                {
                                    "symbol": "MNQ",
                                    "action": "BUY",
                                    "side": "BUY",
                                    "referencePrice": 101.0,
                                }
                            ]
                        },
                    },
                )
            return SimpleNamespace(
                status="completed",
                output={"type": "trade_signal_batch", "data": {"signals": [], "runtimeSignals": [], "latestSignal": None}},
            )

    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(12)
    engine = _Engine()
    runner._studio_service = SimpleNamespace(_workflow_engine=engine)

    signals = runner._try_compute_fast_signals(
        SimpleNamespace(nodes=[SimpleNamespace(type="decision.coded_signal", config={})]),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert engine.calls == 1
    assert signals is not None
    assert all(item is None for item in signals)


def test_large_backtest_rejects_coded_signal_full_workflow_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS", "10")
    runner = object.__new__(StudioBacktestRunner)
    runner._studio_service = SimpleNamespace(_workflow_engine=SimpleNamespace())
    bars = _uptrend_bars(12)

    with pytest.raises(ValueError) as exc_info:
        runner._try_compute_fast_signals(
            SimpleNamespace(nodes=[SimpleNamespace(type="decision.coded_signal", config={})]),
            bars,
            _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
        )

    message = str(exc_info.value)
    assert "server safety limit" in message
    assert "STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS=10" in message


def test_sample_sequence_by_index_preserves_bounds_and_limit() -> None:
    items = list(range(101))

    sampled = StudioBacktestRunner._sample_sequence_by_index(items, 10)

    assert len(sampled) <= 10
    assert sampled[0] == 0
    assert sampled[-1] == 100


def test_buy_and_hold_curve_is_sampled_to_report_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUDIO_BACKTEST_MAX_REPORT_SERIES_POINTS", "100")
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(250)
    request = _request(bars[0]["timestamp"])  # type: ignore[arg-type]

    curve = runner._build_buy_and_hold_curve_from_inputs(bars, [], request)

    assert len(curve) <= 100
    assert curve[0]["time"] == bars[0]["timestamp"].isoformat()
    assert curve[-1]["time"] == bars[-1]["timestamp"].isoformat()


def test_workflow_signal_rows_do_not_fall_back_to_per_bar_latest_signal() -> None:
    class _Engine:
        def __init__(self, signal_index: int) -> None:
            self.calls = 0
            self.signal_index = signal_index

        async def run(self, *_args, **kwargs) -> SimpleNamespace:
            self.calls += 1
            inputs = kwargs.get("inputs") or {}
            bars = inputs.get("bars") or []
            bar = inputs.get("bar") or {}
            if len(bars) == self.signal_index + 1:
                return SimpleNamespace(
                    status="completed",
                    output={
                        "data": {
                            "latestSignal": {
                                "timestamp": bar["timestamp"].isoformat(),
                                "symbol": "MNQ",
                                "action": "BUY",
                                "entryPrice": 101.0,
                            }
                        }
                    },
                )
            return SimpleNamespace(status="completed", output={"data": {}})

    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(12)
    engine = _Engine(signal_index=10)
    runner._studio_service = SimpleNamespace(_workflow_engine=engine)

    with pytest.raises(ValueError, match="did not emit vectorized signal rows"):
        runner._try_compute_fast_signals(
            SimpleNamespace(nodes=[SimpleNamespace(type="strategy.trend_tracker", config={})]),
            bars,
            _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
        )

    assert engine.calls == 1


def test_custom_signal_guardrails_can_use_vector_workflow_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS", "0")

    class _Engine:
        def __init__(self, signal_timestamp: str) -> None:
            self.calls = 0
            self.signal_timestamp = signal_timestamp

        async def run(self, *_args, **_kwargs) -> SimpleNamespace:
            self.calls += 1
            return SimpleNamespace(
                status="completed",
                output={
                    "signals": [
                        {
                            "timestamp": self.signal_timestamp,
                            "symbol": "MNQ",
                            "action": "BUY",
                            "entryPrice": 101.0,
                        }
                    ]
                },
            )

    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(12)
    engine = _Engine(bars[10]["timestamp"].isoformat())  # type: ignore[union-attr]
    runner._studio_service = SimpleNamespace(_workflow_engine=engine)

    signals = runner._try_compute_fast_signals(
        SimpleNamespace(
            nodes=[
                SimpleNamespace(type="feature.indicator_pack", config={"hmaLen": 21, "rsiLen": 14}),
                SimpleNamespace(type="decision.signal_rule_engine", config={"strategyType": "custom_rule"}),
                SimpleNamespace(type="risk.signal_guardrails", config={"allowNewPositions": True}),
            ]
        ),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert engine.calls == 1
    assert signals is not None
    assert signals[10] is not None


def test_combined_rsi_signal_guardrails_requires_vectorized_workflow_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS", "5")

    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(12)

    with pytest.raises(ValueError, match="server safety limit"):
        runner._try_compute_fast_signals(
            _combined_rsi_pivot_reversal_workflow(include_signal_guardrails=True),
            bars,
            _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
        )


def test_trendtracker_with_volatility_gate_requires_dsl_or_workflow_rows() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(240)
    expected = [None] * len(bars)
    runner._try_compute_full_workflow_signal_rows = lambda *_args, **_kwargs: expected  # type: ignore[method-assign]
    request = _request(bars[0]["timestamp"])  # type: ignore[arg-type]
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="bars_5m", type="source.market_bars", config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="features_5m", type="feature.indicator_pack", config={"hmaLen": 55, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14}),
            SimpleNamespace(
                node_id="signal",
                type="decision.signal_rule_engine",
                config={"strategyType": "trendtracker_2_pro", "direction": "long_short", "signalPolicy": {"minStars": 4}},
            ),
            SimpleNamespace(
                node_id="volatility_gate",
                type="risk.volatility_range_gate",
                config={"enabled": True, "atrLen": 14, "rangeLookback": 12, "minRangeAtr": 0.1, "minDirectionalEfficiency": 0.1},
            ),
            SimpleNamespace(node_id="signal_batch", type="execution.trade_signal_batch", config={"publishable": True}),
        ]
    )

    signals = runner._try_compute_fast_signals(workflow, bars, request)

    assert signals == expected


def test_backtest_volatility_gate_fast_evaluator_matches_shared_semantics() -> None:
    bars = _uptrend_bars(80)
    config = {
        "enabled": True,
        "atrLen": 14,
        "rangeLookback": 12,
        "minRangeAtr": 0.1,
        "minBodyAtrRatio": 0.01,
        "minDirectionalEfficiency": 0.1,
    }
    highs = [StudioBacktestRunner._coerce_optional_numeric_value(bar.get("high")) for bar in bars]
    lows = [StudioBacktestRunner._coerce_optional_numeric_value(bar.get("low")) for bar in bars]
    opens = [StudioBacktestRunner._coerce_optional_numeric_value(bar.get("open")) for bar in bars]
    closes = [StudioBacktestRunner._coerce_optional_numeric_value(bar.get("close")) for bar in bars]
    timestamps = [bar.get("timestamp") for bar in bars]
    atr_values = shared_atr_series(highs, lows, closes, 14, timestamps=timestamps)
    index = 42

    optimized = StudioBacktestRunner._evaluate_volatility_range_gate_at_index(
        index,
        config,
        atr_len=14,
        range_lookback=12,
        highs=highs,
        lows=lows,
        opens=opens,
        closes=closes,
        atr_values=atr_values,
    )
    shared = evaluate_volatility_range_gate(
        bars[: index + 1],
        config,
        signal_timestamp=bars[index]["timestamp"],
    )

    assert optimized["decision"] == shared["decision"]
    assert optimized["reasons"] == shared["reasons"]
    assert optimized["diagnostics"] == shared["diagnostics"]


@pytest.mark.asyncio
async def test_legacy_trendtracker_strategy_type_uses_workflow_engine_state_machine() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(240)
    expected = [None] * len(bars)
    runner._try_compute_full_workflow_signal_rows = lambda *_args, **_kwargs: expected  # type: ignore[method-assign]
    request = _request(bars[0]["timestamp"])  # type: ignore[arg-type]
    config = {"strategyType": "trendtracker_2_pro", "direction": "long_short", "signalPolicy": {"minStars": 4}}
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="bars_5m", type="source.market_bars", config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="features_5m", type="feature.indicator_pack", config={"hmaLen": 55, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14}),
            SimpleNamespace(node_id="signal", type="decision.signal_rule_engine", config=config),
        ]
    )

    fast_signals = runner._try_compute_fast_signals(workflow, bars, request)

    assert fast_signals is expected
    latest_bar = bars[-1]
    workflow_node = StrategyStudioWorkflowNode(
        nodeId="signal",
        type="decision.signal_rule_engine",
        title="Signal",
        config=config,
    )
    output = await StrategyStudioWorkflowEngine()._execute_signal_rule_engine(  # noqa: SLF001
        workflow_node,
        {
            "features": {
                "data": {
                    "latest": {
                        "symbol": "MNQ",
                        "close": latest_bar["close"],
                        "timestamp": latest_bar["timestamp"],
                    },
                    "bars": bars,
                }
            }
        },
        WorkflowExecutionContext(
            workflow=StrategyStudioWorkflowDefinition(workflowId="wf-trendtracker-parity", name="TrendTracker Parity"),
            inputs={},
            variables={"symbol": "MNQ", "runtimeMode": "backtest"},
        ),
    )

    assert output["type"] == "decision_result"
    assert output["meta"]["engine"] == "workflow_engine_trendtracker"


def test_mnq_trendtracker_backtest_alias_does_not_use_signal_rule_engine_state_machine() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars(240)
    expected = [None] * len(bars)
    runner._try_compute_full_workflow_signal_rows = lambda *_args, **_kwargs: expected  # type: ignore[method-assign]
    request = _request(bars[0]["timestamp"])  # type: ignore[arg-type]
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="bars_5m", type="source.market_bars", config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="features_5m", type="feature.indicator_pack", config={"hmaLen": 55, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14}),
            SimpleNamespace(
                node_id="signal",
                type="decision.signal_rule_engine",
                config={"strategyType": "mnq_trend_tracker_pro", "direction": "long_short", "signalPolicy": {"minStars": 4}},
            ),
        ]
    )

    signals = runner._try_compute_fast_signals(workflow, bars, request)

    assert signals is expected


@pytest.mark.asyncio
async def test_create_run_fills_missing_workflow_version_from_current_detail() -> None:
    async def _get_workflow_detail(_workflow_id: str) -> SimpleNamespace:
        return SimpleNamespace(version_number=14)

    async def _enqueue_user_worker_job(**kwargs) -> None:
        await kwargs["run"]()

    runner = object.__new__(StudioBacktestRunner)
    runner._studio_service = SimpleNamespace(
        are_user_workers_enabled=lambda: True,
        _resolve_workflow_definition=lambda **_kwargs: StrategyStudioWorkflowDefinition(
            workflowId="wf-123",
            name="TrendTracker 2.1 Pro",
        ),
        get_workflow_detail=_get_workflow_detail,
        resolve_worker_user_key=lambda **_kwargs: "test-user",
        enqueue_user_worker_job=_enqueue_user_worker_job,
        validate_workflow=lambda request: SimpleNamespace(
            issues=[],
            normalized_workflow=request.workflow,
        ),
    )
    runner._derive_bar_subscriptions = lambda *_args, **_kwargs: []  # type: ignore[method-assign]
    runner._fingerprint = lambda *_args, **_kwargs: "spec-hash"  # type: ignore[method-assign]
    runner._persist_state = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    runner._run = lambda *_args, **_kwargs: asyncio.sleep(0)  # type: ignore[method-assign]
    runner._runs = {}
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    request.workflow_id = "wf-123"
    request.workflow_version = None

    summary = await StudioBacktestRunner.create_run(runner, request)
    await asyncio.sleep(0)

    assert summary.workflow_version == 14
    assert request.workflow_version == 14


def test_backtest_submission_rejects_blocking_workflow_validation_issue() -> None:
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-invalid", name="Invalid")
    issue = SimpleNamespace(severity="error", path="outputNodeId", message="Signal output is required")
    runner = object.__new__(StudioBacktestRunner)
    runner._studio_service = SimpleNamespace(
        validate_workflow=lambda _request: SimpleNamespace(
            issues=[issue],
            normalized_workflow=workflow,
        )
    )

    with pytest.raises(ValueError, match="Workflow validation failed before backtest submission"):
        runner._require_valid_workflow(workflow)


def test_multi_timeframe_workflow_receives_node_scoped_vectors() -> None:
    class _Engine:
        def __init__(self, signal_timestamp: str) -> None:
            self.calls = 0
            self.inputs: dict[str, object] | None = None
            self.variables: dict[str, object] | None = None
            self.signal_timestamp = signal_timestamp

        async def run(self, *_args, **kwargs) -> SimpleNamespace:
            self.calls += 1
            self.inputs = kwargs["inputs"]
            self.variables = kwargs["variables"]
            return SimpleNamespace(
                status="completed",
                output={
                    "signals": [
                        {
                            "timestamp": self.signal_timestamp,
                            "symbol": "MNQ",
                            "action": "BUY",
                        }
                    ]
                },
            )

    runner = object.__new__(StudioBacktestRunner)
    primary_bars = _uptrend_bars()
    hourly_bars = _uptrend_bars(12)
    engine = _Engine(primary_bars[10]["timestamp"].isoformat())  # type: ignore[union-attr]
    runner._studio_service = SimpleNamespace(_workflow_engine=engine)
    request = _request(primary_bars[0]["timestamp"])  # type: ignore[arg-type]
    request.timeframes = ["5m", "1h"]
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="bars_5m", type="source.market_bars", config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="bars_1h", type="source.market_bars", config={"symbol": "MNQ", "timeframe": "1h"}),
            SimpleNamespace(type="strategy.trend_tracker", config={}),
        ]
    )
    market_data = _BacktestMarketData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=primary_bars,
        bars_by_subscription={"bars_5m": primary_bars, "bars_1h": hourly_bars},
        subscriptions=[
            _BarSubscription(node_id="bars_5m", symbol="MNQ", timeframe="5m"),
            _BarSubscription(node_id="bars_1h", symbol="MNQ", timeframe="1h"),
        ],
    )

    signals = runner._try_compute_fast_signals(workflow, primary_bars, request, market_data)

    assert engine.calls == 1
    assert signals is not None
    assert signals[10] is not None
    assert engine.inputs is not None
    assert engine.inputs["bars_5m"] == {"symbol": "MNQ", "timeframe": "5m", "bars": primary_bars}
    assert engine.inputs["bars_1h"] == {"symbol": "MNQ", "timeframe": "1h", "bars": hourly_bars}
    assert engine.variables is not None
    assert engine.variables["timezone"] == "America/New_York"


def test_signal_rule_engine_with_higher_timeframe_guardrails_uses_full_workflow_rows() -> None:
    runner = object.__new__(StudioBacktestRunner)
    primary_bars = _uptrend_bars()
    expected = [None] * len(primary_bars)
    calls = {"full": 0}

    def _full_workflow_rows(*_args, **_kwargs):
        calls["full"] += 1
        return expected

    runner._try_compute_full_workflow_signal_rows = _full_workflow_rows  # type: ignore[method-assign]
    hourly_bars = _downtrend_bars(24, minutes=60)
    request = _request(primary_bars[0]["timestamp"])  # type: ignore[arg-type]
    request.timeframes = ["5m", "1h"]
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="bars_5m", type="source.market_bars", config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="features_5m", type="feature.indicator_pack", config={"hmaLen": 8, "rsiLen": 4}),
            SimpleNamespace(node_id="bars_1h", type="source.market_bars", config={"symbol": "MNQ", "timeframe": "1h"}),
            SimpleNamespace(node_id="features_1h", type="feature.indicator_pack", config={"hmaLen": 8, "rsiLen": 4, "timeframe": "1h"}),
            SimpleNamespace(
                node_id="signal",
                type="decision.signal_rule_engine",
                config={"strategyType": "generic", "direction": "long_short"},
            ),
            SimpleNamespace(
                node_id="guard",
                type="risk.trend_guardrails",
                config={
                    "requireMtfAlignment": True,
                    "blockOnMissingHtf": True,
                    "mtfAlignment": {
                        "requiredTimeframes": ["1h"],
                        "trendFeatureRefs": [{"nodeId": "features_1h", "timeframe": "1h"}],
                    },
                },
            ),
        ]
    )
    market_data = _BacktestMarketData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=primary_bars,
        bars_by_subscription={"bars_5m": primary_bars, "bars_1h": hourly_bars},
        subscriptions=[
            _BarSubscription(node_id="bars_5m", symbol="MNQ", timeframe="5m"),
            _BarSubscription(node_id="bars_1h", symbol="MNQ", timeframe="1h"),
        ],
    )

    signals = runner._try_compute_fast_signals(workflow, primary_bars, request, market_data)

    assert signals == expected

    guard_node = next(node for node in workflow.nodes if getattr(node, "node_id", None) == "guard")
    guard_node.config["blockOnMissingHtf"] = False
    allowed_signals = runner._try_compute_fast_signals(workflow, primary_bars, request, market_data)
    assert allowed_signals == expected
    assert calls["full"] == 2


def test_backtest_non_mtf_trend_guardrails_use_full_workflow_rows() -> None:
    runner = object.__new__(StudioBacktestRunner)
    primary_bars = _uptrend_bars()
    expected = [None] * len(primary_bars)
    runner._try_compute_full_workflow_signal_rows = lambda *_args, **_kwargs: expected  # type: ignore[method-assign]
    request = _request(primary_bars[0]["timestamp"])  # type: ignore[arg-type]
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="bars_5m", type="source.market_bars", config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="features_5m", type="feature.indicator_pack", config={"hmaLen": 8, "rsiLen": 4}),
            SimpleNamespace(
                node_id="signal",
                type="decision.signal_rule_engine",
                config={"strategyType": "generic", "direction": "long_short"},
            ),
            SimpleNamespace(
                node_id="guard",
                type="risk.trend_guardrails",
                config={
                    "requireMtfAlignment": False,
                    "minAdx": 999,
                    "allowThreshold": 0.99,
                    "degradeThreshold": 0.99,
                },
            ),
        ]
    )
    market_data = _BacktestMarketData(
        primary_symbol="MNQ",
        primary_timeframe="5m",
        primary_bars=primary_bars,
        bars_by_subscription={"bars_5m": primary_bars},
        subscriptions=[_BarSubscription(node_id="bars_5m", symbol="MNQ", timeframe="5m")],
    )

    signals = runner._try_compute_fast_signals(workflow, primary_bars, request, market_data)

    assert signals == expected


def test_backtest_projects_request_symbol_to_workflow_bar_sources() -> None:
    runner = object.__new__(StudioBacktestRunner)
    request = _request(datetime(2026, 1, 1, tzinfo=UTC))
    request.symbols = ["MES"]
    request.timeframes = ["5m", "1h"]
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(
            symbol="MNQ",
            subscription_targets=[
                SimpleNamespace(symbol="MNQ", stream="bars", timeframe="1d", history_lookback="120 bars"),
                SimpleNamespace(symbol="NQ", stream="ticker", timeframe=None, history_lookback=None),
            ],
        ),
        universe_spec=SimpleNamespace(symbols=["MNQ"]),
        data_subscription_spec=SimpleNamespace(
            subscriptions=[
                SimpleNamespace(symbol="MNQ", stream="bars", timeframe="5m"),
                SimpleNamespace(symbol="NQ", stream="ticker", timeframe=None),
            ]
        ),
        nodes=[
            SimpleNamespace(
                node_id="bars_5m",
                type="source.market_bars",
                enabled=True,
                config={"symbol": "MNQ", "timeframe": "5m"},
            ),
            SimpleNamespace(
                node_id="bars_1h",
                type="input.market_bars",
                enabled=True,
                config={"symbol": "NQ", "timeframe": "1h"},
            ),
            SimpleNamespace(
                node_id="quote",
                type="source.market_quote",
                enabled=True,
                config={"symbol": "MNQ"},
            ),
        ],
    )

    projected = runner._project_workflow_symbols_for_backtest(workflow, request)
    subscriptions = runner._derive_bar_subscriptions(projected, request)

    assert workflow.nodes[0].config["symbol"] == "MNQ"
    assert projected.execution_profile.symbol == "MES"
    assert projected.universe_spec.symbols == ["MES"]
    assert projected.data_subscription_spec.subscriptions[0].symbol == "MES"
    assert projected.data_subscription_spec.subscriptions[1].symbol == "NQ"
    assert projected.nodes[0].config["symbol"] == "MES"
    assert projected.nodes[1].config["symbol"] == "MES"
    assert projected.nodes[2].config["symbol"] == "MNQ"
    assert [
        (item.node_id, item.symbol, item.timeframe)
        for item in subscriptions
        if item.symbol == "MES" and item.timeframe == "5m"
    ] == [("bars_5m", "MES", "5m")]
    assert {(item.symbol, item.timeframe) for item in subscriptions} == {
        ("MES", "5m"),
        ("MES", "1h"),
        ("MES", "1d"),
    }


@pytest.mark.asyncio
async def test_backtest_warns_when_secondary_timeframe_does_not_cover_primary_window() -> None:
    runner = object.__new__(StudioBacktestRunner)
    request = _request(datetime(2024, 6, 1, tzinfo=UTC))
    request.end_time = datetime(2026, 6, 2, tzinfo=UTC)
    request.timeframes = ["5m", "1h", "1d"]
    primary_bars = [
        {"timestamp": datetime(2024, 6, 2, 22, 0, tzinfo=UTC), "close": 100.0},
        {"timestamp": datetime(2026, 6, 2, 3, 55, tzinfo=UTC), "close": 110.0},
    ]
    hourly_bars = [
        {"timestamp": datetime(2025, 1, 14, 6, 0, tzinfo=UTC), "close": 100.0},
        {"timestamp": datetime(2026, 6, 2, 3, 0, tzinfo=UTC), "close": 110.0},
    ]
    daily_bars = [
        {"timestamp": datetime(2024, 6, 3, 4, 0, tzinfo=UTC), "close": 100.0},
        {"timestamp": datetime(2026, 6, 1, 4, 0, tzinfo=UTC), "close": 110.0},
    ]
    bars_by_timeframe = {"5m": primary_bars, "1h": hourly_bars, "1d": daily_bars}

    async def fake_load_bars(
        _request: StudioBacktestRunCreateRequest,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
    ) -> list[dict[str, object]]:
        return list(bars_by_timeframe[str(timeframe)])

    runner._load_bars = fake_load_bars  # type: ignore[method-assign]
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="mnq_5m_bars", type="source.market_bars", enabled=True, config={"symbol": "MNQ", "timeframe": "5m"}),
            SimpleNamespace(node_id="mnq_1h_bars", type="source.market_bars", enabled=True, config={"symbol": "MNQ", "timeframe": "1h"}),
            SimpleNamespace(node_id="mnq_1d_bars", type="source.market_bars", enabled=True, config={"symbol": "MNQ", "timeframe": "1d"}),
        ],
        execution_profile=SimpleNamespace(subscription_targets=[]),
    )

    market_data = await runner._load_market_data(workflow, request)

    assert any("Incomplete historical bars for MNQ 1h" in item for item in market_data.coverage_warnings)
    assert any("Incomplete historical bars for MNQ 1d" in item for item in market_data.coverage_warnings)


@pytest.mark.asyncio
async def test_backtest_allows_trailing_gap_for_higher_timeframe_context() -> None:
    runner = object.__new__(StudioBacktestRunner)
    request = _request(datetime(2024, 6, 1, tzinfo=UTC))
    request.timeframe = "1m"
    request.timeframes = ["1m", "5m"]
    primary_bars = [
        {"timestamp": datetime(2024, 6, 2, 22, 0, tzinfo=UTC), "close": 100.0},
        {"timestamp": datetime(2026, 6, 23, 2, 8, tzinfo=UTC), "close": 110.0},
    ]
    five_minute_bars = [
        {"timestamp": datetime(2024, 6, 2, 22, 0, tzinfo=UTC), "close": 100.0},
        {"timestamp": datetime(2026, 6, 18, 1, 55, tzinfo=UTC), "close": 110.0},
    ]
    bars_by_timeframe = {"1m": primary_bars, "5m": five_minute_bars}

    async def fake_load_bars(
        _request: StudioBacktestRunCreateRequest,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
    ) -> list[dict[str, object]]:
        return list(bars_by_timeframe[str(timeframe)])

    runner._load_bars = fake_load_bars  # type: ignore[method-assign]
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(node_id="mnq_1m_bars", type="source.market_bars", enabled=True, config={"symbol": "MNQ", "timeframe": "1m"}),
            SimpleNamespace(node_id="mnq_5m_bars", type="source.market_bars", enabled=True, config={"symbol": "MNQ", "timeframe": "5m"}),
        ],
        execution_profile=SimpleNamespace(subscription_targets=[]),
    )

    market_data = await runner._load_market_data(workflow, request)

    assert market_data.primary_bars == primary_bars
    assert len(market_data.coverage_warnings) == 1
    assert "Trailing historical bars for MNQ 5m" in market_data.coverage_warnings[0]


def test_buy_the_dip_short_only_workflow_uses_full_workflow_rows() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _dip_bars()
    expected = [None] * len(bars)
    runner._try_compute_full_workflow_signal_rows = lambda *_args, **_kwargs: expected  # type: ignore[method-assign]

    signals = runner._try_compute_fast_signals(
        _buy_the_dip_workflow(direction="short_only"),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert signals is expected


def test_precomputed_ee_atr_series_matches_per_bar_estimate() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _dip_bars()
    ee_spec = ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.test",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "scope": "strategy_position",
                "runtime": {"evaluationFrequency": "on_bar_close", "timeframe": "5m", "priceSource": "close"},
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"atrPeriod": 14, "multiplier": 2},
                        }
                    ],
                    "profit": [],
                    "state": [],
                },
            },
        }
    )

    values = runner._estimate_atr_series(bars, ee_spec)

    assert values[0] is None
    for index in (1, 7, 14, 30, len(bars) - 1):
        assert values[index] == runner._estimate_atr(bars, index, ee_spec)


def test_initialize_exit_targets_uses_precomputed_atr(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _dip_bars()
    ee_spec = ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.test",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "scope": "strategy_position",
                "runtime": {"evaluationFrequency": "on_bar_close", "timeframe": "5m", "priceSource": "close"},
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"atrPeriod": 14, "atrMultiplier": 2},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "take_profit.rr",
                            "layer": "profit",
                            "type": "takeProfit",
                            "enabled": True,
                            "params": {"rr": 2},
                        }
                    ],
                    "state": [],
                },
            },
        }
    )
    position = _OpenPosition(
        symbol="MNQ",
        side="LONG",
        quantity=1,
        entry_time=bars[20]["timestamp"],
        entry_price=100.0,
        ee_context=EEContext(
            position=EEPosition(
                symbol="MNQ",
                side="long",
                quantity=1,
                entryPrice=100.0,
                entryTime=bars[20]["timestamp"].isoformat(),
            )
        ),
        entry_bar_index=20,
    )

    def _raise_if_recomputed(*_args, **_kwargs):
        raise AssertionError("ATR exit initialization must use the precomputed ATR value")

    monkeypatch.setattr("src.strategy_studio_service.backtest_runner.estimate_ee_atr", _raise_if_recomputed)

    runner._initialize_exit_targets(position, ee_spec, bars, 20, 3.0)

    assert position.stop_loss == 94.0
    assert position.take_profit == 112.0
    assert position.ee_context.risk.initial_risk_points == 6.0


def test_buy_and_hold_curve_uses_first_trade_quantity_and_point_value() -> None:
    runner = object.__new__(StudioBacktestRunner)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    state = SimpleNamespace(
        bars=[
            {"timestamp": start, "close": 100.0},
            {"timestamp": start + timedelta(minutes=5), "close": 103.0},
        ],
        trades=[SimpleNamespace(quantity=2.0)],
        report_bars=[],
        request=SimpleNamespace(
            symbols=["MNQ"],
            execution=SimpleNamespace(default_quantity=1.0, initial_cash=100000.0),
        ),
    )

    curve = runner._build_buy_and_hold_curve(state)  # type: ignore[arg-type]

    assert curve == [
        {"time": start.isoformat(), "value": 100000.0},
        {"time": (start + timedelta(minutes=5)).isoformat(), "value": 100012.0},
    ]


def test_close_position_applies_ibkr_default_commission() -> None:
    runner = object.__new__(StudioBacktestRunner)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    request = _request(start)
    request.execution.commission_model = "IBKR_DEFAULT"
    state = SimpleNamespace(
        request=request,
        trades=[],
        markers=[],
    )
    position = SimpleNamespace(
        symbol="MNQ",
        side="LONG",
        quantity=2.0,
        entry_time=start,
        entry_price=100.0,
        mae=0.0,
        mfe=0.0,
    )

    _, cash = runner._close_position(
        state=state,  # type: ignore[arg-type]
        position=position,  # type: ignore[arg-type]
        bar={"timestamp": start + timedelta(minutes=5)},
        price=103.0,
        cash=100000.0,
        point_value=2.0,
        reason="take_profit",
        ee_rule_id="take_profit",
    )

    assert state.trades[0].pnl == 9.52
    assert state.trades[0].commission == 2.48
    assert state.trades[0].grossPnl == 12.0
    assert cash == 100009.52


def test_close_position_applies_ibkr_default_stock_commission_per_share() -> None:
    runner = object.__new__(StudioBacktestRunner)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    request = _request(start)
    request.symbols = ["QQQ"]
    request.execution.default_quantity = 100.0
    request.execution.commission_model = "IBKR_DEFAULT"
    state = SimpleNamespace(
        request=request,
        trades=[],
        markers=[],
    )
    position = SimpleNamespace(
        symbol="QQQ",
        side="LONG",
        quantity=100.0,
        entry_time=start,
        entry_price=100.0,
        mae=0.0,
        mfe=0.0,
    )

    _, cash = runner._close_position(
        state=state,  # type: ignore[arg-type]
        position=position,  # type: ignore[arg-type]
        bar={"timestamp": start + timedelta(minutes=5)},
        price=101.0,
        cash=100000.0,
        point_value=1.0,
        reason="take_profit",
        ee_rule_id="take_profit",
    )

    assert state.trades[0].grossPnl == 100.0
    assert state.trades[0].commission == 2.0
    assert state.trades[0].pnl == 98.0
    assert cash == 100098.0


def test_ibkr_default_stock_commission_respects_one_percent_cap_for_low_price_orders() -> None:
    runner = object.__new__(StudioBacktestRunner)
    execution = _request(datetime(2026, 1, 1, tzinfo=UTC)).execution
    execution.commission_model = "IBKR_DEFAULT"

    commission = runner._round_trip_commission(
        execution,
        "QQQ",
        10.0,
        entry_price=0.20,
        exit_price=0.20,
    )

    assert commission == pytest.approx(0.04)


def test_get_curves_backfills_buy_and_hold_for_persisted_legacy_run(tmp_path) -> None:
    runner = object.__new__(StudioBacktestRunner)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    request = _request(start)
    request.execution.initial_cash = 100000.0
    request.execution.default_quantity = 1.0
    run_dir = tmp_path / "sbt_legacy"
    run_dir.mkdir()
    (run_dir / "curves.json").write_text(
        (
            '{"equity": ['
            f'{{"time": "{start.isoformat()}", "value": 100000.0}},'
            f'{{"time": "{(start + timedelta(days=1)).isoformat()}", "value": 100002.0}}'
            '], "drawdown": [], "dailyPnl": []}'
        ),
        encoding="utf-8",
    )
    (run_dir / "chart.json").write_text(
        (
            '{"bars": ['
            f'{{"timestamp": "{start.isoformat()}", "close": 100.0}},'
            f'{{"timestamp": "{(start + timedelta(days=1)).isoformat()}", "close": 103.0}}'
            ']}'
        ),
        encoding="utf-8",
    )
    runner._runs = {
        "sbt_legacy": SimpleNamespace(
            request=request,
            report=None,
            bars=[],
            trades=[SimpleNamespace(quantity=2.0)],
        )
    }
    runner._run_dir = lambda _run_id: run_dir  # type: ignore[method-assign]

    curves = runner.get_curves("sbt_legacy")

    assert curves["buyAndHold"] == [
        {"time": "2026-01-01", "value": 100000.0},
        {"time": "2026-01-02", "value": 100012.0},
    ]


@pytest.mark.asyncio
async def test_get_curves_async_backfills_buy_and_hold_for_repository_run() -> None:
    runner = object.__new__(StudioBacktestRunner)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    request = _request(start)
    request.execution.initial_cash = 100000.0
    request.execution.default_quantity = 1.0

    class FakeRepository:
        async def get_curves(self, run_id: str, *, compact: bool = False) -> dict[str, list[dict[str, object]]]:
            assert run_id == "sbt_repo"
            assert compact is True
            return {
                "equity": [
                    {"time": "2026-01-01", "value": 100000.0},
                    {"time": "2026-01-02", "value": 100002.0},
                ]
            }

        async def get_chart_bars(self, run_id: str) -> list[dict[str, object]]:
            assert run_id == "sbt_repo"
            return [
                {"timestamp": start.isoformat(), "close": 100.0},
                {"timestamp": (start + timedelta(days=1)).isoformat(), "close": 103.0},
            ]

        async def get_trades(self, run_id: str) -> list[SimpleNamespace]:
            assert run_id == "sbt_repo"
            return [SimpleNamespace(quantity=2.0)]

    runner._repository = FakeRepository()
    runner._runs = {
        "sbt_repo": SimpleNamespace(
            request=request,
            report=None,
            bars=[],
            trades=[],
        )
    }

    curves = await runner.get_curves_async("sbt_repo")

    assert curves["buyAndHold"] == [
        {"time": "2026-01-01", "value": 100000.0},
        {"time": "2026-01-02", "value": 100012.0},
    ]


@pytest.mark.asyncio
async def test_create_batch_preserves_each_exit_engine_variant() -> None:
    runner = object.__new__(StudioBacktestRunner)
    captured: list[StudioBacktestRunCreateRequest] = []

    async def fake_create_run(request: StudioBacktestRunCreateRequest) -> SimpleNamespace:
        captured.append(request)
        return SimpleNamespace(run_id=f"run_{len(captured)}")

    runner.create_run = fake_create_run  # type: ignore[method-assign]
    request = StudioBacktestBatchCreateRequest(
        workflowId="wf-1",
        items=[
            {
                "workflowId": "wf-1",
                "symbols": ["MNQ"],
                "timeframe": "5m",
                "startTime": "2026-01-01T00:00:00Z",
                "endTime": "2026-01-02T00:00:00Z",
                "exitEngine": {"source": "inline", "overrideId": variant, "overrideSpec": {"schemaVersion": "ee.v2"}},
            }
            for variant in ("fixed", "atr", "trail_atr")
        ],
    )

    response = await runner.create_batch(request)

    assert response.run_ids == ["run_1", "run_2", "run_3"]
    assert [item.exit_engine.override_id for item in captured] == ["fixed", "atr", "trail_atr"]


@pytest.mark.asyncio
async def test_create_batch_rejects_unsupported_deferred_start() -> None:
    runner = object.__new__(StudioBacktestRunner)
    request = StudioBacktestBatchCreateRequest(
        workflowId="wf-1",
        items=[],
        startImmediately=False,
    )

    with pytest.raises(ValueError, match="Deferred backtest batch start is not supported"):
        await runner.create_batch(request)


@pytest.mark.asyncio
async def test_rerun_reuses_original_request_without_batch_id() -> None:
    runner = object.__new__(StudioBacktestRunner)
    original = _request(datetime(2026, 1, 1, tzinfo=UTC))
    original.batch_id = "batch_1"
    original.timeframes = ["5m", "1h"]
    runner._runs = {"sbt_old": SimpleNamespace(request=original)}
    captured: list[StudioBacktestRunCreateRequest] = []

    async def fake_create_run(request: StudioBacktestRunCreateRequest) -> SimpleNamespace:
        captured.append(request)
        return SimpleNamespace(run_id="sbt_new")

    runner.create_run = fake_create_run  # type: ignore[method-assign]

    response = await runner.rerun("sbt_old")

    assert response.run_id == "sbt_new"
    assert captured[0] is not original
    assert captured[0].workflow_id == original.workflow_id
    assert captured[0].symbols == original.symbols
    assert captured[0].timeframes == ["5m", "1h"]
    assert captured[0].batch_id is None


def _compare_summary(run_id: str, strategy_name: str) -> StudioBacktestReportSummaryResponse:
    return StudioBacktestReportSummaryResponse(
        runId=run_id,
        workflow={"workflowId": f"wf_{run_id}", "name": strategy_name},
        window={"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-01-02T00:00:00Z"},
        universe={"symbols": ["MNQ"], "timeframe": "5m"},
        execution={
            "initialCash": 100000.0,
            "endingEquity": 101200.0,
            "totalReturn": 0.012,
            "annualizedReturn": 0.12,
            "calmarRatio": 2.4,
            "sharpeRatio": 1.1,
            "sortinoRatio": 1.5,
            "totalPnl": 1200.0,
            "commission": 75.0,
            "commissionToPnlRatio": 0.0625,
            "maxDrawdown": 5000.0,
            "maxDrawdownPct": 0.05,
        },
        orders={},
        trades={
            "winRate": 0.55,
            "profitFactor": 1.8,
            "tradesPerYear": 8030.5,
            "expectancyPerTrade": 54.5,
            "total": 22,
            "avgHoldingSeconds": 1800.0,
            "largestWin": 320.0,
            "largestLoss": -180.0,
            "largestLossPct": -0.0018,
        },
        exitEngine={"variantId": "fixed", "triggerCounts": {"takeProfit": 12}},
        request={},
        notes=[],
        generatedAt=datetime(2026, 1, 3, tzinfo=UTC),
    )


def test_compare_uses_report_summary_without_loading_full_report() -> None:
    runner = object.__new__(StudioBacktestRunner)
    runner.get_run = lambda run_id: SimpleNamespace(status="completed", workflow_version=14)
    runner.get_report = lambda run_id: pytest.fail("compare should not read full report.json")
    runner.get_report_summary = lambda run_id: _compare_summary(run_id, f"Strategy {run_id}")

    response = StudioBacktestRunner.compare(
        runner,
        StudioBacktestCompareRequest(runIds=["sbt_compare_a", "sbt_compare_b"]),
    )

    assert [item.run_id for item in response.items] == ["sbt_compare_a", "sbt_compare_b"]
    assert response.best_run_id == "sbt_compare_a"
    assert response.items[0].calmar_ratio == pytest.approx(2.4)
    assert response.items[0].sharpe_ratio == pytest.approx(1.1)
    assert response.items[0].sortino_ratio == pytest.approx(1.5)
    assert response.items[0].commission_to_pnl_ratio == pytest.approx(0.0625)
    assert response.items[0].workflow_version == 14


@pytest.mark.asyncio
async def test_compare_async_uses_persisted_report_summary() -> None:
    runner = object.__new__(StudioBacktestRunner)
    runner.get_run = lambda run_id: SimpleNamespace(status="completed", workflow_version=14)
    runner.get_report = lambda run_id: pytest.fail("compare should not read full report.json")
    runner.get_report_summary = lambda run_id: pytest.fail("compare_async should use async report summary")

    async def _get_report_summary_async(run_id: str) -> StudioBacktestReportSummaryResponse:
        return _compare_summary(run_id, f"Strategy {run_id}")

    runner.get_report_summary_async = _get_report_summary_async

    response = await StudioBacktestRunner.compare_async(
        runner,
        StudioBacktestCompareRequest(runIds=["sbt_compare_a", "sbt_compare_b"]),
    )

    assert [item.run_id for item in response.items] == ["sbt_compare_a", "sbt_compare_b"]
    assert response.best_run_id == "sbt_compare_a"
    assert response.items[0].workflow_version == 14


def test_compare_rejects_non_completed_runs() -> None:
    runner = object.__new__(StudioBacktestRunner)
    runner.get_run = lambda run_id: SimpleNamespace(status="running" if run_id == "sbt_running" else "completed")
    runner.get_report_summary = lambda run_id: _compare_summary(run_id, f"Strategy {run_id}")

    with pytest.raises(ValueError, match="not completed"):
        StudioBacktestRunner.compare(
            runner,
            StudioBacktestCompareRequest(runIds=["sbt_completed", "sbt_running"]),
        )


@pytest.mark.asyncio
async def test_backtest_monte_carlo_input_uses_persisted_async_report_data() -> None:
    runner = object.__new__(StudioBacktestRunner)
    runner.get_run = lambda run_id: SimpleNamespace(
        status="completed",
        workflow_id="wf_test",
        workflow_version=14,
        strategy_name="Strategy persisted",
        symbols=["MNQ"],
        timeframe="5m",
        start_time=datetime(2026, 1, 1, tzinfo=UTC),
        end_time=datetime(2026, 1, 2, tzinfo=UTC),
    )
    runner.get_report_summary = lambda run_id: pytest.fail("Monte Carlo input should use async report summary")
    runner.get_curves = lambda run_id: pytest.fail("Monte Carlo input should use async curves")
    runner.get_trades = lambda run_id: pytest.fail("Monte Carlo input should use async trades")

    async def _get_report_summary_async(run_id: str) -> StudioBacktestReportSummaryResponse:
        return _compare_summary(run_id, "Strategy persisted")

    async def _get_curves_async(run_id: str) -> dict[str, list[dict[str, object]]]:
        return {
            "dailyPnl": [{"date": "2026-01-01", "pnl": 120.0}],
            "equity": [{"time": "2026-01-01T00:00:00Z", "equity": 100120.0}],
        }

    async def _get_trades_async(run_id: str) -> list[StudioBacktestTradeRecord]:
        return [
            StudioBacktestTradeRecord(
                tradeId="trade_1",
                symbol="MNQ",
                side="LONG",
                quantity=1.0,
                entryTime=datetime(2026, 1, 1, tzinfo=UTC),
                exitTime=datetime(2026, 1, 1, 1, tzinfo=UTC),
                entryPrice=100.0,
                exitPrice=110.0,
                exitReason="take_profit",
                holdingSeconds=3600,
                pnl=120.0,
            )
        ]

    runner.get_report_summary_async = _get_report_summary_async
    runner.get_curves_async = _get_curves_async
    runner.get_trades_async = _get_trades_async

    input_set = await build_backtest_monte_carlo_input(runner=runner, run_id="sbt_persisted")

    assert input_set.source_type == "backtest"
    assert input_set.source_run_id == "sbt_persisted"
    assert input_set.workflow_id == "wf_test"
    assert len(input_set.trades) == 1
    assert input_set.daily_pnl == [{"date": "2026-01-01", "pnl": 120.0}]


@pytest.mark.asyncio
async def test_backtest_compare_mc_enrichment_uses_performance_fields_only() -> None:
    runner = object.__new__(StudioBacktestRunner)
    runner.get_run = lambda run_id: SimpleNamespace(status="completed", workflow_version=14)
    runner.get_report_summary = lambda run_id: _compare_summary(run_id, f"Strategy {run_id}")
    response = StudioBacktestRunner.compare(
        runner,
        StudioBacktestCompareRequest(runIds=["sbt_with_mc", "sbt_without_mc"]),
    )

    class _Repository:
        async def latest_compare_metrics(self, source_run_id: str) -> dict[str, object] | None:
            if source_run_id == "sbt_without_mc":
                return None
            return {
                "status": "completed",
                "analysisId": "mc_1",
                "reliabilityScore": 0.72,
                "p95MaxDrawdownPct": 0.12,
                "currentRuinProbability": 0.01,
                "recommendations": [{"type": "position_sizing"}],
                "riskPatch": {"path": "riskSpec"},
            }

    mc_runner = object.__new__(StudioMonteCarloRunner)
    mc_runner._repository = _Repository()

    enriched = await StudioMonteCarloRunner.enrich_backtest_compare(mc_runner, response)

    assert enriched.items[0].mc == {
        "status": "completed",
        "analysisId": "mc_1",
        "reliabilityScore": 0.72,
        "p95MaxDrawdownPct": 0.12,
        "currentRuinProbability": 0.01,
    }
    assert enriched.items[1].mc == {"status": "not_run"}


@pytest.mark.asyncio
async def test_monte_carlo_rerun_reuses_original_request_payload() -> None:
    class _Repository:
        async def get_request_payload(self, analysis_id: str) -> dict[str, object] | None:
            assert analysis_id == "mc_original"
            return {
                "sourceType": "backtest",
                "sourceRunId": "sbt_completed",
                "seed": 42,
                "iterationCount": 300,
                "methods": ["trade_reshuffle"],
            }

    captured: dict[str, object] = {}

    async def _create_analysis(request: object) -> object:
        captured["request"] = request
        return SimpleNamespace(analysis_id="mc_new")

    mc_runner = object.__new__(StudioMonteCarloRunner)
    mc_runner._repository = _Repository()
    mc_runner.create_analysis = _create_analysis

    result = await StudioMonteCarloRunner.rerun(mc_runner, "mc_original")

    assert result.analysis_id == "mc_new"
    assert captured["request"].source_type == "backtest"
    assert captured["request"].source_run_id == "sbt_completed"
    assert captured["request"].seed == 42


@pytest.mark.asyncio
async def test_monte_carlo_create_accepts_completed_simulation_source() -> None:
    class _Repository:
        async def create_analysis(self, **kwargs: object) -> object:
            return SimpleNamespace(
                analysis_id=kwargs["analysis_id"],
                source_type=kwargs["source_type"],
                source_run_id=kwargs["source_run_id"],
            )

    async def _noop_run_analysis(_analysis_id: str, _request: object) -> None:
        return None

    mc_runner = object.__new__(StudioMonteCarloRunner)
    mc_runner._repository = _Repository()
    mc_runner._tasks = {}
    mc_runner._conditions = {}
    mc_runner._stream_versions = {}
    mc_runner._run_analysis = _noop_run_analysis

    analysis = await StudioMonteCarloRunner.create_analysis(
        mc_runner,
        StudioMonteCarloAnalysisCreateRequest(
            sourceType="studio_simulation",
            sourceRunId="ssim_completed",
            iterationCount=1000,
        ),
    )

    assert analysis.source_type == "studio_simulation"
    assert analysis.source_run_id == "ssim_completed"
    for task in mc_runner._tasks.values():
        task.cancel()


@pytest.mark.asyncio
async def test_monte_carlo_rerun_reuses_completed_simulation_source_payload() -> None:
    class _Repository:
        async def get_request_payload(self, analysis_id: str) -> dict[str, object] | None:
            assert analysis_id == "mc_sim"
            return {
                "sourceType": "studio_simulation",
                "sourceRunId": "ssim_completed",
                "seed": 42,
                "iterationCount": 1000,
            }

    captured: dict[str, object] = {}

    async def _create_analysis(request: object) -> object:
        captured["request"] = request
        return SimpleNamespace(analysis_id="mc_new_sim")

    mc_runner = object.__new__(StudioMonteCarloRunner)
    mc_runner._repository = _Repository()
    mc_runner.create_analysis = _create_analysis

    result = await StudioMonteCarloRunner.rerun(mc_runner, "mc_sim")

    assert result.analysis_id == "mc_new_sim"
    assert captured["request"].source_type == "studio_simulation"
    assert captured["request"].source_run_id == "ssim_completed"


def test_risk_adjusted_metrics_from_daily_returns() -> None:
    daily_returns = [0.01, -0.02, 0.015, 0.005, -0.01]

    sharpe_ratio, sortino_ratio = StudioBacktestRunner._risk_adjusted_metrics_from_daily_returns(daily_returns)

    assert sharpe_ratio == pytest.approx(0.0, abs=1e-4)
    assert sortino_ratio == pytest.approx(0.0, abs=1e-4)


def test_daily_returns_from_equity_curve_compacts_end_of_day_equity() -> None:
    initial_cash = 100000.0
    equity_curve = [
        {"time": "2026-01-01T10:00:00+00:00", "value": 100500.0},
        {"time": "2026-01-01T15:59:00+00:00", "value": 101000.0},
        {"time": "2026-01-02T15:59:00+00:00", "value": 100000.0},
        {"time": "2026-01-03T15:59:00+00:00", "value": 102000.0},
    ]

    daily_returns = StudioBacktestRunner._daily_returns_from_equity_curve(equity_curve, initial_cash=initial_cash)

    assert daily_returns == pytest.approx([0.01, -0.0099009901, 0.02])
