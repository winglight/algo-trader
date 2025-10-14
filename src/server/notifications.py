"""Notification center primitives for the FastAPI backend."""

from __future__ import annotations

import asyncio
import json
from collections import deque
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import Any, Iterable, Sequence, TYPE_CHECKING
from uuid import uuid4

if find_spec("database") is not None:  # pragma: no cover - optional package layout
    from database import BaseRepository
else:  # pragma: no cover - fallback when executed as part of the src package
    from src.database import BaseRepository

__all__ = [
    "Notification",
    "NotificationManager",
    "NotificationRepository",
    "NOTIFICATIONS_SCHEMA",
]


if TYPE_CHECKING:  # pragma: no cover - used for typing only
    from .notification_settings import NotificationDispatcher


logger = logging.getLogger(__name__)


NOTIFICATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id VARCHAR(64) NOT NULL UNIQUE,
    message TEXT NOT NULL,
    level VARCHAR(32) NOT NULL DEFAULT 'info',
    category VARCHAR(64) NOT NULL DEFAULT 'general',
    title VARCHAR(191) NULL,
    metadata JSON NULL,
    is_read TINYINT(1) NOT NULL DEFAULT 0,
    read_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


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
    db_id: int | None = None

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
            "db_id": self.db_id,
        }
        return payload


def _serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        dt = value.replace(tzinfo=timezone.utc)
    else:
        dt = value.astimezone(timezone.utc)
    return dt.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _deserialize_datetime(value: Any) -> datetime | None:
    if value in (None, "", b""):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _serialize_metadata(metadata: dict[str, Any]) -> str:
    return json.dumps(dict(metadata or {}))


def _deserialize_metadata(raw: Any) -> dict[str, Any]:
    if raw in (None, "", b""):
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    if isinstance(data, dict):
        return dict(data)
    return {}


def _coerce_optional_int(value: Any) -> int | None:
    if value in (None, "", b""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class NotificationRepository(BaseRepository):
    """MariaDB-backed CRUD operations for notifications."""

    _DEFAULT_SORT = "ORDER BY created_at DESC, id DESC"

    async def create(self, notification: Notification) -> Notification:
        created_at = notification.created_at
        created_str = _serialize_datetime(created_at)
        read_at_str = _serialize_datetime(notification.read_at)
        await self.execute(
            (
                "INSERT INTO notifications (notification_id, message, level, category, title, metadata, "
                "is_read, read_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            [
                notification.id,
                notification.message,
                notification.level,
                notification.category,
                notification.title,
                _serialize_metadata(notification.metadata),
                int(notification.read),
                read_at_str,
                created_str,
                created_str,
            ],
        )
        refreshed = await self.get(notification.id)
        if refreshed is None:  # pragma: no cover - defensive
            raise RuntimeError(f"Notification {notification.id} was not persisted")
        return refreshed

    async def get(self, notification_id: str) -> Notification | None:
        row = await self.fetch_one(
            "SELECT * FROM notifications WHERE notification_id = ?",
            (notification_id,),
        )
        if row is None:
            return None
        return self._row_to_notification(row)

    async def list(
        self,
        *,
        limit: int | None = None,
        unread_only: bool = False,
    ) -> list[Notification]:
        sql = "SELECT * FROM notifications"
        params: list[Any] = []
        if unread_only:
            sql += " WHERE is_read = 0"
        sql += f" {self._DEFAULT_SORT}"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(limit, 0))
        rows = await self.fetch_all(sql, params)
        return [self._row_to_notification(row) for row in rows]

    async def stats(self) -> tuple[int, int]:
        row = await self.fetch_one(
            (
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN is_read = 0 THEN 1 ELSE 0 END) AS unread "
                "FROM notifications"
            )
        )
        if row is None:
            return 0, 0
        total = row["total"] if isinstance(row, dict) else row[0]
        unread = row["unread"] if isinstance(row, dict) else row[1]
        return int(total or 0), int(unread or 0)

    async def acknowledge(
        self, notification_id: str, *, read_at: datetime | None = None
    ) -> Notification | None:
        timestamp = _serialize_datetime(read_at or datetime.now(timezone.utc))
        result = await self.execute(
            (
                "UPDATE notifications SET is_read = 1, read_at = ?, updated_at = ? "
                "WHERE notification_id = ?"
            ),
            (timestamp, timestamp, notification_id),
        )
        if result.rowcount == 0:
            return None
        return await self.get(notification_id)

    async def acknowledge_many(
        self, notification_ids: Sequence[str], *, read_at: datetime | None = None
    ) -> int:
        ids = [identifier for identifier in notification_ids if identifier]
        if not ids:
            return 0
        timestamp = _serialize_datetime(read_at or datetime.now(timezone.utc))
        placeholders = ", ".join(["?"] * len(ids))
        result = await self.execute(
            (
                "UPDATE notifications SET is_read = 1, read_at = ?, updated_at = ? "
                "WHERE notification_id IN (" + placeholders + ") AND is_read = 0"
            ),
            [timestamp, timestamp, *ids],
        )
        return result.rowcount

    async def acknowledge_all(self, *, read_at: datetime | None = None) -> int:
        timestamp = _serialize_datetime(read_at or datetime.now(timezone.utc))
        result = await self.execute(
            "UPDATE notifications SET is_read = 1, read_at = ?, updated_at = ? WHERE is_read = 0",
            (timestamp, timestamp),
        )
        return result.rowcount

    async def remove(self, notification_id: str) -> bool:
        result = await self.execute(
            "DELETE FROM notifications WHERE notification_id = ?",
            (notification_id,),
        )
        return result.rowcount > 0

    async def clear(self) -> None:
        await self.execute("DELETE FROM notifications", ())

    async def prune(self, keep: int) -> None:
        if keep <= 0:
            await self.clear()
            return
        await self.execute(
            (
                "DELETE FROM notifications WHERE id NOT IN ("
                "SELECT id FROM (SELECT id FROM notifications "
                f"{self._DEFAULT_SORT} LIMIT ?) AS recent"
                ")"
            ),
            (keep,),
        )

    @staticmethod
    def _row_to_notification(row: Any) -> Notification:
        if isinstance(row, dict):
            data = row
        else:
            data = dict(row)
        created_at = _deserialize_datetime(data.get("created_at")) or datetime.now(timezone.utc)
        read_at = _deserialize_datetime(data.get("read_at"))
        return Notification(
            id=str(data.get("notification_id")),
            message=str(data.get("message", "")),
            level=str(data.get("level", "info")),
            category=str(data.get("category", "general")),
            title=data.get("title"),
            created_at=created_at,
            read=bool(data.get("is_read", 0)),
            read_at=read_at,
            metadata=_deserialize_metadata(data.get("metadata")),
            db_id=_coerce_optional_int(data.get("id")),
        )


