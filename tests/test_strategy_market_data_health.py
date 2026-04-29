from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.strategy.resources import StrategyMarketDataCoordinator


class _Client:
    def __init__(self, payload):
        self._payload = payload

    async def healthz(self):
        return self._payload


@pytest.mark.asyncio
async def test_market_data_ready_accepts_stream_only_degradation() -> None:
    coordinator = StrategyMarketDataCoordinator(
        SimpleNamespace(_client=None),
        owner_id="strategy-service",
        throttles={},
    )
    coordinator._reconciliation_client = _Client(
        {
            "status": "degraded",
            "dependencies": {
                "provider": True,
                "indexer": True,
                "ib": True,
                "streams": False,
            },
            "upstream": {
                "ib_connection_required": True,
                "stale_stream_count": 1,
            },
            "stream_status": "degraded",
        }
    )

    ready, reason = await coordinator.market_data_ready("test-strategy")

    assert ready is True
    assert reason is None
