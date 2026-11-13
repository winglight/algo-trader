import json
from decimal import Decimal

from src.strategy_spec_service.combination_comparison import compare_days, day_metrics


def day(date, pnl, **values):
    return dict(session_date=date, state="COMPLETE", net_pnl=Decimal(pnl), trade_count=1,
                scan_plan_hash="same-evidence", selection_policy="v2", consumed_scan_hashes=["candidate-event"], **values)


def row(identity):
    return dict(combo_id=identity, strategy_name=identity, version_id=1, version_label="v1",
                snapshot_json=json.dumps(dict(screenerId="small", definitionHash="frozen",
                                              selection={"dailyLimit": 3}, execution={"initialCash": 10000})))


def test_missing_days_are_not_zero_and_drawdown_starts_at_initial_equity():
    metrics = day_metrics([day("2026-11-02", "-5"), day("2026-11-03", "3"),
                           dict(session_date="2026-11-04", state="WAITING_DATA", net_pnl=None)])
    assert metrics["netRealizedPnl"] == "-2"
    assert metrics["dailyRealizedMaxDrawdown"] == "5"
    assert metrics["completeDays"] == 2


def test_compare_only_common_complete_days_with_matching_evidence():
    result = compare_days([(row("orb"), [day("2026-11-02", "100"), day("2026-11-03", "-2")]),
                           (row("vwap"), [day("2026-11-03", "4")])])
    assert result["comparable"] is True
    assert result["drawdownBasis"] == 'FIVE_MINUTE_OPEN_CLOSE_EQUITY'
    assert result["commonDates"] == ["2026-11-03"]
    assert [i["netRealizedPnl"] for i in result["items"]] == ["-2", "4"]
    assert [i["availableCompleteDays"] for i in result["items"]] == [2, 1]


def test_missing_selection_evidence_does_not_allow_comparison():
    missing = day("2026-11-02", "5")
    missing.pop("scan_plan_hash")
    result = compare_days([(row("orb"), [missing]), (row("vwap"), [day("2026-11-02", "4")])])
    assert result["comparable"] is False
    assert result["commonDates"] == []
    assert result["items"][0]["netRealizedPnl"] is None


def test_different_economics_are_visible_and_not_ranked():
    other = row("vwap")
    snapshot = json.loads(other["snapshot_json"])
    snapshot["execution"]["initialCash"] = 20000
    other["snapshot_json"] = json.dumps(snapshot)
    result = compare_days([(row("orb"), [day("2026-11-02", "5")]), (other, [day("2026-11-02", "4")])])
    assert result["comparable"] is False
    assert result["differences"] == ["execution"]


def test_same_plan_with_changed_candidate_revisions_is_not_same_evidence():
    changed = day("2026-11-02", "5")
    changed["consumed_scan_hashes"] = ["later-filtered-event"]
    result = compare_days([(row("orb"), [changed]), (row("vwap"), [day("2026-11-02", "4")])])
    assert result["comparable"] is False


def test_portfolio_metrics_keep_actual_five_minute_equity_and_net_trade_results():
    first = day('2026-11-02', '-10', gross_pnl='-8', fees='2', portfolio_metrics_json=json.dumps({
        'initialCash': '10000', 'winningTrades': 0, 'grossProfit': '0', 'grossLoss': '10', 'selectedCount': 2,
        'equityPoints': [{'at': '2026-11-02T15:00:00Z', 'equity': '9980'}, {'at': '2026-11-02T16:00:00Z', 'equity': '9990'}]}))
    second = day('2026-11-03', '30', gross_pnl='32', fees='2', portfolio_metrics_json={
        'initialCash': '9990', 'winningTrades': 1, 'grossProfit': '30', 'grossLoss': '0', 'selectedCount': 1,
        'equityPoints': [{'at': '2026-11-03T15:00:00Z', 'equity': '10020'}]})
    result = day_metrics([first, second], initial_cash=10000)
    assert result['netRealizedPnl'] == '20' and result['returnPercent'] == .2
    assert result['winRate'] == .5 and result['profitFactor'] == 3
    assert result['maxDrawdown'] == '20' and result['dailyRealizedMaxDrawdown'] == '10'
    assert result['grossRealizedPnl'] == '24' and result['fees'] == '4'
    assert result['selectedCount'] == 3
    assert result['equityCurve'][-1]['equity'] == '10020'
    # Restricting comparison to the second day must exclude previous-day PnL.
    common = day_metrics([second], initial_cash=10000)
    assert common['equityCurve'][-1]['equity'] == '10030'
    assert common['maxDrawdown'] == '0'
