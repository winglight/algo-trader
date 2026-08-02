from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ati_shared_sdk.common.execution_templates import RISK_TOPSTEP_50K, RUN_TEMPLATE_TOPSTEP_50K
from ati_shared_sdk.common.prop_evaluation import AccountRuleState, evaluate_account_path, historical_account_limit_fill_price, historical_position_equity_observation, run_prop_compliance_monte_carlo, run_prop_program_lifecycle_monte_carlo


def _point(timestamp: str, equity: float) -> dict[str, object]:
    return {"timestamp": timestamp, "equity": equity}


def test_topstep_equity_floor_breaches_at_equality() -> None:
    result = evaluate_account_path(
        risk_spec=RISK_TOPSTEP_50K.spec,
        initial_balance=50000,
        equity_path=[
            _point("2026-07-06T15:00:00Z", 50000),
            _point("2026-07-06T16:00:00Z", 48000),
        ],
    )
    assert result["status"] == "failed"
    assert result["breach"]["floor"] == 48000


def test_trailing_floor_updates_from_session_end_not_intraday_peak() -> None:
    result = evaluate_account_path(
        risk_spec=RISK_TOPSTEP_50K.spec,
        initial_balance=50000,
        equity_path=[
            _point("2026-07-06T15:00:00Z", 50000),
            _point("2026-07-06T16:00:00Z", 51500),
            _point("2026-07-06T19:00:00Z", 50500),
            _point("2026-07-07T15:00:00Z", 50500),
            _point("2026-07-07T16:00:00Z", 48600),
        ],
    )
    assert result["status"] != "failed"
    assert result["dailyResults"][1]["equityFloor"] == 48500


def test_daily_loss_lock_is_reported_without_becoming_hard_failure() -> None:
    spec = RISK_TOPSTEP_50K.materialize()
    for rule in spec["rules"]["account"]:
        if rule["type"] == "period_loss_limit" and rule["params"].get("window") == "trading_session":
            rule["enabled"] = True
    result = evaluate_account_path(
        risk_spec=spec,
        initial_balance=50000,
        equity_path=[
            _point("2026-07-06T15:00:00Z", 50000),
            _point("2026-07-06T16:00:00Z", 48900),
            _point("2026-07-06T19:00:00Z", 49500),
        ],
    )
    assert result["status"] == "incomplete"
    assert result["metrics"]["sessionLockCount"] == 1
    assert result["breach"] is None


def test_profit_target_and_consistency_must_both_be_met() -> None:
    result = evaluate_account_path(
        risk_spec=RISK_TOPSTEP_50K.spec,
        initial_balance=50000,
        equity_path=[
            _point("2026-07-06T15:00:00Z", 50000),
            _point("2026-07-06T19:00:00Z", 52000),
            _point("2026-07-07T15:00:00Z", 52000),
            _point("2026-07-07T19:00:00Z", 53000),
            _point("2026-07-08T15:00:00Z", 53000),
            _point("2026-07-08T19:00:00Z", 54000),
        ],
    )
    consistency = next(item for item in result["requirements"] if item["type"] == "best_period_ratio")
    assert result["status"] == "passed"
    assert consistency["value"] == 0.5


def test_session_mapping_uses_america_chicago_across_dst() -> None:
    result = evaluate_account_path(
        risk_spec=RISK_TOPSTEP_50K.spec,
        initial_balance=50000,
        equity_path=[
            _point("2026-03-06T22:59:00Z", 50000),
            _point("2026-03-06T23:01:00Z", 50100),
            _point("2026-03-09T21:59:00Z", 50100),
            _point("2026-03-09T22:01:00Z", 50200),
        ],
    )
    session_dates = [item["sessionDate"] for item in result["dailyResults"]]
    assert session_dates == ["2026-03-06", "2026-03-07", "2026-03-09", "2026-03-10"]


def test_monte_carlo_is_reproducible_and_reports_outcome_probabilities() -> None:
    start = datetime(2026, 7, 1, 15, tzinfo=UTC)
    path = []
    equity = 50000.0
    for index, pnl in enumerate([500, -250, 800, 400, -100, 900, 300, 700]):
        path.append({"timestamp": start + timedelta(days=index), "equity": equity + min(pnl, 0)})
        equity += pnl
        path.append({"timestamp": start + timedelta(days=index, hours=3), "equity": equity})
    first = run_prop_compliance_monte_carlo(
        risk_spec=RISK_TOPSTEP_50K.spec,
        equity_path=path,
        initial_balance=50000,
        iteration_count=500,
        seed=17,
        horizon_sessions=8,
    )
    second = run_prop_compliance_monte_carlo(
        risk_spec=RISK_TOPSTEP_50K.spec,
        equity_path=path,
        initial_balance=50000,
        iteration_count=500,
        seed=17,
        horizon_sessions=8,
    )
    assert first == second
    assert first["method"] == "trading_session_block_bootstrap_with_intraday_first_passage"
    assert 0 <= first["monthlyTargetSuccessProbability"] <= 1
    assert {"passed", "hard_breach", "profit_target_miss", "consistency_miss"} <= set(first["outcomes"])
    assert [item["scenarioId"] for item in first["scenarioResults"]] == [
        "baseline",
        "loss_stress_1_25x",
        "loss_stress_1_50x",
    ]


