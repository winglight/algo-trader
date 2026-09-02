from __future__ import annotations

from datetime import datetime, timedelta, timezone

from algo_trader_broker_sdk.dto import HistoricalBar
from ati_shared_sdk.common.workflow_runtime import (
    FormulaSessionContext,
    evaluate_formula_features,
)

from src.screeners.enrichment_fields import (
    build_formula_rows,
    float_shares_from_fundamental_report,
    float_shares_from_snapshot,
)


def _bar(day: int, minute: int, volume: float) -> HistoricalBar:
    return HistoricalBar(
        time=datetime(2026, 8, day, 13, minute, tzinfo=timezone.utc),
        open=5.0,
        high=5.2,
        low=4.9,
        close=5.1,
        volume=volume,
        wap=None,
        count=None,
    )


def test_formula_rows_carry_cumulative_volume_through_missing_ib_bars() -> None:
    rows = build_formula_rows(
        "TEST",
        [
            _bar(3, 30, 100),
            # 09:35 ET is intentionally absent on the first session.
            _bar(4, 30, 200),
            _bar(4, 35, 300),
        ],
        current_fields={"sessionCumVolume": 500.0, "price": 5.1},
        evaluation_at=datetime(2026, 8, 4, 13, 36, tzinfo=timezone.utc),
    )

    assert [row["sessionBucket"] for row in rows] == ["09:35", "09:35"]
    assert [row["sessionCumVolume"] for row in rows] == [100.0, 500.0]


def test_relative_volume_is_computed_when_prior_exact_buckets_are_missing() -> None:
    trading_dates = []
    current = datetime(2026, 7, 6, 13, 30, tzinfo=timezone.utc)
    while len(trading_dates) < 21:
        if current.weekday() < 5:
            trading_dates.append(current)
        current += timedelta(days=1)
    bars = [
        HistoricalBar(
            time=value,
            open=5.0,
            high=5.2,
            low=4.9,
            close=5.1,
            volume=100.0,
            wap=None,
            count=None,
        )
        for value in trading_dates
    ]
    evaluation_at = trading_dates[-1].replace(minute=36)
    rows = build_formula_rows(
        "TEST",
        bars,
        current_fields={"sessionCumVolume": 500.0},
        evaluation_at=evaluation_at,
    )
    result = evaluate_formula_features(
        rows,
        {
            "featureOutputs": ["sessionCumVolume", "relative_volume"],
            "derivedFeatures": {
                "relative_volume": (
                    "sessionCumVolume / mean_by_session_time(sessionCumVolume, 20)"
                )
            },
        },
        session_context=FormulaSessionContext.from_rows(rows),
    )[-1]

    assert result["relative_volume"] == 5.0


def test_float_shares_accepts_only_explicit_float_fields() -> None:
    assert float_shares_from_snapshot(
        {"fundamentalRatios": {"MKTCAP": 800_000_000, "TotalFloat": 12_345_678}}
    ) == 12_345_678
    assert float_shares_from_snapshot({"marketCap": 800_000_000}) is None


def test_float_shares_reads_report_snapshot_total_float() -> None:
    report = '<ReportSnapshot><SharesOut TotalFloat="12345678" Total="20000000" /></ReportSnapshot>'
    assert float_shares_from_fundamental_report(report) == 12_345_678
