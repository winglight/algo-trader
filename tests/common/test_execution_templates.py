from __future__ import annotations

from decimal import Decimal

import pytest

from ati_shared_sdk.common.execution_templates import (
    FEE_PROFILE_ALPACA_US_EQUITY_PAPER,
    FEE_PROFILE_TOPSTEP_FUTURES,
    FEE_PROFILE_TOPSTEP_MNQ,
    RISK_TOPSTEP_50K,
    RUN_TEMPLATE_ALPACA_PAPER,
    RUN_TEMPLATE_DEFAULT,
    RUN_TEMPLATE_TOPSTEP_50K,
    FeeFill,
    UnsupportedFeeInstrumentError,
    UnknownFeeProfileError,
    calculate_fill_fees,
    content_hash,
    get_fee_profiles,
    get_spec_templates,
    get_task_templates,
    resolve_fee_profile,
    resolve_spec_template,
)
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule


def test_versioned_catalog_contains_required_phase_zero_templates() -> None:
    assert {item.template_id for item in get_task_templates()} == {
        "run_template.default",
        "run_template.topstep_50k_combine",
        "run_template.alpaca_us_equity_paper",
    }
    assert {item.template_id for item in get_spec_templates()} == {
        "risk_template.topstep_50k_combine",
        "ee_template.topstep_50k_combine",
    }
    assert {item.fee_profile_id for item in get_fee_profiles()} == {
        "fee_profile.ibkr_default.v1",
        "fee_profile.topstepx_index_futures.2026_08_02",
        "fee_profile.alpaca_us_equity_paper.2026_06",
    }
    assert RUN_TEMPLATE_DEFAULT.defaults_for("backtest")["execution"]["initialCash"] == 100000
    assert RUN_TEMPLATE_TOPSTEP_50K.defaults_for("simulation")["execution"]["initialCash"] == 50000
    assert RUN_TEMPLATE_TOPSTEP_50K.instrument_policy.allowed_roots == [
        "ES", "MES", "NQ", "MNQ", "RTY", "M2K", "YM", "MYM"
    ]
    assert RUN_TEMPLATE_TOPSTEP_50K.template_version == "2026.08.02.1"
    assert RUN_TEMPLATE_TOPSTEP_50K.program_analysis_defaults["projectXApiMonthly"] == 14.5
    assert RUN_TEMPLATE_ALPACA_PAPER.instrument_policy.asset_classes == ["STK"]


def test_fee_catalog_exposes_latest_topstep_profile_and_resolves_legacy_id() -> None:
    topstep_catalog_ids = {
        profile.fee_profile_id
        for profile in get_fee_profiles()
        if "topstepx" in profile.fee_profile_id
    }

    assert topstep_catalog_ids == {"fee_profile.topstepx_index_futures.2026_08_02"}
    assert resolve_fee_profile("fee_profile.topstepx.2026_07_20").fee_profile_id == (
        "fee_profile.topstepx.2026_07_20"
    )


def test_template_hashes_are_stable_and_materialization_is_isolated() -> None:
    template = resolve_spec_template("risk_template.topstep_50k_combine", version="2026.08.02.1")
    expected = content_hash(template.model_dump(by_alias=True, exclude={"template_hash"}, mode="json"))
    assert template.template_hash == expected
    materialized = template.materialize()
    materialized["target"]["symbols"] = ["NQ"]
    assert resolve_spec_template("risk_template.topstep_50k_combine").spec["target"]["symbols"] == [
        "ES", "MES", "NQ", "MNQ", "RTY", "M2K", "YM", "MYM"
    ]


def test_topstep_ee_template_is_complete_and_uses_generic_rules() -> None:
    template = resolve_spec_template("ee_template.topstep_50k_combine", version="2026.08.02.1")
    layers = template.spec["strategyEESpec"]["layers"]

    assert [rule["type"] for rule in layers["risk"]] == ["hardStop"]
    assert [rule["type"] for rule in layers["profit"]] == ["takeProfit"]
    assert [rule["type"] for rule in layers["state"]] == ["emergencyExit"]
    assert layers["state"][0]["params"]["trigger"] == "account_risk_exit_intent"
    assert all(not rule["type"].lower().startswith("topstep") for rules in layers.values() for rule in rules)


