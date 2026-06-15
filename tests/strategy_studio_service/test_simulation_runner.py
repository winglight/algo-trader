from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import src.strategy_studio_service.simulation_runner as simulation_runner_module
from src.sim_service.schemas import SimEstimateRequest, SimEstimateResponse
from src.strategy_studio_service.simulation_runner import _BarSubscription, _ReplayData, StudioSimulationRunner
from src.strategy_studio_service.simulation_schemas import StudioSimulationReportResponse, StudioSimulationRunCreateRequest, StudioSimulationRunSummary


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


class _StreamRepository:
    def __init__(self, run: StudioSimulationRunSummary) -> None:
        self.run = run

    async def get_run(self, run_id: str) -> StudioSimulationRunSummary | None:
        return self.run if run_id == self.run.run_id else None

    async def get_logs(self, run_id: str) -> list[object]:
        return []


class _DeleteRepository:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def delete_runs(self, run_ids: list[str]) -> list[str]:
        self.calls.append(run_ids)
        return run_ids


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


def test_backtest_baseline_target_uses_trades_per_year_divided_by_250(tmp_path, monkeypatch) -> None:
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
async def test_backtest_baseline_target_uses_latest_matching_backtest_runner() -> None:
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

    assert runner._target_signals_per_day(request, workflow) == (
        5.2356,
        "latest_matching_backtest.sbt_latest.tradesPerYear=1308.8946",
    )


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
    assert {"suggested_trend_persistence_confirmation", "suggested_stronger_slope_state"}.issubset(candidate_ids)
    persistence = next(candidate for candidate in candidates if candidate.get("id") == "suggested_trend_persistence_confirmation")
    assert persistence["nodeOverrides"]["star_filtered_signal"]["minBarsConfirm"] == 2
    assert persistence["nodeOverrides"]["star_filtered_signal"]["slopeLookback"] == 6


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
    assert "suggested_stronger_slope_state" in candidate_ids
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
                    "comparable": True,
                }
            ],
        },
        riskDiagnostics={},
        exitDiagnostics={},
        orderDiagnostics={},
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
    assert "backtest-derived signal-frequency reference" in patch.reason
    assert "4.0" not in f"{patch.summary} {patch.reason}"
    assert runner._has_improving_applicable_candidate(request, workflow, report) is False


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


def test_signal_rule_engine_replay_emits_atr_for_runtime_risk() -> None:
    runner = _runner(_CapturingAssetSimulationService())
    request = _request()
    bars = _bars(100)
    workflow = SimpleNamespace(
        nodes=[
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
    config = {
        "strategyType": "mnq_trend_tracker_pro",
        "directions": ["BUY"],
        "signalRules": {
            "BUY": {
                "minScore": 2,
                "conditions": ["price_above_hma", "adx_above_threshold"],
            }
        },
    }

    signals = runner._compute_signal_rule_engine_replay(workflow, replay_data, request, config, "baseline")

    assert signals
    assert any(signal.get("atr") is not None for signal in signals)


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
    assert risk["reasons"] == ["Trend guardrails passed."]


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
    config = {
        "strategyType": "mnq_trend_tracker_pro",
        "directions": ["BUY", "SELL"],
        "signalRules": {
            "BUY": {"minScore": 2, "conditions": ["price_above_hma", "adx_above_threshold"]},
            "SELL": {"minScore": 2, "conditions": ["price_below_hma", "adx_above_threshold"]},
        },
    }

    signals = runner._compute_signal_rule_engine_replay(workflow, replay_data, request, config, "baseline")

    assert signals
    assert calls == [len(bars_1h), len(bars_1d)]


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
