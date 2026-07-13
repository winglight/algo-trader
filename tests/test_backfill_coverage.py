from __future__ import annotations

from datetime import UTC, datetime

import pytest

from scripts.data.run_backfill import _expected_daily_bar_timestamps, _missing_cached_daily_ranges


def test_expected_daily_bar_timestamps_skip_weekends_and_us_market_holidays() -> None:
    timestamps = _expected_daily_bar_timestamps(
        datetime(2025, 1, 17, 5, tzinfo=UTC),
        datetime(2025, 1, 22, 5, tzinfo=UTC),
    )

    assert timestamps == [
        datetime(2025, 1, 17, 5, tzinfo=UTC),
        datetime(2025, 1, 21, 5, tzinfo=UTC),
        datetime(2025, 1, 22, 5, tzinfo=UTC),
    ]


@pytest.mark.asyncio
async def test_missing_cached_daily_ranges_identifies_intermediate_trading_dates() -> None:
    class _Provider:
        async def fetch_bars(self, *_args, **_kwargs):  # type: ignore[no-untyped-def]
            return [
                {"timestamp": datetime(2024, 12, 13, 5, tzinfo=UTC)},
                {"timestamp": datetime(2024, 12, 18, 5, tzinfo=UTC)},
            ]

    gaps = await _missing_cached_daily_ranges(
        _Provider(),  # type: ignore[arg-type]
        symbol="MNQ",
        timeframe="bar_1d",
        start=datetime(2024, 12, 13, 5, tzinfo=UTC),
        end=datetime(2024, 12, 18, 5, tzinfo=UTC),
    )

    assert gaps == [
        (datetime(2024, 12, 16, 5, tzinfo=UTC), datetime(2024, 12, 17, 4, 59, 59, 999999, tzinfo=UTC)),
        (datetime(2024, 12, 17, 5, tzinfo=UTC), datetime(2024, 12, 18, 4, 59, 59, 999999, tzinfo=UTC)),
    ]
