"""Notification center primitives for the FastAPI backend."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable
from uuid import uuid4

__all__ = ["Notification", "NotificationManager"]


@dataclass(slots=True)
class Notification:
    """Represents a notification item delivered to frontend clients."""

    id: str
    message: str
    level: str = "info"
    category: str = "general"
    title: str | None = None
    created_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    read: bool = False
    read_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the notification for API responses."""

        payload = {
            "id": self.id,
            "message": self.message,
            "level": self.level,
            "category": self.category,
            "title": self.title,
            "created_at": self.created_at.isoformat(),
            "read": self.read,
            "read_at": self.read_at.isoformat() if self.read_at else None,
            "metadata": dict(self.metadata),
        }
        return payload


class NotificationManager:
    """Store and manage notification items for the application."""

    def __init__(self, *, max_size: int = 200) -> None:
        self._max_size = max(1, max_size)
        self._notifications: deque[Notification] = deque()
        self._lock = asyncio.Lock()

    async def push(
        self,
        message: str,
        *,
        level: str = "info",
        category: str = "general",
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Notification:
        """Create a new notification and return it."""

        notification = Notification(
            id=uuid4().hex,
            message=message,
            level=level,
            category=category,
            title=title,
            metadata=dict(metadata or {}),
        )
        async with self._lock:
            self._notifications.appendleft(notification)
            while len(self._notifications) > self._max_size:
                self._notifications.pop()
        return notification

    async def list(
        self,
        *,
        limit: int | None = None,
        unread_only: bool = False,
    ) -> list[Notification]:
        """Return notifications sorted from newest to oldest."""

        async with self._lock:
            items = list(self._notifications)
        if unread_only:
            items = [item for item in items if not item.read]
        if limit is not None and limit >= 0:
            items = items[: limit or 0] if limit == 0 else items[:limit]
        return items

    async def stats(self) -> tuple[int, int]:
        """Return the total and unread notification counts."""

        async with self._lock:
            total = len(self._notifications)
            unread = sum(1 for item in self._notifications if not item.read)
        return total, unread

    async def acknowledge(self, notification_id: str) -> Notification | None:
        """Mark a notification as read."""

        now = datetime.now(timezone.utc)
        async with self._lock:
            for item in self._notifications:
                if item.id == notification_id:
                    if not item.read:
                        item.read = True
                        item.read_at = now
                    return item
        return None

    async def acknowledge_many(self, notification_ids: Iterable[str]) -> int:
        """Mark multiple notifications as read."""

        ids = {notification_id for notification_id in notification_ids if notification_id}
        if not ids:
            return 0
        count = 0
        now = datetime.now(timezone.utc)
        async with self._lock:
            for item in self._notifications:
                if item.id in ids and not item.read:
                    item.read = True
                    item.read_at = now
                    count += 1
        return count

    async def acknowledge_all(self) -> int:
        """Mark all notifications as read."""

        now = datetime.now(timezone.utc)
        count = 0
        async with self._lock:
            for item in self._notifications:
                if not item.read:
                    item.read = True
                    item.read_at = now
                    count += 1
        return count

    async def remove(self, notification_id: str) -> bool:
        """Remove a notification if it exists."""

        async with self._lock:
            for index, item in enumerate(self._notifications):
                if item.id == notification_id:
                    del self._notifications[index]
                    return True
        return False

    async def clear(self) -> None:
        """Remove all notifications."""

        async with self._lock:
            self._notifications.clear()
