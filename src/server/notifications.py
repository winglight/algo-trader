"""Notification center primitives for the FastAPI backend."""

from __future__ import annotations

import asyncio
import json
from collections import deque
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Iterable, Mapping, Sequence, TYPE_CHECKING
from uuid import uuid4
from .notification_localization import infer_legacy_localized_content

from ati_shared_sdk.database import BaseRepository

from ati_shared_sdk.redis_client.manager import RedisClientManager

__all__ = [
    "Notification",
    "NotificationManager",
    "NotificationRepository",
    "NOTIFICATIONS_SCHEMA",
]


if TYPE_CHECKING:  # pragma: no cover - used for typing only
    from .notification_settings import NotificationDispatcher


logger = logging.getLogger(__name__)

_SYSTEM_NOTIFICATION_REDIS_KEY = "notifications:system"
_SYSTEM_NOTIFICATION_TTL_SECONDS = 24 * 60 * 60
_SYSTEM_NOTIFICATION_ID_PREFIX = "sys:"
_COPILOT_REPLY_ID_PREFIX = "copilot_reply:"

_PRIVATE_NOTIFICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS private_copilot_notifications (
    owner_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    notification_id VARCHAR(191) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    payload JSON NOT NULL,
    created_at DATETIME(6) NOT NULL,
    read_at DATETIME(6) NULL,
    PRIMARY KEY (owner_hash, notification_id),
    KEY idx_private_notifications_recent (owner_hash, created_at, notification_id)
)
"""


NOTIFICATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    message TEXT NOT NULL,
    level VARCHAR(32) NOT NULL DEFAULT 'info',
    category VARCHAR(64) NOT NULL DEFAULT 'general',
    title VARCHAR(191) NULL,
    metadata JSON NULL,
    is_read TINYINT(1) NOT NULL DEFAULT 0,
    read_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);
"""


