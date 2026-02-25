import asyncio
from datetime import datetime, timezone

import pytest

from src.strategies.dom import DOMSubscriptionStrategy


class Facade:
    def __init__(self):
        self.refresh_calls = 0

    async def ensure_stream_active(self, name: str, stream: str):
        return False

    async def refresh_subscription(self, name: str):
        self.refresh_calls += 1
        return False


class ActiveFacade(Facade):
    async def ensure_stream_active(self, name: str, stream: str):
        return True


@pytest.mark.asyncio
async def test_health_check_skips_refresh_on_recent_filtered():
    s = DOMSubscriptionStrategy(name="Dom1")
    s.symbol = "ES"
    s.active = True
    s.enabled = True
    s.dom_stream_health_check_interval = 30.0
    s._last_dom_rejected_at = datetime.now(timezone.utc)
    facade = Facade()
    s._market_data_subscription_health = facade
    await s._verify_dom_stream_health()
    assert facade.refresh_calls == 0


@pytest.mark.asyncio
async def test_health_check_does_not_force_restart_when_stream_active():
    s = DOMSubscriptionStrategy(name="Dom1")
    s.symbol = "ES"
    s.active = True
    s.enabled = True
    s.dom_stream_health_check_interval = 30.0
    s._last_dom_snapshot_at = datetime(2026, 2, 24, 0, 0, tzinfo=timezone.utc)
    facade = ActiveFacade()
    s._market_data_subscription_health = facade

    called = False

    async def _sentinel_force_refresh(**_: object) -> None:
        nonlocal called
        called = True

    s._force_dom_client_refresh = _sentinel_force_refresh  # type: ignore[method-assign]
    await s._verify_dom_stream_health()
    assert called is False


@pytest.mark.asyncio
async def test_recover_streams_does_not_raise_on_dom_path():
    s = DOMSubscriptionStrategy(name="Dom1")
    s.symbol = "ES"
    s.active = True
    s.enabled = True
    s._restart_dom_listener_task = lambda: True
    await s.recover_streams({"dom"}, reason="unit-test")


def test_build_dom_event_includes_data_quality_fields():
    s = DOMSubscriptionStrategy(name="Dom1")
    s.symbol = "ES"
    event = s._build_dom_event(
        {
            "symbol": "ES",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "bids": [{"price": 10, "size": 3}],
            "asks": [{"price": 11, "size": 4}],
            "best_bid": 10,
            "best_ask": 11,
            "mid_price": 10.5,
            "spread": 1,
        }
    )
    assert "data_quality" in event
    assert "dom_rate_hz" in event
    assert "stream_lag_ms" in event
    dq = event["data_quality"]
    assert isinstance(dq, dict)
    assert dq.get("status") in {"GREEN", "YELLOW", "RED"}