def test_incremental_account_state_flattens_on_mll_and_resets_only_session_lock() -> None:
    spec = RISK_TOPSTEP_50K.materialize()
    for rule in spec["rules"]["account"]:
        if rule["type"] == "period_loss_limit" and rule["params"].get("window") == "trading_session":
            rule["enabled"] = True
    state = AccountRuleState(risk_spec=spec, initial_balance=50000)
    allowed = state.advance(timestamp="2026-07-06T15:00:00Z", equity=50000, balance=50000)
    dll = state.advance(timestamp="2026-07-06T16:00:00Z", equity=49000, balance=49500)
    next_session = state.advance(timestamp="2026-07-07T15:00:00Z", equity=49500, balance=49500)
    hard = state.advance(timestamp="2026-07-07T16:00:00Z", equity=47999, balance=49000)

    assert allowed.action == "allow"
    assert dll.new_session_lock is True and dll.action == "flatten_and_lock_session"
    assert next_session.session_locked is False
    assert hard.new_hard_breach is True and hard.action == "flatten_and_halt"


def test_historical_account_limit_observes_intrabar_adverse_excursion() -> None:
    bar = {"open": 20000, "high": 20020, "low": 19750, "close": 19950}
    close_equity, adverse_equity = historical_position_equity_observation(
        cash=50000,
        entry_price=20000,
        side="LONG",
        quantity=1,
        point_value=2,
        bar=bar,
    )

    assert close_equity == 49900
    assert adverse_equity == 49500


def test_historical_account_limit_fills_at_threshold_or_worse_gap_open() -> None:
    normal_bar = {"open": 20000, "high": 20020, "low": 19400, "close": 19950}
    gap_bar = {"open": 19400, "high": 19500, "low": 19300, "close": 19450}

    normal_fill = historical_account_limit_fill_price(
        cash=50000,
        entry_price=20000,
        side="LONG",
        quantity=1,
        point_value=2,
        trigger_equity=49000,
        bar=normal_bar,
    )
    gap_fill = historical_account_limit_fill_price(
        cash=50000,
        entry_price=20000,
        side="LONG",
        quantity=1,
        point_value=2,
        trigger_equity=49000,
        bar=gap_bar,
    )

    assert normal_fill == 19500
    assert gap_fill == 19400


def test_topstep_lifecycle_mc_reports_combine_payout_and_cost_decisions() -> None:
    start = datetime(2026, 1, 5, 15, tzinfo=UTC)
    path = []
    equity = 50000.0
    for index, pnl in enumerate([350, 250, -100, 500, 200, 400, -150, 300] * 4):
        path.append({"timestamp": start + timedelta(days=index), "equity": equity + min(pnl, 0)})
        equity += pnl
        path.append({"timestamp": start + timedelta(days=index, hours=3), "equity": equity})

    result = run_prop_program_lifecycle_monte_carlo(
        equity_path=path,
        initial_balance=50000,
        program_config=RUN_TEMPLATE_TOPSTEP_50K.program_analysis_defaults,
        iteration_count=200,
        seed=11,
    )

    assert result["status"] == "completed"
    assert 0 <= result["combine"]["passProbability"] <= 1
    assert {"standard", "consistency"} == set(result["payoutPaths"])
    assert result["economics"]["standard"]["paths"]["standard"]["projectXApiMonthly"] == 14.5
    assert "p50SessionsToPassEndToEnd" in result["combine"]
    assert "p50SessionsFromPurchaseToFirstPayoutEndToEnd" in result["payoutPaths"]["standard"]
    assert "medianInitialPurchaserNetCashOutcome" in result["economics"]["standard"]["paths"]["standard"]
    assert result["recommendation"]["preferredPurchasePlan"] in result["economics"]
    assert result["definitions"]["probabilityScope"].startswith("one purchase attempt")
    assert [item["months"] for item in result["timeBuckets"]] == [1, 2, 4, 5, 6, 9, 12]
    six_months = next(item for item in result["timeBuckets"] if item["months"] == 6)
    assert six_months["tradingSessions"] == 126
    standard_cost = six_months["plans"]["standard"]["costIfCombinePassesInThisMonth"]
    assert standard_cost["total"] == 6 * 49 + 149 + 6 * 14.5
    assert set(six_months["payoutPaths"]) == {"standard", "consistency"}


def test_topstep_lifecycle_mc_does_not_present_success_only_timing_as_all_purchaser_median() -> None:
    start = datetime(2026, 1, 5, 15, tzinfo=UTC)
    equity = 50000.0
    path = []
    for index in range(20):
        path.append({"timestamp": start + timedelta(days=index), "equity": equity - 100})
        equity -= 100
        path.append({"timestamp": start + timedelta(days=index, hours=3), "equity": equity})

    result = run_prop_program_lifecycle_monte_carlo(
        equity_path=path,
        initial_balance=50000,
        program_config=RUN_TEMPLATE_TOPSTEP_50K.program_analysis_defaults,
        iteration_count=100,
        seed=19,
    )

    economics = result["economics"]["standard"]["paths"]["standard"]
    assert result["combine"]["passProbability"] < 0.5
    assert result["combine"]["p50SessionsToPassEndToEnd"] is None
    assert result["payoutPaths"]["standard"]["p50SessionsFromPurchaseToFirstPayoutEndToEnd"] is None
    assert economics["medianInitialPurchaserNetCashOutcome"] < 0
    assert economics["probabilityOfPositiveNetCashOutcome"] == 0
    assert result["recommendation"]["worthIt"] is False