def test_topstep_risk_template_enables_responsible_daily_loss_limit() -> None:
    account_rules = RISK_TOPSTEP_50K.spec["rules"]["account"]
    daily_loss = next(rule for rule in account_rules if rule["ruleId"] == "period_loss_limit.trading_session")
    trailing_mll = next(rule for rule in account_rules if rule["ruleId"] == "equity_floor.trailing_eod_balance")

    assert daily_loss["enabled"] is True
    assert daily_loss["params"]["amount"] == 1000
    assert daily_loss["params"]["maximumLossLimitRatio"] == 0.5
    assert trailing_mll["params"]["thresholdMode"] == "trailing_eod_balance"
    assert trailing_mll["params"]["amount"] == 2000
    assert trailing_mll["params"]["upperLock"] == 50000


def test_topstep_mnq_fee_uses_round_turn_rate_and_rejects_unknown_product() -> None:
    entry = calculate_fill_fees(
        FEE_PROFILE_TOPSTEP_MNQ,
        FeeFill(product="MNQ", assetClass="FUT", side="buy", quantity=2, price=20000),
    )
    exit_fill = calculate_fill_fees(
        FEE_PROFILE_TOPSTEP_MNQ,
        FeeFill(product="MNQ", assetClass="FUT", side="sell", quantity=2, price=20010),
    )
    assert entry.total == Decimal("1.22000000")
    assert exit_fill.total == Decimal("1.22000000")
    assert entry.total + exit_fill.total == Decimal("2.44000000")
    with pytest.raises(UnsupportedFeeInstrumentError):
        calculate_fill_fees(
            FEE_PROFILE_TOPSTEP_MNQ,
            FeeFill(product="NQ", assetClass="FUT", side="buy", quantity=1, price=20000),
        )


@pytest.mark.parametrize(
    ("product", "round_turn"),
    [("ES", "3.78"), ("MES", "1.22"), ("NQ", "3.78"), ("MNQ", "1.22"),
     ("RTY", "3.78"), ("M2K", "1.22"), ("YM", "3.78"), ("MYM", "1.22")],
)
def test_topstep_index_future_fee_profile_uses_official_product_rates(
    product: str,
    round_turn: str,
) -> None:
    buy = calculate_fill_fees(
        FEE_PROFILE_TOPSTEP_FUTURES,
        FeeFill(product=product, assetClass="FUT", side="buy", quantity=1, price=20000),
    )
    sell = calculate_fill_fees(
        FEE_PROFILE_TOPSTEP_FUTURES,
        FeeFill(product=f"{product}Z26", assetClass="FUT", side="sell", quantity=1, price=20000),
    )
    assert buy.total + sell.total == Decimal(round_turn).quantize(Decimal("0.00000001"))


def test_alpaca_fee_profile_applies_sell_only_regulatory_fees() -> None:
    buy = calculate_fill_fees(
        FEE_PROFILE_ALPACA_US_EQUITY_PAPER,
        FeeFill(product="AAPL", assetClass="STK", side="buy", quantity=100, price=200),
    )
    sell = calculate_fill_fees(
        FEE_PROFILE_ALPACA_US_EQUITY_PAPER,
        FeeFill(product="AAPL", assetClass="STK", side="sell", quantity=100, price=200),
    )
    assert buy.total == Decimal("0E-8")
    assert sell.total == Decimal("0.44000000")


def test_unknown_fee_profile_is_never_implicitly_free() -> None:
    with pytest.raises(UnknownFeeProfileError):
        resolve_fee_profile("fee_profile.missing")


def test_generic_equity_floor_and_objective_rules_use_runtime_context() -> None:
    floor = evaluate_runtime_risk_rule(
        {"ruleId": "floor", "type": "equity_floor", "params": {"initialBalance": 50000, "amount": 2000, "operator": "lte", "classification": "hard_breach"}},
        scope="account",
        signal={},
        runtime_context={"account": {"realtimeEquityAfterFees": 48000}},
    )
    objective = evaluate_runtime_risk_rule(
        {"ruleId": "target", "type": "period_profit_objective", "params": {"amount": 3000, "window": "evaluation_phase", "classification": "objective"}},
        scope="account",
        signal={},
        runtime_context={"account": {"periodNetPnl": 3100}},
    )
    assert floor is not None and floor["decision"] == "block"
    assert objective is not None and objective["decision"] == "allow"
    assert objective["metrics"]["objectiveMet"] is True


def test_position_limit_is_expressed_with_generic_product_multiplier() -> None:
    decision = evaluate_runtime_risk_rule(
        {"ruleId": "position", "type": "position_limit", "params": {"maxMiniEquivalent": 5, "productMultipliers": {"MNQ": 0.1}}},
        scope="order",
        signal={"symbol": "MNQ", "quantity": 2},
        runtime_context={"position": {"miniEquivalent": 4.9}},
    )
    assert decision is not None
    assert decision["decision"] == "block"
    assert decision["metrics"]["proposedMiniEquivalent"] == pytest.approx(5.1)
