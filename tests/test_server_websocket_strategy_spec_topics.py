from __future__ import annotations

import pytest

from src.server.config import AppSettings
from src.server.websocket import WebSocketHub


@pytest.mark.asyncio
async def test_strategy_spec_dashboard_topics_are_subscribable() -> None:
    settings = AppSettings(strategy_spec_service_url="http://strategy-spec-service:8114")
    hub = WebSocketHub(allowed_topics=settings.websocket_channels)

    response = await hub.route_message(
        "client-1",
        {
            "action": "subscribe",
            "topics": [
                "strategy_spec.runtime",
                "strategy_spec.runtime.deployment.42",
                "strategy_spec.subscription_status",
            ],
        },
    )

    assert response == {
        "type": "ack",
        "action": "subscribe",
        "topics": [
            "strategy_spec.runtime",
            "strategy_spec.runtime.deployment.42",
            "strategy_spec.subscription_status",
        ],
    }
