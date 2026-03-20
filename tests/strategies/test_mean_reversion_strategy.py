from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from src.strategies.candle import CandleSubscriptionStrategy
from src.strategies.mean_reversion_strategy import MeanReversionStrategy


@pytest.mark.asyncio
async def test_on_start_backfill_timeout_does_not_raise_and_attempts_ib_fallback(monkeypatch) -> None:
    strategy = MeanReversionStrategy(name="mr", symbol="MNQ", interval="5m")
    monkeypatch.setattr(CandleSubscriptionStrategy, "on_start", AsyncMock(return_value=None))
    strategy._await_market_data_ready_and_subscribe = AsyncMock(return_value=None)  # type: ignore[method-assign]
    strategy._telemetry_set_phase_status = lambda *args, **kwargs: None  # type: ignore[method-assign]

    force_ib_calls: list[bool] = []

    async def _timeout_load_history_records(**kwargs):
        force_ib_calls.append(bool(kwargs.get("force_ib", False)))
        raise asyncio.TimeoutError

    strategy._load_history_records = _timeout_load_history_records  # type: ignore[method-assign]

    await strategy.on_start()

    assert force_ib_calls == [False, True]
