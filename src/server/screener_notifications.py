"""Redis bridge from Screeners action requests into existing notification services."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Any, Mapping

from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel

from .notification_settings import NotificationDispatcher, NotificationSettingsManager
from .notifications import Notification, NotificationManager


LOGGER = logging.getLogger(__name__)
REQUEST_CHANNEL = "screeners.notification.request"
RESULT_CHANNEL = "screeners.notification.result"


class ScreenerNotificationBridge:
    def __init__(
        self,
        *,
        redis_manager: RedisClientManager,
        settings: NotificationSettingsManager,
        dispatcher: NotificationDispatcher,
        notifications: NotificationManager,
        websocket_hub: Any | None,
    ) -> None:
        self._redis_manager = redis_manager
        self._channel = PubSubChannel(redis_manager)
        self._settings = settings
        self._dispatcher = dispatcher
        self._notifications = notifications
        self._hub = websocket_hub
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._run(), name="screener-notification-bridge"
            )

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        from ati_shared_sdk.common.event_consumers import consume_events
        async def handle(message):
            if isinstance(message, Mapping):
                await self._handle(message)
        await consume_events(self._channel, REQUEST_CHANNEL, handle, logger=LOGGER)

    async def _handle(self, request: Mapping[str, Any]) -> None:
        action_id = str(request.get("actionId") or "")
        event_id = str(request.get("eventId") or "")
        channel = str(request.get("channel") or "").lower()
        status = "FAILED"
        code = "notification_request_invalid"
        result: dict[str, Any] = {}
        idempotency_key = str(request.get("idempotencyKey") or "")
        claimed = False
        if action_id and event_id and idempotency_key and channel in {"browser", "telegram"}:
            try:
                client = await self._redis_manager.get_client()
                claimed = bool(
                    await client.set(
                        f"screeners:notification:idempotency:{idempotency_key}",
                        "claimed",
                        nx=True,
                        ex=7 * 24 * 60 * 60,
                    )
                )
                if claimed:
                    status, code, result = await self._deliver(request, channel)
                else:
                    status, code, result = (
                        "SENT",
                        "notification_already_delivered",
                        {"deduplicated": True},
                    )
            except Exception:
                LOGGER.warning(
                    "Screener notification request failed",
                    extra={"action_id": action_id, "channel": channel},
                    exc_info=True,
                )
                code = "notification_delivery_failed"
        if claimed and status != "SENT":
            with suppress(Exception):
                client = await self._redis_manager.get_client()
                await client.delete(
                    f"screeners:notification:idempotency:{idempotency_key}"
                )
        response = {
            "schemaVersion": "screeners.notification-result.v1",
            "actionId": action_id,
            "eventId": event_id,
            "channel": channel,
            "status": status,
            "result": result if status == "SENT" else {},
            "error": {} if status == "SENT" else {"code": code},
        }
        await self._channel.publish(RESULT_CHANNEL, response)

    async def _deliver(
        self, request: Mapping[str, Any], channel: str
    ) -> tuple[str, str, dict[str, Any]]:
        settings = await self._settings.get_settings()
        preferences = settings.get_preferences("screeners")
        if channel == "browser":
            if not preferences.chrome:
                return "BLOCKED", "notification_channel_disabled", {}
            if self._hub is None:
                return "UNAVAILABLE", "notification_browser_unavailable", {}
            notification = await self._notifications.push(
                str(request.get("message") or "Screener event"),
                level="info",
                category="screeners",
                title=str(request.get("title") or "Screener"),
                metadata={
                    "event": "screeners",
                    "eventId": request.get("eventId"),
                    "screenerPayload": dict(request.get("payload") or {}),
                    "deliveryChannels": ["browser"],
                },
            )
            await self._hub.broadcast("notifications", notification.to_dict())
            return "SENT", "notification_delivered", {
                "notificationId": notification.id
            }
        notification = Notification(
            message=str(request.get("message") or "Screener event"),
            category="screeners",
            title=str(request.get("title") or "Screener"),
            metadata={"event": "screeners", "eventId": request.get("eventId")},
        )
        outcome = await self._dispatcher.dispatch_channel(notification, "telegram")
        status = str(outcome["status"])
        return status, str(outcome["code"]), {"delivered": status == "SENT"}


__all__ = ["ScreenerNotificationBridge"]
