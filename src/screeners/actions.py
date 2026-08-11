"""Side-effect action boundary for Screener events."""

from __future__ import annotations

from enum import StrEnum


class ScreenerActionType(StrEnum):
    BROWSER_NOTIFICATION = "BROWSER_NOTIFICATION"
    TELEGRAM_NOTIFICATION = "TELEGRAM_NOTIFICATION"
    CREATE_DEPLOYMENT = "CREATE_DEPLOYMENT"