@dataclass(slots=True)
class Notification:
    """Represents a notification item delivered to frontend clients."""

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
    id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the notification for API responses."""

        metadata = dict(self.metadata)
        localized_content = infer_legacy_localized_content(
            title=self.title, message=self.message, metadata=metadata
        )
        if localized_content is not None:
            metadata["localized_content"] = localized_content
        payload = {
            "id": str(self.id) if self.id is not None else None,
            "message": self.message,
            "level": self.level,
            "category": self.category,
            "title": self.title,
            "created_at": self.created_at.isoformat(),
            "read": self.read,
            "read_at": self.read_at.isoformat() if self.read_at else None,
            "metadata": metadata,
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
        return int(str(value))
    except (TypeError, ValueError):
        return None


class NotificationRepository(BaseRepository):
    """MariaDB-backed CRUD operations for notifications."""

    _DEFAULT_SORT = "ORDER BY created_at DESC, id DESC"

    async def ensure_private_notifications_schema(self) -> None:
        await self.execute(_PRIVATE_NOTIFICATION_SCHEMA, ())

    async def save_private_reply(self, owner: str, notification: Notification, keep: int) -> None:
        await self.execute(
            """INSERT INTO private_copilot_notifications (owner_hash, notification_id, payload, created_at)
               VALUES (?, ?, ?, ?) ON DUPLICATE KEY UPDATE notification_id=notification_id""",
            (owner, notification.id, json.dumps(notification.to_dict()),
             notification.created_at.astimezone(timezone.utc).replace(tzinfo=None)),
        )
        await self.execute(
            """DELETE FROM private_copilot_notifications WHERE owner_hash=? AND notification_id NOT IN (
               SELECT notification_id FROM (SELECT notification_id FROM private_copilot_notifications
               WHERE owner_hash=? ORDER BY created_at DESC, notification_id DESC LIMIT ?) AS recent)""",
            (owner, owner, keep),
        )

    async def private_replies(self, owner: str) -> list[tuple[Any, Any]]:
        rows = await self.fetch_all(
            """SELECT payload, read_at FROM private_copilot_notifications WHERE owner_hash=?
               ORDER BY created_at DESC, notification_id DESC""", (owner,),
        )
        return [(row["payload"], row["read_at"]) for row in rows]

    async def acknowledge_private_replies(self, owner: str, ids: set[str] | None) -> int:
        if ids is not None and not ids:
            return 0
        sql = """UPDATE private_copilot_notifications SET read_at=CURRENT_TIMESTAMP(6)
                 WHERE owner_hash=? AND read_at IS NULL"""
        params = [owner]
        if ids is not None:
            sql += " AND notification_id IN (" + ", ".join("?" for _ in ids) + ")"
            params.extend(sorted(ids))
        return (await self.execute(sql, params)).rowcount

    async def remove_private_reply(self, owner: str, identifier: str) -> bool:
        result = await self.execute(
            "DELETE FROM private_copilot_notifications WHERE owner_hash=? AND notification_id=?", (owner, identifier),
        )
        return result.rowcount > 0

    async def create(self, notification: Notification) -> Notification:
        created_at = notification.created_at
        created_str = _serialize_datetime(created_at)
        read_at_str = _serialize_datetime(notification.read_at)
        result = await self.execute(
            (
                "INSERT INTO notifications (message, level, category, title, metadata, "
                "is_read, read_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            [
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
        inserted_id = _coerce_optional_int(getattr(result, "lastrowid", None))
        if inserted_id is None:
            primary = getattr(result, "inserted_primary_key", None)
            if primary:
                inserted_id = _coerce_optional_int(primary[0])
        if inserted_id is not None:
            refreshed = await self.get(inserted_id)
            if refreshed is None:  # pragma: no cover - defensive
                raise RuntimeError("Notification was not persisted")
            return refreshed
        row = await self.fetch_one(
            (
                "SELECT * FROM notifications "
                "WHERE message = ? AND level = ? AND category = ? "
                "AND COALESCE(title, '') = COALESCE(?, '') "
                "AND metadata = ? AND created_at = ? "
                "ORDER BY id DESC LIMIT 1"
            ),
            [
                notification.message,
                notification.level,
                notification.category,
                notification.title,
                _serialize_metadata(notification.metadata),
                created_str,
            ],
        )
        if row is None:  # pragma: no cover - defensive fallback
            raise RuntimeError("Unable to determine notification identifier")
        return self._row_to_notification(row)

    async def get(self, notification_id: str | int) -> Notification | None:
        identifier = _coerce_optional_int(notification_id)
        if identifier is None:
            return None
        row = await self.fetch_one(
            "SELECT * FROM notifications WHERE id = ?",
            (identifier,),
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
        self, notification_id: str | int, *, read_at: datetime | None = None
    ) -> Notification | None:
        identifier = _coerce_optional_int(notification_id)
        if identifier is None:
            return None
        timestamp = _serialize_datetime(read_at or datetime.now(timezone.utc))
        result = await self.execute(
            (
                "UPDATE notifications SET is_read = 1, read_at = ?, updated_at = ? "
                "WHERE id = ?"
            ),
            (timestamp, timestamp, identifier),
        )
        if result.rowcount == 0:
            return None
        return await self.get(identifier)

    async def acknowledge_many(
        self, notification_ids: Sequence[str | int], *, read_at: datetime | None = None
    ) -> int:
        normalized = [
            _coerce_optional_int(identifier)
            for identifier in notification_ids
            if identifier not in (None, "", b"")
        ]
        normalized = [identifier for identifier in normalized if identifier is not None]
        if not normalized:
            return 0
        timestamp = _serialize_datetime(read_at or datetime.now(timezone.utc))
        placeholders = ", ".join(["?"] * len(normalized))
        result = await self.execute(
            (
                "UPDATE notifications SET is_read = 1, read_at = ?, updated_at = ? "
                "WHERE id IN (" + placeholders + ") AND is_read = 0"
            ),
            [timestamp, timestamp, *normalized],
        )
        return result.rowcount

    async def acknowledge_all(self, *, read_at: datetime | None = None) -> int:
        timestamp = _serialize_datetime(read_at or datetime.now(timezone.utc))
        result = await self.execute(
            "UPDATE notifications SET is_read = 1, read_at = ?, updated_at = ? WHERE is_read = 0",
            (timestamp, timestamp),
        )
        return result.rowcount

    async def remove(self, notification_id: str | int) -> bool:
        identifier = _coerce_optional_int(notification_id)
        if identifier is None:
            return False
        result = await self.execute(
            "DELETE FROM notifications WHERE id = ?",
            (identifier,),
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
            message=str(data.get("message", "")),
            level=str(data.get("level", "info")),
            category=str(data.get("category", "general")),
            title=data.get("title"),
            created_at=created_at,
            read=bool(data.get("is_read", 0)),
            read_at=read_at,
            metadata=_deserialize_metadata(data.get("metadata")),
            id=str(data.get("id")) if data.get("id") is not None else None,
        )


class NotificationManager:
    """Store and manage notification items for the application."""

    def __init__(
        self,
        *,
        max_size: int = 200,
        repository: NotificationRepository | None = None,
        dispatcher: "NotificationDispatcher | None" = None,
        redis_manager: RedisClientManager | None = None,
        system_redis_key: str = _SYSTEM_NOTIFICATION_REDIS_KEY,
        system_ttl_seconds: int = _SYSTEM_NOTIFICATION_TTL_SECONDS,
    ) -> None:
        self._max_size = max(1, max_size)
        self._notifications: deque[Notification] = deque()
        self._private_replies: dict[str, dict[str, Notification]] = {}
        self._lock = asyncio.Lock()
        self._repository = repository
        self._loaded = repository is None
        self._dispatcher = dispatcher
        self._redis_manager = redis_manager
        self._system_redis_key = (system_redis_key or _SYSTEM_NOTIFICATION_REDIS_KEY).strip()
        self._system_ttl_seconds = max(60, int(system_ttl_seconds))

    async def push_private_reply(self, username: str, payload: Mapping[str, Any]) -> Notification:
        owner = sha256(username.encode()).hexdigest()
        notification = self._notification_from_payload(payload)
        if not notification.id or not notification.id.startswith(_COPILOT_REPLY_ID_PREFIX):
            raise ValueError("Invalid Copilot reply notification identifier")
        if self._repository is not None:
            await self._repository.save_private_reply(owner, notification, self._max_size)
            items = await self._list_private_replies(username)
            return next((item for item in items if item.id == notification.id), notification)
        async with self._lock:
            items = self._private_replies.setdefault(owner, {})
            notification = items.setdefault(notification.id, notification)
            while len(items) > self._max_size:
                items.pop(next(iter(items)))
            return notification

    async def _list_private_replies(self, username: str | None) -> list[Notification]:
        if not username:
            return []
        owner = sha256(username.encode()).hexdigest()
        if self._repository is None:
            async with self._lock:
                return list(self._private_replies.get(owner, {}).values())
        items = []
        for raw, read_at in await self._repository.private_replies(owner):
            payload = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if isinstance(payload, dict):
                notification = self._notification_from_payload(payload)
                notification.read_at = _deserialize_datetime(read_at)
                notification.read = notification.read_at is not None
                items.append(notification)
        return items

    async def _acknowledge_private(self, username: str | None, ids: set[str] | None = None) -> int:
        if not username:
            return 0
        owner = sha256(username.encode()).hexdigest()
        if self._repository is not None:
            return await self._repository.acknowledge_private_replies(owner, ids)
        async with self._lock:
            items = self._private_replies.get(owner, {})
            now = datetime.now(timezone.utc)
            pending = [item for identifier, item in items.items() if not item.read and (ids is None or identifier in ids)]
            for item in pending:
                item.read, item.read_at = True, now
            return len(pending)

    async def push(
        self,
        message: str,
        *,
        level: str = "info",
        category: str = "general",
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> Notification:
        """Create a new notification and return it."""

        await self._ensure_loaded()
        notification = Notification(
            message=message,
            level=level,
            category=category,
            title=title,
            metadata=dict(metadata or {}),
            created_at=created_at or datetime.now(timezone.utc),
        )
        if self._use_redis_system_storage(notification.category):
            notification.id = f"{_SYSTEM_NOTIFICATION_ID_PREFIX}{uuid4().hex}"
            async with self._lock:
                await self._append_system_notification_locked(notification)
            if self._dispatcher is not None:
                try:
                    await self._dispatcher.dispatch(notification)
                except Exception as exc:  # pragma: no cover - downstream integrations optional
                    logger.warning("Notification dispatch error: %s", exc)
            return notification
        if self._repository is not None:
            notification = await self._repository.create(notification)
        else:
            notification.id = uuid4().hex
        if notification.id is None:  # pragma: no cover - defensive
            raise RuntimeError("Notification identifier missing after creation")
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

    async def forward_persisted_system_notification(self, payload: Mapping[str, Any]) -> bool:
        """Reuse a producer's persisted event; never persist its broadcast again.

        Identity is the producer ID plus occurrence timestamp, not text/rounded
        time. Recovery alerts intentionally reuse IDs after their cooldown.
        """
        if not self._use_redis_system_storage(str(payload.get("category") or "")):
            return False
        identifier = payload.get("id")
        if not isinstance(identifier, str) or not self._is_system_notification_id(identifier):
            return False
        created_at = _deserialize_datetime(payload.get("created_at"))
        if created_at is None:
            return False
        # Do not use the display loader, which catches read failures: a failed
        # identity lookup must not fall back to inserting a second event.
        client = await self._redis_manager.get_client()
        raw_items = await client.lrange(self._system_redis_key, 0, -1)
        existing = None
        for raw in raw_items:
            try:
                item = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if (isinstance(item, dict) and item.get("id") == identifier
                    and _deserialize_datetime(item.get("created_at")) == created_at):
                existing = self._notification_from_payload(item)
                break
        if existing is None:
            return False
        if self._dispatcher is not None:
            from .forwarded_notifications import enqueue, deliver
            occurrence = await enqueue(client, existing, self._system_ttl_seconds)
            if occurrence is not None:
                await deliver(client, self._dispatcher, existing, occurrence, self._system_ttl_seconds)
        return True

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
            if self._use_redis_system_storage():
                items.extend(await self._load_system_notifications_locked())
        if items:
            items.sort(key=lambda item: item.created_at, reverse=True)
            unique: dict[str, Notification] = {}
            deduped: list[Notification] = []
            for item in items:
                identifier = item.id or ""
                if identifier and identifier in unique:
                    continue
                if identifier:
                    unique[identifier] = item
                deduped.append(item)
            items = deduped
        if unread_only:
            items = [item for item in items if not item.read]
        if limit is not None and limit >= 0:
            items = items[: limit or 0] if limit == 0 else items[:limit]
        return items

    async def list_with_stats(
        self,
        *,
        limit: int | None = None,
        unread_only: bool = False,
        username: str | None = None,
    ) -> tuple[list[Notification], int, int]:
        """Return a notification page and counts from a single snapshot."""

        await self._ensure_loaded()
        async with self._lock:
            items = list(self._notifications)
            if self._use_redis_system_storage():
                items.extend(await self._load_system_notifications_locked())
        items.extend(await self._list_private_replies(username))
        if items:
            items.sort(key=lambda item: item.created_at, reverse=True)
            unique: dict[str, Notification] = {}
            deduped: list[Notification] = []
            for item in items:
                identifier = item.id or ""
                if identifier and identifier in unique:
                    continue
                if identifier:
                    unique[identifier] = item
                deduped.append(item)
            items = deduped
        total = len(items)
        unread = sum(1 for item in items if not item.read)
        if unread_only:
            items = [item for item in items if not item.read]
        if limit is not None and limit >= 0:
            items = items[: limit or 0] if limit == 0 else items[:limit]
        return items, total, unread

    async def stats(self) -> tuple[int, int]:
        """Return the total and unread notification counts."""

        await self._ensure_loaded()
        async with self._lock:
            items = list(self._notifications)
            if self._use_redis_system_storage():
                items.extend(await self._load_system_notifications_locked())
            if items:
                items.sort(key=lambda item: item.created_at, reverse=True)
                dedup: dict[str, Notification] = {}
                for item in items:
                    key = item.id or f"{item.created_at.isoformat()}:{item.message}:{item.level}"
                    dedup.setdefault(key, item)
                items = list(dedup.values())
            total = len(items)
            unread = sum(1 for item in items if not item.read)
        return total, unread

    async def acknowledge(self, notification_id: str, *, username: str | None = None) -> Notification | None:
        """Mark a notification as read."""

        if notification_id.startswith(_COPILOT_REPLY_ID_PREFIX):
            await self._acknowledge_private(username, {notification_id})
            return next((item for item in await self._list_private_replies(username) if item.id == notification_id), None)
        now = datetime.now(timezone.utc)
        await self._ensure_loaded()
        if self._is_system_notification_id(notification_id):
            async with self._lock:
                system_items = await self._load_system_notifications_locked()
                updated: Notification | None = None
                for item in system_items:
                    if item.id != notification_id:
                        continue
                    if not item.read:
                        item.read = True
                        item.read_at = now
                    updated = item
                    break
                if updated is None:
                    return None
                await self._replace_system_notifications_locked(system_items)
                return updated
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

    async def acknowledge_many(self, notification_ids: Iterable[str], *, username: str | None = None) -> int:
        """Mark multiple notifications as read."""

        ids = {
            str(notification_id).strip()
            for notification_id in notification_ids
            if str(notification_id).strip()
        }
        if not ids:
            return 0
        private = {item for item in ids if item.startswith(_COPILOT_REPLY_ID_PREFIX)}
        count = await self._acknowledge_private(username, private) if private else 0
        ids.difference_update(private)
        if not ids:
            return count
        now = datetime.now(timezone.utc)
        await self._ensure_loaded()
        system_ids = {item for item in ids if self._is_system_notification_id(item)}
        if system_ids:
            async with self._lock:
                system_items = await self._load_system_notifications_locked()
                changed = False
                for item in system_items:
                    if item.id not in system_ids or item.read:
                        continue
                    item.read = True
                    item.read_at = now
                    count += 1
                    changed = True
                if changed:
                    await self._replace_system_notifications_locked(system_items)
            ids = ids.difference(system_ids)
            if not ids:
                return count
        if self._repository is not None:
            count += await self._repository.acknowledge_many(sorted(ids), read_at=now)
        async with self._lock:
            for item in self._notifications:
                if item.id in ids and not item.read:
                    item.read = True
                    item.read_at = now
                    if self._repository is None:
                        count += 1
        return count

    async def acknowledge_all(self, *, username: str | None = None) -> int:
        """Mark all notifications as read."""

        now = datetime.now(timezone.utc)
        count = await self._acknowledge_private(username)
        await self._ensure_loaded()
        if self._use_redis_system_storage():
            async with self._lock:
                system_items = await self._load_system_notifications_locked()
                changed = False
                for item in system_items:
                    if item.read:
                        continue
                    item.read = True
                    item.read_at = now
                    count += 1
                    changed = True
                if changed:
                    await self._replace_system_notifications_locked(system_items)
        if self._repository is not None:
            count += await self._repository.acknowledge_all(read_at=now)
        async with self._lock:
            for item in self._notifications:
                if not item.read:
                    item.read = True
                    item.read_at = now
                    if self._repository is None:
                        count += 1
        return count

    async def remove(self, notification_id: str, *, username: str | None = None) -> bool:
        """Remove a notification if it exists."""

        if notification_id.startswith(_COPILOT_REPLY_ID_PREFIX):
            if not username:
                return False
            owner = sha256(username.encode()).hexdigest()
            if self._repository is not None:
                return await self._repository.remove_private_reply(owner, notification_id)
            async with self._lock:
                return self._private_replies.get(owner, {}).pop(notification_id, None) is not None
        await self._ensure_loaded()
        if self._is_system_notification_id(notification_id):
            async with self._lock:
                system_items = await self._load_system_notifications_locked()
                original_len = len(system_items)
                system_items = [item for item in system_items if item.id != notification_id]
                if len(system_items) == original_len:
                    return False
                await self._replace_system_notifications_locked(system_items)
                return True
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
            if self._use_redis_system_storage():
                await self._clear_system_notifications_locked()

    async def _ensure_loaded(self) -> None:
        if self._repository is None or self._loaded:
            return
        records = await self._repository.list(limit=self._max_size)
        async with self._lock:
            if self._loaded:
                return
            self._notifications = deque(records)
            self._loaded = True

    def _use_redis_system_storage(self, category: str | None = None) -> bool:
        if self._redis_manager is None:
            return False
        if category is None:
            return True
        return str(category).strip().lower() == "system"

    @staticmethod
    def _is_system_notification_id(notification_id: str | None) -> bool:
        if not notification_id:
            return False
        return str(notification_id).startswith(_SYSTEM_NOTIFICATION_ID_PREFIX)

    @staticmethod
    def _notification_from_payload(payload: Mapping[str, Any]) -> Notification:
        created_at = _deserialize_datetime(payload.get("created_at")) or datetime.now(timezone.utc)
        read_at = _deserialize_datetime(payload.get("read_at"))
        metadata = payload.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        return Notification(
            message=str(payload.get("message", "")),
            level=str(payload.get("level", "info")),
            category=str(payload.get("category", "general")),
            title=payload.get("title"),
            created_at=created_at,
            read=bool(payload.get("read", False)),
            read_at=read_at,
            metadata=dict(metadata),
            id=str(payload.get("id")) if payload.get("id") is not None else None,
        )

    async def _append_system_notification_locked(self, notification: Notification) -> None:
        if self._redis_manager is None:
            return
        try:
            client = await self._redis_manager.get_client()
            payload = json.dumps(notification.to_dict(), ensure_ascii=False)
            key = self._system_redis_key
            pipe = client.pipeline()
            pipe.lpush(key, payload)
            pipe.ltrim(key, 0, self._max_size - 1)
            pipe.expire(key, self._system_ttl_seconds)
            await pipe.execute()
        except Exception:
            logger.warning("Failed to persist system notification to Redis", exc_info=True)

    async def _load_system_notifications_locked(self) -> list[Notification]:
        if self._redis_manager is None:
            return []
        try:
            client = await self._redis_manager.get_client()
            raw_items = await client.lrange(self._system_redis_key, 0, self._max_size - 1)
        except Exception:
            logger.warning("Failed to load system notifications from Redis", exc_info=True)
            return []
        items: list[Notification] = []
        for raw in raw_items:
            if isinstance(raw, bytes):
                text = raw.decode("utf-8", errors="replace")
            else:
                text = str(raw)
            try:
                payload = json.loads(text)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            notification = self._notification_from_payload(payload)
            if not notification.id:
                continue
            items.append(notification)
        return items

    async def _replace_system_notifications_locked(
        self, notifications: Sequence[Notification]
    ) -> None:
        if self._redis_manager is None:
            return
        try:
            client = await self._redis_manager.get_client()
            key = self._system_redis_key
            pipe = client.pipeline()
            pipe.delete(key)
            if notifications:
                for notification in reversed(list(notifications)):
                    payload = json.dumps(notification.to_dict(), ensure_ascii=False)
                    pipe.lpush(key, payload)
                pipe.ltrim(key, 0, self._max_size - 1)
                pipe.expire(key, self._system_ttl_seconds)
            await pipe.execute()
        except Exception:
            logger.warning("Failed to replace system notifications in Redis", exc_info=True)

    async def _clear_system_notifications_locked(self) -> None:
        if self._redis_manager is None:
            return
        try:
            client = await self._redis_manager.get_client()
            await client.delete(self._system_redis_key)
        except Exception:
            logger.warning("Failed to clear system notifications from Redis", exc_info=True)

