"""Notification delivery preferences and dispatch helpers."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, MutableMapping

import httpx

__all__ = [
    "ChannelPreferences",
    "NotificationSettings",
    "NotificationSettingsManager",
    "NotificationDispatcher",
]


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _clean_time(value: str | None, fallback: str) -> str:
    if not value:
        return fallback
    candidate = value.strip()
    if len(candidate) == 5 and candidate[2] == ":":
        hours, minutes = candidate.split(":", 1)
        if hours.isdigit() and minutes.isdigit():
            hour = int(hours)
            minute = int(minutes)
            if 0 <= hour < 24 and 0 <= minute < 60:
                return f"{hour:02d}:{minute:02d}"
    return fallback


@dataclass(slots=True)
class ChannelPreferences:
    """Per-event delivery preferences for each channel."""

    chrome: bool = True
    telegram: bool = False
    email: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "chrome": bool(self.chrome),
            "telegram": bool(self.telegram),
            "email": bool(self.email),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "ChannelPreferences":
        if data is None:
            return cls()
        return cls(
            chrome=_bool(data.get("chrome"), True),
            telegram=_bool(data.get("telegram"), False),
            email=_bool(data.get("email"), False),
        )


@dataclass(slots=True)
class TradingReminderSettings:
    """Notification channel preferences for trading reminders."""

    start_time: str = "20:30"
    end_time: str = "22:30"
    browser_enabled: bool = True
    telegram_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "startTime": self.start_time,
            "endTime": self.end_time,
            "browser": self.browser_enabled,
            "telegram": self.telegram_enabled,
        }

    @classmethod
    def from_mapping(
        cls, data: Mapping[str, Any] | None, *, default_start: str = "20:30", default_end: str = "22:30"
    ) -> "TradingReminderSettings":
        if data is None:
            return cls()
        return cls(
            start_time=_clean_time(str(data.get("startTime")), default_start),
            end_time=_clean_time(str(data.get("endTime")), default_end),
            browser_enabled=_bool(data.get("browser"), True),
            telegram_enabled=_bool(data.get("telegram"), False),
        )


@dataclass(slots=True)
class NotificationSettings:
    """Runtime representation of persisted notification preferences."""

    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    email_enabled: bool = False
    email_address: str = ""
    modules: dict[str, ChannelPreferences] = field(default_factory=dict)
    reminder: TradingReminderSettings = field(default_factory=TradingReminderSettings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram": {
                "enabled": bool(self.telegram_enabled),
                "botToken": self.telegram_bot_token,
                "chatId": self.telegram_chat_id,
            },
            "email": {
                "enabled": bool(self.email_enabled),
                "address": self.email_address,
            },
            "modules": {key: prefs.to_dict() for key, prefs in self.modules.items()},
            "reminder": self.reminder.to_dict(),
        }

    def get_preferences(self, event_key: str) -> ChannelPreferences:
        return self.modules.get(event_key) or self.modules.get("default") or ChannelPreferences()

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any] | None,
        *,
        module_definitions: Mapping[str, str],
        defaults: "NotificationSettings | None" = None,
    ) -> "NotificationSettings":
        base = defaults or NotificationSettings()
        if data is None:
            return copy.deepcopy(base)

        telegram = data.get("telegram") if isinstance(data, MutableMapping) else {}
        email = data.get("email") if isinstance(data, MutableMapping) else {}
        modules_data = data.get("modules") if isinstance(data, MutableMapping) else {}

        modules: dict[str, ChannelPreferences] = {}
        for key in module_definitions:
            source = modules_data.get(key) if isinstance(modules_data, Mapping) else None
            modules[key] = ChannelPreferences.from_mapping(source)

        reminder = TradingReminderSettings.from_mapping(data.get("reminder") if isinstance(data, Mapping) else None)

        return cls(
            telegram_enabled=_bool((telegram or {}).get("enabled"), base.telegram_enabled),
            telegram_bot_token=str((telegram or {}).get("botToken") or base.telegram_bot_token),
            telegram_chat_id=str((telegram or {}).get("chatId") or base.telegram_chat_id),
            email_enabled=_bool((email or {}).get("enabled"), base.email_enabled),
            email_address=str((email or {}).get("address") or base.email_address),
            modules=modules,
            reminder=reminder,
        )


class NotificationSettingsManager:
    """Load and persist notification preference data."""

    DEFAULT_MODULES: Mapping[str, str] = {
        "default": "General Notifications",
        "order_filled": "Order Filled",
        "position_opened": "Position Opened",
        "position_closed": "Position Closed",
        "risk_rule": "Risk Rule",  # Includes activations/deactivations
        "risk_circuit_breaker": "Risk Circuit Breaker",
        "take_profit": "Take Profit Triggered",
        "stop_loss": "Stop Loss Triggered",
        "strategy_started": "Strategy Started",
        "strategy_stopped": "Strategy Stopped",
        "queue_status": "Queue Status",
    }

    def __init__(
        self,
        *,
        storage_path: str | Path | None = None,
        module_definitions: Mapping[str, str] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._path = Path(storage_path) if storage_path else Path("data/notification_settings.json")
        self._logger = logger or logging.getLogger(__name__)
        self._definitions = dict(self.DEFAULT_MODULES)
        if module_definitions:
            self._definitions.update({str(key): str(value) for key, value in module_definitions.items()})
        self._lock = asyncio.Lock()
        self._settings = NotificationSettings(
            modules={key: ChannelPreferences() for key in self._definitions}
        )
        self._load()

    @property
    def definitions(self) -> Mapping[str, str]:
        return dict(self._definitions)

    async def get_settings(self) -> NotificationSettings:
        async with self._lock:
            return copy.deepcopy(self._settings)

    async def update_settings(self, settings: NotificationSettings) -> NotificationSettings:
        async with self._lock:
            self._settings = copy.deepcopy(settings)
            self._settings.modules.update(
                {key: self._settings.modules.get(key, ChannelPreferences()) for key in self._definitions}
            )
            self._save_unlocked()
            return copy.deepcopy(self._settings)

    def _load(self) -> None:
        try:
            if not self._path.exists():
                return
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            loaded = NotificationSettings.from_mapping(
                raw, module_definitions=self._definitions, defaults=self._settings
            )
            self._settings = loaded
        except Exception as exc:  # pragma: no cover - corrupted file should not crash
            self._logger.warning("Failed to load notification settings: %s", exc)

    def _save_unlocked(self) -> None:
        try:
            if not self._path.parent.exists():
                self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = self._settings.to_dict()
            payload["moduleDefinitions"] = dict(self._definitions)
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # pragma: no cover - disk failure is non deterministic
            self._logger.error("Failed to persist notification settings: %s", exc)


class NotificationDispatcher:
    """Dispatch notifications to external channels based on preferences."""

    def __init__(
        self,
        settings_manager: NotificationSettingsManager,
        *,
        logger: logging.Logger | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings_manager = settings_manager
        self._logger = logger or logging.getLogger(__name__)
        self._client = http_client or httpx.AsyncClient(timeout=10.0)
        self._owns_client = http_client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def dispatch(self, notification: "Notification") -> None:
        settings = await self._settings_manager.get_settings()
        event_key = str(notification.metadata.get("event") or notification.category or "default")
        preferences = settings.get_preferences(event_key)

        tasks = []
        if preferences.telegram and settings.telegram_enabled:
            tasks.append(self._send_telegram(notification, settings))
        if preferences.email and settings.email_enabled:
            tasks.append(self._send_email(notification, settings))

        if not tasks:
            return

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                self._logger.warning("Notification dispatch failed: %s", result)

    async def _send_telegram(self, notification: "Notification", settings: NotificationSettings) -> None:
        if not settings.telegram_bot_token or not settings.telegram_chat_id:
            self._logger.debug("Telegram notifications disabled due to missing credentials")
            return
        message = self._format_message(notification)
        url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
        payload = {"chat_id": settings.telegram_chat_id, "text": message}
        response = await self._client.post(url, json=payload)
        response.raise_for_status()

    async def _send_email(self, notification: "Notification", settings: NotificationSettings) -> None:
        if not settings.email_address:
            self._logger.debug("Email notifications disabled due to missing address")
            return
        # In this reference implementation we log the email payload instead of
        # performing an SMTP transaction. Integrations can override this class
        # or provide a subclass to deliver messages via their preferred provider.
        subject = notification.title or notification.category or "System Notification"
        message = self._format_message(notification)
        self._logger.info(
            "Email notification queued: to=%s subject=%s body=%s",
            settings.email_address,
            subject,
            message,
        )

    @staticmethod
    def _format_message(notification: "Notification") -> str:
        title = notification.title or notification.category or "Notification"
        return f"{title}\n{notification.message}"


try:  # pragma: no cover - avoid circular import at runtime
    from .notifications import Notification
except Exception:  # pragma: no cover - type checking only
    Notification = Any  # type: ignore

