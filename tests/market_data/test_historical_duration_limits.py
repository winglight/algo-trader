"""TWS duration limits must hold for the real yearly backfill requests."""
from datetime import UTC, datetime, timedelta

import pytest

from .test_daily_backfill_progress import END, START, Provider, service_with


@pytest.mark.parametrize("span,expected", [
    (timedelta(days=30), "5 W"),
    (timedelta(days=31), "2 M"),
    (timedelta(days=360), "12 M"),
    (timedelta(days=360, seconds=1), "1 Y"),
    (timedelta(days=361), "1 Y"),
    (timedelta(days=365), "1 Y"),
    (timedelta(days=365, seconds=1), "2 Y"),
    (timedelta(days=730), "2 Y"),
])
def test_duration_boundary_never_sends_thirteen_months(span, expected):
    _, scope = service_with(Provider("QQQ"), "QQQ")
    assert scope["_duration_from_bounds"](START, START + span) == expected


@pytest.mark.parametrize("symbol", ["QQQ", "BTCUSD"])
@pytest.mark.asyncio
async def test_actual_600_day_provider_requests_are_supported_and_keep_early_bars(symbol):
    class BoundedProvider(Provider):
        def __init__(self):
            super().__init__(symbol)
            self.rejected = []

        async def get_historical_data(self, contract, **kwargs):
            amount, unit = kwargs["duration"].split()
            if unit == "M" and int(amount) > 12:
                self.rejected.append(kwargs["duration"])
                raise ValueError("TWS duration months exceed 12")
            return await super().get_historical_data(contract, **kwargs)

    provider = BoundedProvider()
    service, scope = service_with(provider, symbol)
    provider.parse_duration = scope["_parse_duration"]
    rows = await service.fetch_direct_bars(symbol, timeframe="bar_1d", start=START, end=END)
    assert not provider.rejected
    assert len(provider.calls) == 2
    assert provider.calls[0]["duration"] == "1 Y"
    # Adjacent provider windows intentionally overlap. Shared cache owns
    # deduplication; every real early source timestamp must still be present.
    stamps = {datetime.fromisoformat(r["timestamp"]) for r in rows}
    assert stamps == {b.time for b in provider.bars}
    assert min(stamps) < START + timedelta(days=3)


def test_leap_year_annual_window_uses_supported_year_unit():
    _, scope = service_with(Provider("QQQ"), "QQQ")
    end = datetime(2024, 2, 29, tzinfo=UTC)
    assert scope["_duration_from_bounds"](end - timedelta(days=365), end) == "1 Y"
