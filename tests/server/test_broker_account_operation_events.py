from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.server.routes.broker_accounts import (
    PROFILE_OPERATION_TOPIC,
    _publish_profile_operation,
)


class _Hub:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    async def broadcast(self, topic: str, payload: dict[str, object]) -> None:
        self.events.append((topic, payload))


class _Reporter:
    enabled = True

    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def emit_nowait(self, **payload: object) -> None:
        self.events.append(payload)


@pytest.mark.asyncio
async def test_profile_operation_event_is_secret_free_and_audited() -> None:
    hub = _Hub()
    reporter = _Reporter()
    request = SimpleNamespace(
        state=SimpleNamespace(request_id="request-1"),
        app=SimpleNamespace(
            state=SimpleNamespace(websocket_hub=hub, audit_reporter=reporter)
        ),
    )

    await _publish_profile_operation(
        request,
        action="update",
        profile_id="alpaca_main",
        result={
            "operation_id": "operation-1",
            "revision": 3,
            "secrets": {"api_key": "must-not-leak"},
        },
    )

    assert hub.events[0][0] == PROFILE_OPERATION_TOPIC
    assert hub.events[0][1] == reporter.events[0]["params"]
    assert hub.events[0][1]["profile_id"] == "alpaca_main"
    assert "must-not-leak" not in str(hub.events)

