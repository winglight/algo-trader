from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from src.server.notification_settings import (
    ChannelPreferences,
    NotificationDispatcher,
    NotificationSettings,
    NotificationSettingsManager,
)
from src.server.notifications import Notification, NotificationManager
from src.server.screener_notifications import ScreenerNotificationBridge


class Hub:
    def __init__(self) -> None:
        self.events = []

    async def broadcast(self, event, payload):
        self.events.append((event, payload))


@pytest.mark.asyncio
async def test_strategy_runtime_error_delivery_method_is_configurable() -> None:
    manager = NotificationSettingsManager(settings_path=None)

    assert manager.definitions["strategy_runtime_error"] == "Strategy Runtime Error"
    assert "strategy_runtime_error" in (await manager.get_settings()).modules


async def settings_manager(*, browser=True, telegram=False, configured=False):
    manager = NotificationSettingsManager(settings_path=None)
    current = NotificationSettings(
        telegram_enabled=configured,
        telegram_bot_token="token" if configured else "",
        telegram_chat_id="chat" if configured else "",
        modules={
            **{
                key: ChannelPreferences()
                for key in manager.definitions
            },
            "screeners": ChannelPreferences(chrome=browser, telegram=telegram),
        },
    )
    await manager.update_settings(current)
    return manager


@pytest.mark.asyncio
async def test_browser_notification_allowed_blocked_and_unavailable() -> None:
    request = {
        "eventId": "event-1",
        "title": "HOD",
        "message": "TEST new HOD",
        "payload": {"symbol": "TEST"},
    }
    allowed = await settings_manager(browser=True)
    dispatcher = NotificationDispatcher(
        allowed,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200))
        ),
    )
    hub = Hub()
    bridge = ScreenerNotificationBridge(
        redis_manager=SimpleNamespace(),  # type: ignore[arg-type]
        settings=allowed,
        dispatcher=dispatcher,
        notifications=NotificationManager(dispatcher=dispatcher),
        websocket_hub=hub,
    )
    assert (await bridge._deliver(request, "browser"))[0] == "SENT"
    assert len(hub.events) == 1

    blocked = await settings_manager(browser=False)
    bridge._settings = blocked
    assert (await bridge._deliver(request, "browser"))[0] == "BLOCKED"
    bridge._settings = allowed
    bridge._hub = None
    assert (await bridge._deliver(request, "browser"))[0] == "UNAVAILABLE"
    await dispatcher.aclose()


@pytest.mark.asyncio
async def test_telegram_configuration_and_delivery_failure_are_explicit() -> None:
    unconfigured = await settings_manager(telegram=True, configured=False)
    dispatcher = NotificationDispatcher(
        unconfigured,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(500))),
    )
    notification = Notification(message="TEST HOD", category="screeners", metadata={"event": "screeners"})
    assert (await dispatcher.dispatch_channel(notification, "telegram"))["status"] == "UNAVAILABLE"

    configured = await settings_manager(telegram=True, configured=True)
    dispatcher._settings_manager = configured
    assert (await dispatcher.dispatch_channel(notification, "telegram"))["status"] == "FAILED"
    await dispatcher.aclose()

    successful = NotificationDispatcher(
        configured,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200))
        ),
    )
    assert (await successful.dispatch_channel(notification, "telegram"))["status"] == "SENT"
    await successful.aclose()
