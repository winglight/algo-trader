"""Redis-backed history bar cache maintained by the market data service."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement
from ati_shared_sdk.common.market_data.timeframes import coerce_supported_bar_timeframe as _coerce_supported_bar_timeframe
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.serialization import deserialize_message, serialize_message

LOGGER = logging.getLogger(__name__)

_TARGETS_HASH_KEY = "market:history_cache:targets"
_STATUS_HASH_KEY = "market:history_cache:status"
_BAR_KEY_PREFIX = "market:history_cache:bars"
_DEFAULT_MAX_BARS = 50_000
_DEFAULT_RECENT_WARM_BARS = 1000
_DEFAULT_TTL_SECONDS = 24 * 60 * 60
_MAX_TTL_SECONDS = 24 * 60 * 60


@dataclass(slots=True, frozen=True)
class HistoryCacheTarget:
    symbol: str
    timeframe: str
    owner_id: str = "market-data-client"
    source: str | None = None
    strategy_id: str | None = None
    subscription_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return target_key(self.symbol, self.timeframe)


def normalize_timeframe(value: str | None) -> str | None:
    return _coerce_supported_bar_timeframe(value)


def target_key(symbol: str, timeframe: str) -> str:
    canonical_timeframe = normalize_timeframe(timeframe) or timeframe.strip().lower()
    return f"{symbol.strip().upper()}:{canonical_timeframe}"


def redis_bar_key(symbol: str, timeframe: str) -> str:
    return f"{_BAR_KEY_PREFIX}:{target_key(symbol, timeframe)}"


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _requested_range(metadata: Any) -> tuple[datetime | None, datetime | None]:
    if not isinstance(metadata, Mapping):
        return None, None
    start = _parse_timestamp(metadata.get("startTime") or metadata.get("start_time"))
    end = _parse_timestamp(metadata.get("endTime") or metadata.get("end_time"))
    if start is None or end is None or end < start:
        return None, None
    return start.astimezone(UTC), end.astimezone(UTC)


def _timeframe_interval(timeframe: str) -> timedelta:
    token = timeframe.strip().lower().removeprefix("bar_")
    if token.endswith("mo") and token[:-2].isdigit():
        return timedelta(days=max(1, int(token[:-2])) * 30)
    if len(token) < 2:
        return timedelta(minutes=1)
    try:
        value = int(token[:-1])
    except ValueError:
        return timedelta(minutes=1)
    unit = token[-1]
    factors = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
        "y": 31536000,
    }
    return timedelta(seconds=max(1, value) * factors.get(unit, 60))


def _normalise_bar(record: Mapping[str, Any], *, symbol: str) -> dict[str, Any] | None:
    timestamp = _parse_timestamp(record.get("timestamp"))
    if timestamp is None:
        return None
    try:
        normalised = {
            "symbol": str(record.get("symbol") or symbol).strip().upper(),
            "timestamp": timestamp.astimezone(UTC).isoformat(),
            "open": float(record.get("open")),
            "high": float(record.get("high")),
            "low": float(record.get("low")),
            "close": float(record.get("close")),
            "volume": float(record.get("volume") or 0.0),
        }
        for key in ("time", "start", "end", "timeframe", "interval", "is_closed"):
            if key in record:
                normalised[key] = record[key]
        return normalised
    except (TypeError, ValueError):
        return None


def _merge_bars(
    existing: Iterable[Mapping[str, Any]],
    incoming: Iterable[Mapping[str, Any]],
    *,
    max_bars: int,
    symbol: str,
) -> list[dict[str, Any]]:
    by_ts: dict[str, dict[str, Any]] = {}
    for sequence in (existing, incoming):
        for record in sequence:
            normalised = _normalise_bar(record, symbol=symbol)
            if normalised is None:
                continue
            by_ts[normalised["timestamp"]] = normalised
    ordered = [by_ts[key] for key in sorted(by_ts)]
    return ordered[-max(1, max_bars) :]


class HistoryCacheManager:
    """Maintain strategy-requested historical bars exclusively in Redis."""

    def __init__(
        self,
        *,
        redis_manager: RedisClientManager | None,
        max_bars: int = _DEFAULT_MAX_BARS,
        ttl_seconds: int = _DEFAULT_TTL_SECONDS,
        fetcher: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None,
        provider: Any | None = None,
        disk_cache_enabled: Callable[[], Awaitable[bool] | bool] | None = None,
    ) -> None:
        # Deprecated injection points are accepted so existing composition code
        # and tests fail safely during rollout; neither is read or written.
        del provider, disk_cache_enabled
        self._redis_manager = redis_manager
        self.signals = None
        self._closing = False
        self._max_bars = max(1, int(max_bars or _DEFAULT_MAX_BARS))
        self._ttl_seconds = max(1, int(ttl_seconds or _DEFAULT_TTL_SECONDS))
        self._fetcher = fetcher
        self._tasks: set[asyncio.Task[None]] = set()
        self._warm_tasks_by_key: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    def _ttl_for_timeframe(self, timeframe: str) -> int | None:
        del timeframe
        # A registered live strategy owns this bounded Redis dataset. Keep it
        # until the owner is explicitly removed instead of letting a weekend
        # or market holiday expire the startup history underneath the runner.
        return None

    async def sync_targets(
        self,
        targets: Iterable[HistoryCacheTarget],
        *,
        owner_id: str,
        remove_missing: bool = True,
        wait_for_warm: bool = True,
    ) -> dict[str, Any]:
        client = await self._redis_client()
        if client is None:
            return {"status": "redis_unavailable", "targets": 0}

        normalized = [target for target in targets if target.symbol and target.timeframe]
        desired_keys = {target.key for target in normalized}
        existing = await self._load_targets(client)
        existing_keys = set(existing)
        raw_status_values = await client.hgetall(_STATUS_HASH_KEY)
        status_values = {
            key.decode() if isinstance(key, bytes) else str(key): value
            for key, value in (raw_status_values or {}).items()
        }
        now = datetime.now(UTC).isoformat()

        for target in normalized:
            payload = existing.get(target.key) or {
                "symbol": target.symbol.strip().upper(),
                "timeframe": target.timeframe,
                "owners": {},
                "created_at": now,
            }
            owners = payload.setdefault("owners", {})
            owners[owner_id] = {
                "source": target.source,
                "strategy_id": target.strategy_id,
                "subscription_id": target.subscription_id,
                "metadata": dict(target.metadata or {}),
                "updated_at": now,
            }
            payload["updated_at"] = now
            existing[target.key] = payload

        if remove_missing:
            for key, payload in list(existing.items()):
                owners = payload.get("owners")
                if not isinstance(owners, dict) or owner_id not in owners:
                    continue
                if key in desired_keys:
                    continue
                owners.pop(owner_id, None)
                payload["updated_at"] = now
                if owners:
                    existing[key] = payload
                else:
                    existing.pop(key, None)
                    await client.hdel(_STATUS_HASH_KEY, key)

        if existing:
            await client.hset(
                _TARGETS_HASH_KEY,
                mapping={key: json.dumps(value, separators=(",", ":")) for key, value in existing.items()},
            )
        raw_keys = await client.hkeys(_TARGETS_HASH_KEY)
        persisted_keys = {
            key.decode() if isinstance(key, bytes) else str(key)
            for key in (raw_keys or [])
        }
        stale_keys = persisted_keys - set(existing)
        if stale_keys:
            await client.hdel(_TARGETS_HASH_KEY, *stale_keys)

        if wait_for_warm:
            for target in normalized:
                should_warm = await self._should_warm_target(
                    client,
                    target,
                    existing_keys=existing_keys,
                    status_values=status_values,
                )
                if should_warm:
                    self.ensure_warm(target.symbol, target.timeframe)
        return {"status": "accepted", "targets": len(normalized)}

    def ensure_warm(self, symbol: str, timeframe: str) -> None:
        key = target_key(symbol, timeframe)
        existing = self._warm_tasks_by_key.get(key)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._warm_and_publish(symbol.strip().upper(), timeframe),
            name=f"market-history-cache-warm-{symbol}-{timeframe}",
        )
        self._tasks.add(task)
        self._warm_tasks_by_key[key] = task

        def _discard(completed: asyncio.Task[None]) -> None:
            self._tasks.discard(completed)
            if self._warm_tasks_by_key.get(key) is completed:
                self._warm_tasks_by_key.pop(key, None)

        task.add_done_callback(_discard)

    def _notify_change(self, symbol: str, timeframe: str) -> None:
        if self.signals is not None and not self._closing:
            self.signals.notify("market.history", target_key(symbol, timeframe))

    async def _warm_and_publish(self, symbol: str, timeframe: str) -> None:
        try:
            await self._warm_target(symbol, timeframe)
        finally:
            key = target_key(symbol, timeframe)
            if self._warm_tasks_by_key.get(key) is asyncio.current_task():
                self._warm_tasks_by_key.pop(key, None)
            # Status no longer reports 'warming' before announcing completion.
            self._notify_change(symbol, timeframe)

    async def _should_warm_target(
        self,
        client: Any,
        target: HistoryCacheTarget,
        *,
        existing_keys: set[str],
        status_values: Mapping[str, Any],
    ) -> bool:
        key = target.key
        existing = self._warm_tasks_by_key.get(key)
        if existing is not None and not existing.done():
            return False
        requested_start, requested_end = _requested_range(target.metadata)
        # Existing strategy targets may request a wider/newer history window
        # after downtime. Registration alone is not proof that it is cached.
        if key in existing_keys and (requested_start is None or requested_end is None):
            return False
        if requested_start is not None and requested_end is not None:
            status_values = {
                raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key): value
                for raw_key, value in (await client.hgetall(_STATUS_HASH_KEY)).items()
            }
            raw_status = status_values.get(key)
            if raw_status:
                try:
                    status = json.loads(raw_status)
                except (TypeError, json.JSONDecodeError):
                    status = {}
                updated_at = _parse_timestamp(status.get("updated_at"))
                if key in existing_keys and updated_at is not None and (
                    datetime.now(UTC) - updated_at
                ).total_seconds() < 60:
                    return False
                covered_start = _parse_timestamp(status.get("covered_start"))
                covered_end = _parse_timestamp(status.get("covered_end"))
                if (
                    covered_start is not None
                    and covered_end is not None
                    and covered_start <= requested_start
                    and covered_end >= requested_end
                    and status.get("status") in {"ready", "empty"}
                ):
                    return False
            return True
        try:
            bar_count = int(
                await client.llen(redis_bar_key(target.symbol, target.timeframe)) or 0
            )
        except Exception:
            LOGGER.exception("Failed to inspect history cache bar count")
            return False
        return bar_count <= 0

    async def append_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        bars: Iterable[Mapping[str, Any]],
    ) -> None:
        client = await self._redis_client()
        if client is None:
            return
        key = target_key(symbol, timeframe)
        if not await client.hexists(_TARGETS_HASH_KEY, key) and not await client.exists(
            redis_bar_key(symbol, timeframe)
        ):
            return
        await self._write_bars(client, symbol=symbol, timeframe=timeframe, incoming=bars)

    async def store_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        bars: Iterable[Mapping[str, Any]],
    ) -> None:
        """Cache broker history even when no strategy owner is registered yet."""

        client = await self._redis_client()
        if client is None:
            return
        await self._write_bars(client, symbol=symbol, timeframe=timeframe, incoming=bars)

    async def replace_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        bars: Iterable[Mapping[str, Any]],
    ) -> None:
        """Compatibility alias; history datasets are always merged per bar."""

        await self.store_bars(symbol=symbol, timeframe=timeframe, bars=bars)

    async def read_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        client = await self._redis_client()
        if client is None:
            return []
        key = redis_bar_key(symbol, timeframe)
        payloads = await client.lrange(key, 0, -1)
        start_utc = start.astimezone(UTC) if start and start.tzinfo else start.replace(tzinfo=UTC) if start else None
        end_utc = end.astimezone(UTC) if end and end.tzinfo else end.replace(tzinfo=UTC) if end else None
        interval = _timeframe_interval(timeframe)
        bars: list[dict[str, Any]] = []
        for payload in payloads or []:
            try:
                decoded = deserialize_message(payload)
            except Exception:
                continue
            if not isinstance(decoded, Mapping):
                continue
            # Redis retains the full strategy window. A chart usually asks for
            # only its recent tail; reject excluded clocks before normalising
            # OHLC and constructing boundaries for every retained row.
            timestamp = _parse_timestamp(decoded.get("timestamp"))
            if timestamp is None:
                continue
            if start_utc is not None and timestamp < start_utc:
                continue
            if end_utc is not None and timestamp > end_utc:
                continue
            normalised = _normalise_bar(decoded, symbol=symbol)
            if normalised is None:
                continue
            timestamp = _parse_timestamp(normalised.get("timestamp"))
            if timestamp is None:
                continue
            # HistoricalBar.time from fetch_direct_bars is an IB bar-open
            # timestamp. Live cache records already carry explicit boundaries.
            # Bind legacy historical rows here, where their cache provenance is
            # known, before the generic response decorator can treat them as
            # end-labelled observations.
            if (interval < timedelta(days=1)
                    and normalised.get("start") is None and normalised.get("end") is None):
                normalised["start"] = timestamp.isoformat()
                normalised["end"] = (timestamp + interval).isoformat()
            bars.append(normalised)
        bars.sort(key=lambda item: item["timestamp"])
        return bars

    async def latest_bar(self, *, symbol: str, timeframe: str) -> dict[str, Any] | None:
        """Read the actual retained tail without provider IO or freshness changes."""
        client = await self._redis_client()
        if client is None:
            raise ConnectionError("Redis history cache is unavailable")
        payloads = await client.lrange(redis_bar_key(symbol, timeframe), -1, -1)
        if not payloads:
            return None
        try:
            decoded = deserialize_message(payloads[-1])
        except Exception:
            return None
        if not isinstance(decoded, Mapping):
            return None
        record = _normalise_bar(decoded, symbol=symbol)
        if record is None:
            return None
        timestamp = _parse_timestamp(record.get("timestamp"))
        if timestamp is None:
            return None
        interval = _timeframe_interval(timeframe)
        if interval < timedelta(days=1) and record.get("start") is None and record.get("end") is None:
            record["start"] = timestamp.isoformat()
            record["end"] = (timestamp + interval).isoformat()
        return record

    async def bar_summary(self, *, symbol: str, timeframe: str) -> dict[str, Any]:
        """Inspect one retained dataset without registering an owner or loading bars."""
        client = await self._redis_client()
        if client is None:
            return {"bar_count": 0, "first_bar_at": None, "last_bar_at": None}
        key = redis_bar_key(symbol, timeframe)
        count = max(0, int(await client.llen(key) or 0))
        first, last = (
            await self._bar_time_bounds(client, key=key, symbol=symbol)
            if count else (None, None)
        )
        return {"bar_count": count, "first_bar_at": first, "last_bar_at": last}

    async def status(self) -> list[dict[str, Any]]:
        client = await self._redis_client()
        if client is None:
            return []
        targets = await self._load_targets(client)
        raw_status_values = await client.hgetall(_STATUS_HASH_KEY)
        raw_status = {
            key.decode() if isinstance(key, bytes) else str(key): value
            for key, value in (raw_status_values or {}).items()
        }
        results: list[dict[str, Any]] = []
        for key, target in targets.items():
            status_payload: dict[str, Any] = {}
            raw = raw_status.get(key)
            if raw:
                try:
                    decoded = json.loads(raw)
                    if isinstance(decoded, dict):
                        status_payload = decoded
                except json.JSONDecodeError:
                    status_payload = {"status": "invalid_status_payload"}
            bar_key = redis_bar_key(target["symbol"], target["timeframe"])
            bar_count = await client.llen(bar_key)
            first_bar_at, last_bar_at = await self._bar_time_bounds(
                client,
                key=bar_key,
                symbol=str(target["symbol"]),
            )
            warm_task = self._warm_tasks_by_key.get(key)
            if warm_task is not None and not warm_task.done():
                status_payload = {**status_payload, "status": "warming"}
            elif not bar_count and status_payload.get("status") == "ready":
                status_payload = {**status_payload, "status": "empty", "reason": "cached_bars_missing"}
            results.append(
                {
                    **target,
                    "key": key,
                    "cache_key": bar_key,
                    "bar_count": int(bar_count or 0),
                    "first_bar_at": first_bar_at,
                    "last_bar_at": last_bar_at,
                    "max_bars": self._max_bars,
                    **status_payload,
                }
            )
        results.sort(key=lambda item: (str(item.get("symbol")), str(item.get("timeframe"))))
        return results

    async def _bar_time_bounds(
        self,
        client: Any,
        *,
        key: str,
        symbol: str,
    ) -> tuple[str | None, str | None]:
        try:
            # The shared list is maintained in timestamp order. Status probes
            # need its endpoints, never a scan/decode of the complete dataset.
            first = await client.lrange(key, 0, 0)
            last = await client.lrange(key, -1, -1)
            payloads = [*(first or []), *(last or [])]
        except Exception:
            LOGGER.exception("Failed to inspect history cache bar timestamps")
            return None, None
        timestamps: list[str] = []
        for payload in payloads or []:
            try:
                decoded = deserialize_message(payload)
            except Exception:
                continue
            if not isinstance(decoded, Mapping):
                continue
            normalised = _normalise_bar(decoded, symbol=symbol)
            if normalised is None:
                continue
            timestamp = str(normalised.get("timestamp") or "").strip()
            if timestamp:
                timestamps.append(timestamp)
        if not timestamps:
            return None, None
        timestamps.sort()
        return timestamps[0], timestamps[-1]

    async def shutdown(self) -> None:
        self._closing = True
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _warm_target(self, symbol: str, timeframe: str) -> None:
        client = await self._redis_client()
        if client is None:
            return
        async with self._lock:
            covered_start: datetime | None = None
            covered_end: datetime | None = None
            while True:
                requested_start, requested_end = await self._desired_range(
                    client, symbol=symbol, timeframe=timeframe
                )
                now = datetime.now(UTC)
                start = requested_start or (
                    now
                    - (
                        _timeframe_interval(timeframe)
                        * (min(self._max_bars, _DEFAULT_RECENT_WARM_BARS) + 5)
                    )
                )
                end = requested_end or now
                if (
                    covered_start is not None
                    and covered_end is not None
                    and covered_start <= start
                    and covered_end >= end
                ):
                    return
                records: list[dict[str, Any]] = []
                source = "broker"
                if self._fetcher is not None:
                    try:
                        fetched = await self._fetcher(
                            symbol, timeframe=timeframe, start=start, end=end
                        )
                        records = _merge_bars(
                            records,
                            fetched,
                            max_bars=self._max_bars,
                            symbol=symbol,
                        )
                    except Exception as exc:
                        await self._write_status(
                            client,
                            symbol=symbol,
                            timeframe=timeframe,
                            status="degraded",
                            reason=str(exc),
                            source=source,
                            bars=len(records),
                            covered_start=covered_start,
                            covered_end=covered_end,
                        )
                        return

                await self._write_bars(
                    client, symbol=symbol, timeframe=timeframe, incoming=records
                )
                covered_start = (
                    start
                    if covered_start is None
                    else min(covered_start, start)
                )
                covered_end = end if covered_end is None else max(covered_end, end)
                capacity_limited = False
                if len(records) >= self._max_bars:
                    targets = await self._load_targets(client)
                    owners = targets.get(target_key(symbol, timeframe), {}).get("owners", {})
                    requirement = HistoryRequirement()
                    for owner in owners.values():
                        metadata = owner.get("metadata") or {}
                        requirement = requirement.union(
                            HistoryRequirement.coerce(metadata.get("historyRequirement"))
                        )
                    if requirement.has_calendar_windows:
                        retained = await self.read_bars(symbol=symbol, timeframe=timeframe)
                        capacity_limited = not HistoryCoveragePlanner().evaluate(
                            retained, requirement
                        ).ready
                        if capacity_limited and retained:
                            covered_start = _parse_timestamp(retained[0]["timestamp"])
                await self._write_status(
                    client,
                    symbol=symbol,
                    timeframe=timeframe,
                    status="degraded" if capacity_limited else "ready" if records else "empty",
                    reason=(
                        f"history_cache_capacity_insufficient: max_bars={self._max_bars}; "
                        "calendar feature history is not covered"
                        if capacity_limited else None
                    ),
                    source=source,
                    bars=len(records),
                    covered_start=covered_start,
                    covered_end=covered_end,
                )
                if capacity_limited:
                    return
                latest_start, latest_end = await self._desired_range(
                    client, symbol=symbol, timeframe=timeframe
                )
                if (
                    latest_start is None
                    or latest_end is None
                    or (
                        covered_start <= latest_start
                        and covered_end >= latest_end
                    )
                ):
                    return

    async def _write_bars(
        self,
        client: Any,
        *,
        symbol: str,
        timeframe: str,
        incoming: Iterable[Mapping[str, Any]],
    ) -> None:
        async with self._write_lock:
            await self._write_bars_locked(
                client,
                symbol=symbol,
                timeframe=timeframe,
                incoming=incoming,
            )

    async def _write_bars_locked(
        self,
        client: Any,
        *,
        symbol: str,
        timeframe: str,
        incoming: Iterable[Mapping[str, Any]],
    ) -> None:
        key = redis_bar_key(symbol, timeframe)
        existing_payloads = await client.lrange(key, -self._max_bars, -1)
        existing: list[dict[str, Any]] = []
        existing_payload_by_timestamp: dict[str, Any] = {}
        for payload in existing_payloads or []:
            try:
                decoded = deserialize_message(payload)
            except Exception:
                continue
            if isinstance(decoded, Mapping):
                normalised = _normalise_bar(decoded, symbol=symbol)
                if normalised is not None:
                    existing.append(normalised)
                    existing_payload_by_timestamp[normalised["timestamp"]] = payload
        incoming_by_timestamp = {
            normalised["timestamp"]: normalised
            for record in incoming
            if (normalised := _normalise_bar(record, symbol=symbol)) is not None
        }
        pipe = client.pipeline()

        # Update existing bars in place first. Newly discovered timestamps are
        # inserted in chronological order without deleting/replacing the full
        # symbol/timeframe dataset.
        existing_index = {
            record["timestamp"]: index for index, record in enumerate(existing)
        }
        updated_payload_by_timestamp = dict(existing_payload_by_timestamp)
        changed = False
        for timestamp, record in incoming_by_timestamp.items():
            if timestamp not in existing_index:
                continue
            if existing[existing_index[timestamp]] == record:
                continue
            changed = True
            payload = serialize_message(record)
            pipe.lset(key, existing_index[timestamp], payload)
            updated_payload_by_timestamp[timestamp] = payload

        existing_timestamps = sorted(existing_index)
        for timestamp in sorted(set(incoming_by_timestamp) - set(existing_index)):
            changed = True
            payload = serialize_message(incoming_by_timestamp[timestamp])
            pivot = next((item for item in existing_timestamps if item > timestamp), None)
            if pivot is None:
                pipe.rpush(key, payload)
            else:
                pipe.linsert(
                    key,
                    "BEFORE",
                    updated_payload_by_timestamp[pivot],
                    payload,
                )

        if existing or incoming_by_timestamp:
            pipe.ltrim(key, -self._max_bars, -1)
            ttl = self._ttl_for_timeframe(timeframe)
            if ttl is not None:
                pipe.expire(key, ttl)
        await pipe.execute()
        if changed:
            self._notify_change(symbol, timeframe)

    async def _write_status(
        self,
        client: Any,
        *,
        symbol: str,
        timeframe: str,
        status: str,
        reason: str | None,
        source: str,
        bars: int,
        covered_start: datetime | None = None,
        covered_end: datetime | None = None,
    ) -> None:
        payload = {
            "status": status,
            "reason": reason,
            "source": source,
            "bars": bars,
            "covered_start": covered_start.isoformat() if covered_start else None,
            "covered_end": covered_end.isoformat() if covered_end else None,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        await client.hset(
            _STATUS_HASH_KEY,
            target_key(symbol, timeframe),
            json.dumps(payload, separators=(",", ":")),
        )
        self._notify_change(symbol, timeframe)

    async def _desired_range(
        self,
        client: Any,
        *,
        symbol: str,
        timeframe: str,
    ) -> tuple[datetime | None, datetime | None]:
        targets = await self._load_targets(client)
        payload = targets.get(target_key(symbol, timeframe), {})
        starts: list[datetime] = []
        ends: list[datetime] = []
        owners = payload.get("owners")
        if isinstance(owners, Mapping):
            for owner in owners.values():
                metadata = owner.get("metadata") if isinstance(owner, Mapping) else None
                start, end = _requested_range(metadata)
                if start is not None and end is not None:
                    starts.append(start)
                    ends.append(end)
        if not starts or not ends:
            return None, None
        return min(starts), max(ends)

    async def _load_targets(self, client: Any) -> dict[str, dict[str, Any]]:
        raw = await client.hgetall(_TARGETS_HASH_KEY)
        result: dict[str, dict[str, Any]] = {}
        for key, value in (raw or {}).items():
            key_text = key.decode() if isinstance(key, bytes) else str(key)
            try:
                decoded = json.loads(value)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(decoded, dict):
                result[key_text] = decoded
        return result

    async def _redis_client(self) -> Any | None:
        if self._redis_manager is None:
            return None
        try:
            return await self._redis_manager.get_client()
        except Exception:
            LOGGER.exception("Failed to acquire Redis client for history cache")
            return None
