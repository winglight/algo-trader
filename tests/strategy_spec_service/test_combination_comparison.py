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
