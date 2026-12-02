"""Persistence helpers for dashboard watch list groups and symbols."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError

from ati_shared_sdk.database import BaseRepository

__all__ = [
    "WatchlistRepository",
    "WatchlistGroupRecord",
    "WatchlistItemRecord",
]


def _serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _deserialize_datetime(raw: Any) -> datetime | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalise_group_name(name: str) -> str:
    cleaned = (name or "").strip()
    return cleaned[:191] if cleaned else ""


def _normalise_symbol(symbol: str) -> str:
    cleaned = (symbol or "").strip().upper()
    return cleaned[:64] if cleaned else ""


@dataclass(slots=True)
class WatchlistItemRecord:
    id: int
    group_ref_id: int
    symbol: str
    sort_order: int
    created_at: datetime | None
    updated_at: datetime | None


@dataclass(slots=True)
class WatchlistGroupRecord:
    id: int
    name: str
    group_type: str
    strategy_ref_id: int | None
    sort_order: int
    created_at: datetime | None
    updated_at: datetime | None
    items: list[WatchlistItemRecord] = field(default_factory=list)


class WatchlistRepository(BaseRepository):
    """CRUD operations for watch list groups and symbols."""

    async def list_groups(self) -> list[WatchlistGroupRecord]:
        group_rows = await self.fetch_all(
            "SELECT * FROM watchlist_groups ORDER BY sort_order ASC, id ASC"
        )
        if not group_rows:
            return []

        groups: list[WatchlistGroupRecord] = [
            self._row_to_group(row) for row in group_rows
        ]
        groups_by_id = {group.id: group for group in groups}

        item_rows = await self.fetch_all(
            "SELECT * FROM watchlist_items ORDER BY group_ref_id ASC, sort_order ASC, id ASC"
        )
        for row in item_rows:
            item = self._row_to_item(row)
            parent = groups_by_id.get(item.group_ref_id)
            if parent is not None:
                parent.items.append(item)

        return groups

    async def create_group(
        self,
        *,
        name: str,
        group_type: str = "manual",
        strategy_ref_id: int | None = None,
    ) -> WatchlistGroupRecord:
        normalized_name = _normalise_group_name(name)
        if not normalized_name:
            raise ValueError("Group name is required")
        normalized_type = (group_type or "manual").strip().lower() or "manual"
        if normalized_type != "manual":
            raise ValueError("Unsupported group type")

        order_row = await self.fetch_one(
            "SELECT COALESCE(MAX(sort_order), -1) AS max_order FROM watchlist_groups"
        )
        next_order = _to_int(order_row.get("max_order") if order_row else -1, default=-1) + 1
        now = _serialize_datetime(datetime.now(timezone.utc))
        result = await self.execute(
            (
                "INSERT INTO watchlist_groups "
                "(name, group_type, strategy_ref_id, sort_order, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)"
            ),
            [
                normalized_name,
                normalized_type,
                int(strategy_ref_id) if strategy_ref_id is not None else None,
                next_order,
                now,
                now,
            ],
        )
        group_id = _to_int(getattr(result, "lastrowid", None), default=0)
        if group_id <= 0:
            raise RuntimeError("Failed to create watchlist group")
        group = await self.get_group(group_id)
        if group is None:
            raise RuntimeError("Failed to load created watchlist group")
        return group

    async def get_group(self, group_id: int) -> WatchlistGroupRecord | None:
        row = await self.fetch_one(
            "SELECT * FROM watchlist_groups WHERE id = ?",
            [int(group_id)],
        )
        if row is None:
            return None
        group = self._row_to_group(row)
        item_rows = await self.fetch_all(
            "SELECT * FROM watchlist_items WHERE group_ref_id = ? ORDER BY sort_order ASC, id ASC",
            [group.id],
        )
        group.items = [self._row_to_item(item) for item in item_rows]
        return group

    async def update_group_name(self, group_id: int, *, name: str) -> WatchlistGroupRecord | None:
        group = await self._require_group(group_id)
        if group is None:
            return None
        if group.group_type != "manual":
            raise ValueError("Managed watchlist groups are read-only")
        normalized_name = _normalise_group_name(name)
        if not normalized_name:
            raise ValueError("Group name is required")
        now = _serialize_datetime(datetime.now(timezone.utc))
        await self.execute(
            "UPDATE watchlist_groups SET name = ?, updated_at = ? WHERE id = ?",
            [normalized_name, now, group.id],
        )
        return await self.get_group(group.id)

    async def delete_group(self, group_id: int) -> bool:
        group = await self._require_group(group_id)
        if group is None:
            return False
        if group.group_type != "manual":
            raise ValueError("Managed watchlist groups are read-only")
        result = await self.execute(
            "DELETE FROM watchlist_groups WHERE id = ?",
            [group.id],
        )
        if result.rowcount:
            await self._reindex_groups()
            return True
        return False

    async def reorder_groups(self, group_ids: list[int]) -> list[WatchlistGroupRecord]:
        current_rows = await self.fetch_all(
            "SELECT id FROM watchlist_groups ORDER BY sort_order ASC, id ASC"
        )
        if not current_rows:
            return []
        current_ids = [
            _to_int(row.get("id"), default=0)
            for row in current_rows
            if _to_int(row.get("id"), default=0) > 0
        ]
        requested = []
        seen: set[int] = set()
        for identifier in group_ids:
            gid = _to_int(identifier, default=0)
            if gid <= 0 or gid in seen or gid not in current_ids:
                continue
            requested.append(gid)
            seen.add(gid)
        for gid in current_ids:
            if gid not in seen:
                requested.append(gid)
        now = _serialize_datetime(datetime.now(timezone.utc))
        for index, gid in enumerate(requested):
            await self.execute(
                "UPDATE watchlist_groups SET sort_order = ?, updated_at = ? WHERE id = ?",
                [index, now, gid],
            )
        return await self.list_groups()

    async def create_item(self, group_id: int, *, symbol: str) -> WatchlistItemRecord:
        group = await self._require_group(group_id)
        if group is None:
            raise ValueError("Watchlist group not found")
        if group.group_type != "manual":
            raise ValueError("Managed watchlist groups are read-only")

        normalized_symbol = _normalise_symbol(symbol)
        if not normalized_symbol:
            raise ValueError("Symbol is required")

        existing = await self.fetch_one(
            "SELECT * FROM watchlist_items WHERE group_ref_id = ? AND symbol = ?",
            [group.id, normalized_symbol],
        )
        if existing is not None:
            return self._row_to_item(existing)

        order_row = await self.fetch_one(
            "SELECT COALESCE(MAX(sort_order), -1) AS max_order FROM watchlist_items WHERE group_ref_id = ?",
            [group.id],
        )
        next_order = _to_int(order_row.get("max_order") if order_row else -1, default=-1) + 1
        now = _serialize_datetime(datetime.now(timezone.utc))
        result = await self.execute(
            (
                "INSERT INTO watchlist_items "
                "(group_ref_id, symbol, sort_order, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)"
            ),
            [group.id, normalized_symbol, next_order, now, now],
        )
        item_id = _to_int(getattr(result, "lastrowid", None), default=0)
        if item_id <= 0:
            raise RuntimeError("Failed to create watchlist item")
        row = await self.fetch_one(
            "SELECT * FROM watchlist_items WHERE id = ?",
            [item_id],
        )
        if row is None:
            raise RuntimeError("Failed to load created watchlist item")
        return self._row_to_item(row)

    async def update_item_symbol(self, item_id: int, *, symbol: str) -> WatchlistItemRecord | None:
        row = await self.fetch_one(
            (
                "SELECT i.*, g.group_type AS parent_group_type "
                "FROM watchlist_items i "
                "JOIN watchlist_groups g ON g.id = i.group_ref_id "
                "WHERE i.id = ?"
            ),
            [int(item_id)],
        )
        if row is None:
            return None
        group_type = str(row.get("parent_group_type") or "manual").lower()
        if group_type != "manual":
            raise ValueError("Managed watchlist groups are read-only")
        normalized_symbol = _normalise_symbol(symbol)
        if not normalized_symbol:
            raise ValueError("Symbol is required")

        group_ref_id = _to_int(row.get("group_ref_id"), default=0)
        if group_ref_id <= 0:
            raise ValueError("Watchlist group not found")

        duplicate = await self.fetch_one(
            "SELECT id FROM watchlist_items WHERE group_ref_id = ? AND symbol = ? AND id <> ?",
            [group_ref_id, normalized_symbol, int(item_id)],
        )
        if duplicate is not None:
            raise ValueError("Symbol already exists in group")

        now = _serialize_datetime(datetime.now(timezone.utc))
        await self.execute(
            "UPDATE watchlist_items SET symbol = ?, updated_at = ? WHERE id = ?",
            [normalized_symbol, now, int(item_id)],
        )
        refreshed = await self.fetch_one(
            "SELECT * FROM watchlist_items WHERE id = ?",
            [int(item_id)],
        )
        if refreshed is None:
            return None
        return self._row_to_item(refreshed)

    async def delete_item(self, item_id: int) -> bool:
        row = await self.fetch_one(
            (
                "SELECT i.id, i.group_ref_id, g.group_type AS parent_group_type "
                "FROM watchlist_items i "
                "JOIN watchlist_groups g ON g.id = i.group_ref_id "
                "WHERE i.id = ?"
            ),
            [int(item_id)],
        )
        if row is None:
            return False
        group_type = str(row.get("parent_group_type") or "manual").lower()
        if group_type != "manual":
            raise ValueError("Managed watchlist groups are read-only")

        group_id = _to_int(row.get("group_ref_id"), default=0)
        result = await self.execute(
            "DELETE FROM watchlist_items WHERE id = ?",
            [int(item_id)],
        )
        if result.rowcount and group_id > 0:
            await self._reindex_group_items(group_id)
            return True
        return False

    async def move_item(
        self,
        *,
        item_id: int,
        target_group_id: int,
        target_index: int,
    ) -> None:
        try:
            async with self.session_factory() as session:
                source = (await session.execute(
                    "SELECT group_ref_id FROM watchlist_items WHERE id = ?", (item_id,)
                )).mappings().first()
                if source is None:
                    raise ValueError("Watchlist item not found")

                # Lock the affected groups in a consistent order, then read the
                # latest item ordering while holding those locks until commit.
                group_ids = tuple(sorted((source["group_ref_id"], target_group_id)))
                groups = (await session.execute(
                    "SELECT id, group_type FROM watchlist_groups WHERE id IN (?, ?) ORDER BY id FOR UPDATE",
                    group_ids,
                )).mappings().all()
                group_types = {row["id"]: row["group_type"].lower() for row in groups}
                if target_group_id not in group_types:
                    raise ValueError("Target watchlist group not found")
                if any(group_type != "manual" for group_type in group_types.values()):
                    raise ValueError("Managed watchlist groups are read-only")

                rows = (await session.execute(
                    "SELECT id, group_ref_id, sort_order FROM watchlist_items WHERE group_ref_id IN (?, ?) "
                    "ORDER BY group_ref_id, sort_order, id FOR UPDATE",
                    group_ids,
                )).mappings().all()
                current = {row["id"]: row for row in rows}
                moved = current.get(item_id)
                if moved is None:
                    raise ValueError("Watchlist item changed; refresh and retry")

                source_group_id = moved["group_ref_id"]
                target_ids = [row["id"] for row in rows if row["group_ref_id"] == target_group_id and row["id"] != item_id]
                target_ids.insert(max(0, min(target_index, len(target_ids))), item_id)
                new_orders = {current_id: order for order, current_id in enumerate(target_ids)}
                if source_group_id != target_group_id:
                    source_ids = (row["id"] for row in rows if row["group_ref_id"] == source_group_id and row["id"] != item_id)
                    new_orders.update({current_id: order for order, current_id in enumerate(source_ids)})

                changed = {
                    current_id: order for current_id, order in new_orders.items()
                    if order != current[current_id]["sort_order"]
                    or (current_id == item_id and source_group_id != target_group_id)
                }
                if changed:
                    cases = " ".join("WHEN ? THEN ?" for _ in changed)
                    item_ids = ", ".join("?" for _ in changed)
                    order_params = [value for pair in changed.items() for value in pair]
                    await session.execute(
                        "UPDATE watchlist_items "
                        "SET group_ref_id = CASE WHEN id = ? THEN ? ELSE group_ref_id END, "
                        f"sort_order = CASE id {cases} END, updated_at = ? WHERE id IN ({item_ids})",
                        (item_id, target_group_id, *order_params, _serialize_datetime(datetime.now(timezone.utc)), *changed),
                    )
        except IntegrityError as exc:
            if getattr(exc.orig, "args", ())[:1] == (1062,):
                raise ValueError("Symbol already exists in group") from exc
            raise

    async def _require_group(self, group_id: int) -> WatchlistGroupRecord | None:
        if int(group_id) <= 0:
            return None
        return await self.get_group(int(group_id))

    async def _reindex_groups(self) -> None:
        rows = await self.fetch_all(
            "SELECT id FROM watchlist_groups ORDER BY sort_order ASC, id ASC"
        )
        now = _serialize_datetime(datetime.now(timezone.utc))
        for index, row in enumerate(rows):
            group_id = _to_int(row.get("id"), default=0)
            if group_id <= 0:
                continue
            await self.execute(
                "UPDATE watchlist_groups SET sort_order = ?, updated_at = ? WHERE id = ?",
                [index, now, group_id],
            )

    async def _reindex_group_items(self, group_id: int) -> None:
        rows = await self.fetch_all(
            "SELECT id FROM watchlist_items WHERE group_ref_id = ? ORDER BY sort_order ASC, id ASC",
            [int(group_id)],
        )
        now = _serialize_datetime(datetime.now(timezone.utc))
        for index, row in enumerate(rows):
            item_id = _to_int(row.get("id"), default=0)
            if item_id <= 0:
                continue
            await self.execute(
                "UPDATE watchlist_items SET sort_order = ?, updated_at = ? WHERE id = ?",
                [index, now, item_id],
            )

    @staticmethod
    def _row_to_group(row: dict[str, Any]) -> WatchlistGroupRecord:
        return WatchlistGroupRecord(
            id=_to_int(row.get("id")),
            name=str(row.get("name") or ""),
            group_type=str(row.get("group_type") or "manual").lower(),
            strategy_ref_id=_to_int(row.get("strategy_ref_id"), default=-1)
            if row.get("strategy_ref_id") is not None
            else None,
            sort_order=_to_int(row.get("sort_order")),
            created_at=_deserialize_datetime(row.get("created_at")),
            updated_at=_deserialize_datetime(row.get("updated_at")),
            items=[],
        )

    @staticmethod
    def _row_to_item(row: dict[str, Any]) -> WatchlistItemRecord:
        return WatchlistItemRecord(
            id=_to_int(row.get("id")),
            group_ref_id=_to_int(row.get("group_ref_id")),
            symbol=str(row.get("symbol") or ""),
            sort_order=_to_int(row.get("sort_order")),
            created_at=_deserialize_datetime(row.get("created_at")),
            updated_at=_deserialize_datetime(row.get("updated_at")),
        )
