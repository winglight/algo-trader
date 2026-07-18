from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.monte_carlo import MonteCarloAnalysisConfig, MonteCarloInputSet, MonteCarloTrade, run_monte_carlo
from ati_shared_sdk.common.monte_carlo.inputs import stable_input_hash
from ati_shared_sdk.common.monte_carlo.metrics import max_drawdown_pct_from_pnls, quantile


def _input_set() -> MonteCarloInputSet:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    trades = [
        MonteCarloTrade(
            tradeId=f"trade_{index:04d}",
            symbol="MNQ",
            side="LONG",
            quantity=2,
            entryTime=start + timedelta(minutes=index * 10),
            exitTime=start + timedelta(minutes=index * 10 + 5),
            pnl=50.0 if index % 3 else -30.0,
        )
        for index in range(1, 45)
    ]
    return MonteCarloInputSet(
        sourceType="backtest",
        sourceRunId="sbt_test",
        workflowId="wf_test",
        workflowVersion=1,
        initialCash=100000,
        currentQuantity=2,
        commission=100,
        tickValue=1.25,
        trades=trades,
    )


def test_monte_carlo_is_deterministic_for_same_seed() -> None:
    config = MonteCarloAnalysisConfig(seed=123, iterationCount=300)
    left = run_monte_carlo(analysis_id="mc_left", input_set=_input_set(), config=config)
    right = run_monte_carlo(analysis_id="mc_right", input_set=_input_set(), config=config)

    assert left.drawdown == right.drawdown
    assert left.reliability == right.reliability
    assert left.risk_of_ruin == right.risk_of_ruin
    assert left.compare_metrics["p95MaxDrawdownPct"] == right.compare_metrics["p95MaxDrawdownPct"]


def test_metric_helpers_have_stable_quantile_and_drawdown_sanity() -> None:
    assert quantile([10.0, 0.0, 20.0, 30.0], 0.5) == 15.0
    assert quantile([10.0, 0.0, 20.0, 30.0], 0.95) == pytest.approx(28.5)
    assert max_drawdown_pct_from_pnls([100.0, -50.0, -100.0, 25.0], 1000.0) == pytest.approx(150.0 / 1100.0)


def test_stable_input_hash_is_independent_of_model_construction_style() -> None:
    left = _input_set()
    right = MonteCarloInputSet.model_validate(left.model_dump(mode="json", by_alias=True))

    assert stable_input_hash(left) == stable_input_hash(right)


def test_monte_carlo_blocks_insufficient_trade_sample() -> None:
    input_set = _input_set()
    input_set.trades = input_set.trades[:5]

    report = run_monte_carlo(
        analysis_id="mc_small",
        input_set=input_set,
        config=MonteCarloAnalysisConfig(seed=123, iterationCount=300),
    )

    assert report.verdict == "blocked"
    assert report.sample_quality["status"] == "insufficient_sample"
    assert report.compare_metrics["status"] == "blocked"


def test_monte_carlo_generates_intraday_stop_rule_candidates() -> None:
    report = run_monte_carlo(
        analysis_id="mc_intraday",
        input_set=_input_set(),
        config=MonteCarloAnalysisConfig(seed=123, iterationCount=300),
    )

    intraday = report.model_dump(mode="json", by_alias=True)["intradayStopRules"]
    assert intraday["timezone"] == "America/New_York"
    assert intraday["status"] == "candidate_generated"
    assert {item["rule"] for item in intraday["candidates"]} >= {"maxConsecutiveLosses", "maxTradesPerDay"}
    loss_streak_rule = next(item for item in intraday["candidates"] if item["rule"] == "maxConsecutiveLosses")
    assert loss_streak_rule["triggerCount"] >= 1
    assert loss_streak_rule["blockedTradeCount"] >= 1
    assert "tailLossImprovement" in loss_streak_rule
    assert "pnlImpact" in loss_streak_rule
    assert loss_streak_rule["patch"]["mode"] == "manual_review"
    assert loss_streak_rule["patch"]["targetPath"] == "riskSpec.rules.intraday.maxConsecutiveLosses"
    assert any(item["type"] == "risk_config" for item in report.recommendations)


def test_cost_stress_worsens_as_slippage_increases() -> None:
    report = run_monte_carlo(
        analysis_id="mc_cost_stress",
        input_set=_input_set(),
        config=MonteCarloAnalysisConfig(
            seed=123,
            iterationCount=300,
            stress={"slippageTicks": [0, 1, 2], "commissionMultipliers": [1], "fillFailureRates": [0], "latencySeconds": [0]},
        ),
    )

    scenarios = sorted(report.cost_stress["scenarios"], key=lambda item: item["slippageTicks"])
    assert [item["slippageTicks"] for item in scenarios] == [0.0, 1.0, 2.0]
    assert scenarios[0]["totalPnl"] > scenarios[1]["totalPnl"] > scenarios[2]["totalPnl"]
    assert all("stressCost" in item for item in scenarios)
    assert all("pnlImpact" in item for item in scenarios)
    assert "worstScenario" in report.cost_stress


