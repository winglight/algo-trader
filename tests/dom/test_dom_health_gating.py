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
async def test_recover_streams_does_not_raise_on_dom_path():
    s = DOMSubscriptionStrategy(name="Dom1")
    s.symbol = "ES"
    s.active = True
    s.enabled = True
    s._restart_dom_listener_task = lambda: True
    await s.recover_streams({"dom"}, reason="unit-test")
