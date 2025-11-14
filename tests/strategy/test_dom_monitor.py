from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from src.strategy.resources import StrategySubscriptionDemand
from src.strategy_service.application import _refresh_dom_strategies


class _StubStrategy:
    def __init__(self, name: str, *, active: bool = True) -> None:
        self.name = name
        self.active = active
        self.identifier = None


class _StubManager:
    def __init__(self, strategies: list[_StubStrategy]) -> None:
        self._strategies = strategies

    def iter_strategies(self) -> list[_StubStrategy]:
        return list(self._strategies)


class _StubTelemetry:
    def __init__(self, snapshots: dict[str, dict[str, object]]) -> None:
        self._snapshots = snapshots

    def snapshot(self, key: str) -> dict[str, object]:
        if key not in self._snapshots:
            raise KeyError(key)
        return self._snapshots[key]


class _StubResources:
    def __init__(
        self,
        strategies: list[_StubStrategy],
        demands: dict[str, StrategySubscriptionDemand | None],
    ) -> None:
        self.manager = _StubManager(strategies)
        self._demands = demands
        self.refresh_dom_stream = AsyncMock()
        self._attempts: dict[str, float] = {}

    def derive_subscription_target(
        self, strategy: _StubStrategy
    ) -> StrategySubscriptionDemand | None:
        return self._demands.get(strategy.name)

    def last_dom_refresh_attempt(self, strategy_id: str) -> float | None:
        return self._attempts.get(strategy_id)

    def record_dom_refresh_attempt(self, strategy_id: str, timestamp: float) -> None:
        self._attempts[strategy_id] = timestamp


@pytest.mark.anyio
async def test_refresh_dom_strategies_skips_non_dom_demands() -> None:
    dom_strategy = _StubStrategy("dom-alpha")
    candle_strategy = _StubStrategy("candle-beta")
    now = datetime.now(timezone.utc)
    last_dt = now - timedelta(minutes=5)
    telemetry_payload = {
        "dom-alpha": {
            "summary": {"awaiting_data": True},
            "data_push": {"last_data_timestamp": last_dt.isoformat()},
        },
        "candle-beta": {
            "summary": {"awaiting_data": True},
            "data_push": {"last_data_timestamp": last_dt.isoformat()},
        },
    }
    telemetry = _StubTelemetry(telemetry_payload)
    demands = {
        "dom-alpha": StrategySubscriptionDemand(
            symbol="ES",
            timeframe="1M",
            streams=frozenset({"dom"}),
        ),
        "candle-beta": StrategySubscriptionDemand(
            symbol="ES",
            timeframe="1M",
            streams=frozenset({"bar"}),
        ),
    }
    resources = _StubResources([dom_strategy, candle_strategy], demands)

    await _refresh_dom_strategies(
        resources,
        telemetry,
        now=now,
        loop_monotonic=100.0,
        stale_threshold=60.0,
        interval=15.0,
    )

    assert resources.refresh_dom_stream.await_count == 1
    refreshed_strategy = resources.refresh_dom_stream.await_args[0][0]
    assert isinstance(refreshed_strategy, _StubStrategy)
    assert refreshed_strategy.name == "dom-alpha"
    assert resources.last_dom_refresh_attempt("dom-alpha") == pytest.approx(100.0)
    assert resources.last_dom_refresh_attempt("candle-beta") is None


@pytest.mark.anyio
async def test_refresh_dom_strategies_handles_missing_demands() -> None:
    strategy = _StubStrategy("orphan")
    now = datetime.now(timezone.utc)
    telemetry = _StubTelemetry(
        {
            "orphan": {
                "summary": {"awaiting_data": True},
                "data_push": {"last_data_timestamp": now.isoformat()},
            }
        }
    )
    resources = _StubResources([strategy], {"orphan": None})

    await _refresh_dom_strategies(
        resources,
        telemetry,
        now=now,
        loop_monotonic=25.0,
        stale_threshold=60.0,
        interval=15.0,
    )

    resources.refresh_dom_stream.assert_not_awaited()


@pytest.mark.anyio
async def test_refresh_dom_strategies_stops_retrying_within_interval() -> None:
    strategy = _StubStrategy("dom-alpha")
    now = datetime.now(timezone.utc)
    stale_dt = now - timedelta(minutes=10)
    telemetry = _StubTelemetry(
        {
            "dom-alpha": {
                "summary": {"awaiting_data": True},
                "data_push": {"last_data_timestamp": stale_dt.isoformat()},
            }
        }
    )
    resources = _StubResources(
        [strategy],
        {
            "dom-alpha": StrategySubscriptionDemand(
                symbol="ES",
                timeframe="1M",
                streams=frozenset({"dom"}),
            )
        },
    )

    await _refresh_dom_strategies(
        resources,
        telemetry,
        now=now,
        loop_monotonic=50.0,
        stale_threshold=60.0,
        interval=15.0,
    )
    assert resources.refresh_dom_stream.await_count == 1

    resources.refresh_dom_stream.reset_mock()

    await _refresh_dom_strategies(
        resources,
        telemetry,
        now=now,
        loop_monotonic=55.0,
        stale_threshold=60.0,
        interval=15.0,
    )

    resources.refresh_dom_stream.assert_not_awaited()