def test_cost_stress_models_latency_commission_and_fill_failure() -> None:
    report = run_monte_carlo(
        analysis_id="mc_cost_matrix",
        input_set=_input_set(),
        config=MonteCarloAnalysisConfig(
            seed=123,
            iterationCount=300,
            stress={
                "slippageTicks": [1],
                "commissionMultipliers": [2],
                "fillFailureRates": [0.1],
                "latencySeconds": [30],
            },
        ),
    )

    scenario = report.cost_stress["scenarios"][0]
    assert scenario["slippageCost"] > 0
    assert scenario["latencyCost"] > 0
    assert scenario["commissionExtra"] > 0
    assert scenario["failedWinningPnl"] > 0
    assert scenario["stressCost"] == pytest.approx(
        scenario["slippageCost"] + scenario["latencyCost"] + scenario["commissionExtra"] + scenario["failedWinningPnl"]
    )


def test_simulation_monte_carlo_blocks_without_order_events() -> None:
    report = run_monte_carlo(
        analysis_id="mc_sim_missing_orders",
        input_set=MonteCarloInputSet(
            sourceType="studio_simulation",
            sourceRunId="sim_missing",
            workflowId="wf_test",
            workflowVersion=1,
        ),
        config=MonteCarloAnalysisConfig(seed=123, iterationCount=300),
    )

    assert report.verdict == "blocked"
    assert report.sample_quality["status"] == "missing_order_events"
    assert report.compare_metrics["status"] == "blocked"


def test_simulation_monte_carlo_generates_execution_stress() -> None:
    report = run_monte_carlo(
        analysis_id="mc_sim_execution",
        input_set=MonteCarloInputSet(
            sourceType="studio_simulation",
            sourceRunId="sim_ready",
            workflowId="wf_test",
            workflowVersion=1,
            orderEvents=[
                {
                    "id": f"order_{index}",
                    "eventTime": f"2026-01-0{index}T14:30:00+00:00",
                    "payload": {
                        "status": "simulated",
                        "quantity": 2,
                        "estimatedCommission": 1.25,
                        "assetSimulation": {
                            "summary": {
                                "expected_slippage": 0.8 + index * 0.1,
                                "fill_prob_30s": 0.86,
                                "p_loss": 0.18,
                            }
                        },
                    },
                }
                for index in range(1, 4)
            ],
            riskEvents=[
                {
                    "id": "risk_1",
                    "eventTime": "2026-01-01T14:30:00+00:00",
                    "payload": {"decision": "allow", "source": "runtime_risk_spec", "ruleId": "entry_location", "symbol": "MNQ", "side": "BUY"},
                },
                {
                    "id": "risk_2",
                    "eventTime": "2026-01-01T14:40:00+00:00",
                    "payload": {"decision": "degrade", "source": "runtime_risk_spec", "ruleId": "daily_trade_limit", "symbol": "MNQ", "side": "BUY"},
                },
                {
                    "id": "risk_3",
                    "eventTime": "2026-01-01T14:45:00+00:00",
                    "payload": {"decision": "block", "source": "workflow_pre_entry_risk", "ruleId": "entry_location", "symbol": "MNQ", "side": "SELL"},
                },
            ],
            signalEvents=[
                {"id": "signal_1", "eventTime": "2026-01-01T14:30:00+00:00", "payload": {"action": "BUY"}},
                {"id": "signal_2", "eventTime": "2026-01-01T14:40:00+00:00", "payload": {"action": "SELL"}},
            ],
            simulationReport={
                "signalDiagnostics": {
                    "candidateComparisons": [
                        {"avgSignalsPerDayDelta": 1.2, "avgExpectedSlippageDelta": 0.4, "trendFlipRateDelta": 0.1}
                    ]
                }
            },
        ),
        config=MonteCarloAnalysisConfig(
            seed=123,
            iterationCount=300,
            stress={"slippageTicks": [0, 2], "fillFailureRates": [0, 0.05], "latencySeconds": [0, 30], "commissionMultipliers": [1, 2]},
        ),
    )

    payload = report.model_dump(mode="json", by_alias=True)
    assert report.verdict in {"ready", "watch", "not_ready"}
    assert report.compare_metrics["status"] == "completed"
    assert payload["executionStress"]["scenarios"]
    assert payload["executionStress"]["worstScenario"]["commissionMultiplier"] == 2.0
    assert payload["executionStress"]["baseline"]["estimatedCommission"] > 0
    assert payload["riskRuleStress"]["candidates"]
    assert payload["riskRuleStress"]["blockedEventBreakdown"]["byRule"]["daily_trade_limit"] == 1
    assert payload["riskRuleStress"]["blockedEventBreakdown"]["byRule"]["entry_location"] == 1
    assert payload["riskRuleStress"]["candidates"][0]["blockedEventTypes"]["bySource"]
    assert payload["parameterFragility"]["status"] == "fragile"
    assert payload["parameterFragility"]["eventMetrics"]["riskBlockRate"] > 0
    assert payload["parameterFragility"]["eventMetrics"]["orderRejectRate"] == 0


