from datetime import datetime, timedelta, timezone

import pytest

from src.strategies.candle import CandleSubscriptionStrategy


class _Facade:
    async def ensure_stream_active(self, name: str, stream: str) -> bool:
        return True

    async def refresh_subscription(self, name: str) -> bool:
        return True


@pytest.mark.asyncio
async def test_check_bar_stream_health_skips_heavy_recovery_when_stream_active() -> None:
    strategy = CandleSubscriptionStrategy(name="CandleGuard", symbol="NQ", interval="1m")
    strategy.active = True
    strategy.enabled = True
    strategy._market_data_subscription_health = _Facade()
    strategy._last_bar_received_at = datetime.now(timezone.utc) - timedelta(minutes=5)

    called = False

    async def _sentinel_recover(**_: object) -> bool:
        nonlocal called
        called = True
        return True

    strategy._recover_from_bar_inactivity = _sentinel_recover  # type: ignore[method-assign]

    await strategy._check_bar_stream_health()

    assert called is False


def test_candle_symbol_alias_matching_accepts_futures_contract_symbol() -> None:
    strategy = CandleSubscriptionStrategy(name="AliasCheck", symbol="MYM", interval="5m")
    assert strategy._accept_tick({"symbol": "MYMZ6"}) is True
    assert strategy._accept_tick({"symbol": "FUT:MYMZ6"}) is True
    assert strategy._accept_tick({"symbol": "MNQZ6"}) is False


def test_candle_symbol_aliases_refresh_after_symbol_parameter_update() -> None:
    strategy = CandleSubscriptionStrategy(name="AliasRefresh", symbol="MYM", interval="1m")
    strategy.apply_parameter_updates({"symbol": "MNQ"})
    assert strategy._accept_tick({"symbol": "MNQ"}) is True
    assert strategy._accept_tick({"symbol": "MNQZ6"}) is True
