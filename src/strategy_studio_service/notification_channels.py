"""Notification channel names for Strategy Studio."""

import os

STUDIO_NOTIFICATIONS_REDIS_CHANNEL = (
    os.environ.get("STRATEGY_STUDIO_NOTIFICATIONS_REDIS_CHANNEL", "").strip()
    or "cloud.strategy_studio.notifications"
)
STUDIO_NOTIFICATIONS_WEBSOCKET_TOPIC = "notifications"