def test_simulation_core_metrics_match_for_studio_and_local_sources() -> None:
    base_payload = {
        "sourceRunId": "sim_shared",
        "workflowId": "wf_test",
        "workflowVersion": 1,
        "orderEvents": [
            {
                "id": "order_1",
                "eventTime": "2026-01-01T14:30:00+00:00",
                "payload": {
                    "status": "simulated",
                    "assetSimulation": {
                        "summary": {
                            "expected_slippage": 0.8,
                            "fill_prob_30s": 0.82,
                            "p_loss": 0.2,
                        }
                    },
                },
            }
        ],
    }
    config = MonteCarloAnalysisConfig(
        seed=99,
        iterationCount=300,
        stress={"slippageTicks": [0, 2], "fillFailureRates": [0.0], "latencySeconds": [0, 30]},
    )
    studio = run_monte_carlo(
        analysis_id="mc_shared",
        input_set=MonteCarloInputSet.model_validate({"sourceType": "studio_simulation", **base_payload}),
        config=config,
    )
    local = run_monte_carlo(
        analysis_id="mc_shared",
        input_set=MonteCarloInputSet.model_validate({"sourceType": "local_simulation", **base_payload}),
        config=config,
    )

    assert studio.compare_metrics == local.compare_metrics
    assert studio.model_dump(mode="json", by_alias=True)["executionStress"] == local.model_dump(mode="json", by_alias=True)["executionStress"]


def test_backtest_batch_monte_carlo_detects_overfit_and_combines_evidence() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    annualized = [0.1, 0.12, 0.95, 0.08, -0.02, 0.01]
    batch_runs = []
    for index, value in enumerate(annualized):
        batch_runs.append(
            {
                "runId": f"sbt_batch_{index}",
                "window": {
                    "startTime": (start + timedelta(days=index * 10)).isoformat(),
                    "endTime": (start + timedelta(days=index * 10 + 9)).isoformat(),
                },
                "symbols": ["MNQ"],
                "timeframe": "5m",
                "parameters": {"workflowVariables": {"threshold": index}},
                "exitEngine": {"variantId": f"variant_{index}"},
                "metrics": {
                    "annualizedReturn": value,
                    "totalReturn": value / 10,
                    "totalPnl": value * 10000,
                    "maxDrawdownPct": 0.04 + index * 0.01,
                    "sharpeRatio": value * 2,
                    "profitFactor": 1.2 + index * 0.1,
                    "tradeCount": 20,
                },
            }
        )

    report = run_monte_carlo(
        analysis_id="mc_batch",
        input_set=MonteCarloInputSet(
            sourceType="backtest_batch",
            sourceRunId="sbtb_test",
            workflowId="wf_test",
            workflowVersion=1,
            batchRuns=batch_runs,
            metadata={
                "componentEvidence": {
                    "backtestMc": [{"sourceRunId": "sbt_batch_2", "analysisId": "mc_child", "verdict": "ready", "reliabilityScore": 0.8}],
                    "simulationMc": [{"sourceRunId": "sim_1", "analysisId": "mc_sim", "verdict": "watch", "reliabilityScore": 0.62}],
                }
            },
        ),
        config=MonteCarloAnalysisConfig(seed=123, iterationCount=300, methods=["parameter_plateau", "rolling_window", "combined_verdict"]),
    )

    payload = report.model_dump(mode="json", by_alias=True)
    assert report.compare_metrics["status"] == "completed"
    assert report.compare_metrics["bestRunId"] == "sbt_batch_2"
    assert payload["overfit"]["risk"] in {"medium", "high"}
    assert payload["overfit"]["plateau"]["status"] == "fragile"
    assert payload["overfit"]["window"]["status"] == "fragile"
    assert payload["overfit"]["combinedEvidence"]["verdict"] == "watch"
    assert any(item["type"] == "overfit_analysis" for item in report.recommendations)