class NotificationManager:
    """Store and manage notification items for the application."""

    def __init__(
        self,
        *,
        max_size: int = 200,
        repository: NotificationRepository | None = None,
        dispatcher: "NotificationDispatcher | None" = None,
    ) -> None:
        self._max_size = max(1, max_size)
        self._notifications: deque[Notification] = deque()
        self._lock = asyncio.Lock()
        self._repository = repository
        self._loaded = repository is None
        self._dispatcher = dispatcher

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

        await self._ensure_loaded()
        notification = Notification(
            id=uuid4().hex,
            message=message,
            level=level,
            category=category,
            title=title,
            metadata=dict(metadata or {}),
        )
        if self._repository is not None:
            notification = await self._repository.create(notification)
        async with self._lock:
            self._notifications.appendleft(notification)
            while len(self._notifications) > self._max_size:
                self._notifications.pop()
        if self._repository is not None:
            await self._repository.prune(self._max_size)
        if self._dispatcher is not None:
            try:
                await self._dispatcher.dispatch(notification)
            except Exception as exc:  # pragma: no cover - downstream integrations optional
                logger.warning("Notification dispatch error: %s", exc)
        return notification

    async def list(
        self,
        *,
        limit: int | None = None,
        unread_only: bool = False,
    ) -> list[Notification]:
        """Return notifications sorted from newest to oldest."""

        await self._ensure_loaded()
        async with self._lock:
            items = list(self._notifications)
        if unread_only:
            items = [item for item in items if not item.read]
        if limit is not None and limit >= 0:
            items = items[: limit or 0] if limit == 0 else items[:limit]
        return items

    async def stats(self) -> tuple[int, int]:
        """Return the total and unread notification counts."""

        await self._ensure_loaded()
        async with self._lock:
            total = len(self._notifications)
            unread = sum(1 for item in self._notifications if not item.read)
        return total, unread

    async def acknowledge(self, notification_id: str) -> Notification | None:
        """Mark a notification as read."""

        now = datetime.now(timezone.utc)
        await self._ensure_loaded()
        if self._repository is not None:
            await self._repository.acknowledge(notification_id, read_at=now)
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
        await self._ensure_loaded()
        if self._repository is not None:
            count = await self._repository.acknowledge_many(sorted(ids), read_at=now)
        async with self._lock:
            for item in self._notifications:
                if item.id in ids and not item.read:
                    item.read = True
                    item.read_at = now
                    if self._repository is None:
                        count += 1
        return count

    async def acknowledge_all(self) -> int:
        """Mark all notifications as read."""

        now = datetime.now(timezone.utc)
        count = 0
        await self._ensure_loaded()
        if self._repository is not None:
            count = await self._repository.acknowledge_all(read_at=now)
        async with self._lock:
            for item in self._notifications:
                if not item.read:
                    item.read = True
                    item.read_at = now
                    if self._repository is None:
                        count += 1
        return count

    async def remove(self, notification_id: str) -> bool:
        """Remove a notification if it exists."""

        await self._ensure_loaded()
        removed = False
        if self._repository is not None:
            removed = await self._repository.remove(notification_id)
        async with self._lock:
            for index, item in enumerate(self._notifications):
                if item.id == notification_id:
                    del self._notifications[index]
                    if self._repository is None:
                        removed = True
                    break
        return removed

    async def clear(self) -> None:
        """Remove all notifications."""

        await self._ensure_loaded()
        if self._repository is not None:
            await self._repository.clear()
        async with self._lock:
            self._notifications.clear()

    async def _ensure_loaded(self) -> None:
        if self._repository is None or self._loaded:
            return
        records = await self._repository.list(limit=self._max_size)
        async with self._lock:
            if self._loaded:
                return
            self._notifications = deque(records)
            self._loaded = True
