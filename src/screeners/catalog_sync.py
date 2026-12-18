"""Daily, single-owner synchronization of the active adapter catalog."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ati_shared_sdk.common.change_signals import ChangeSignals
from ati_shared_sdk.common.change_workers import run_change_worker

from .broker_runner_client import ScreenersBrokerRunnerClient
from .catalog import CatalogDocument, CatalogError, parse_ib_scanner_catalog
from .repository import ScreenersRepository
from .settings import ScreenersSettings


LOGGER = logging.getLogger(__name__)

_RENEW_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


class CatalogRedis(Protocol):
    async def set(self, *args: Any, **kwargs: Any) -> Any: ...

    async def get(self, key: str) -> Any: ...

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any: ...


@dataclass(slots=True, frozen=True)
class CatalogSyncResult:
    status: str
    changed: bool
    version: str | None
    item_count: int
    source_sha256: str | None
    checked_at: str
    code: str | None = None
    attempts: int = 1


class CatalogCoordinator:
    def __init__(
        self,
        *,
        settings: ScreenersSettings,
        repository: ScreenersRepository,
        redis: CatalogRedis,
        broker_runner: ScreenersBrokerRunnerClient,
        runtime_signals: ChangeSignals | None = None,
        registry_signals: ChangeSignals | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.redis = redis
        self.broker_runner = broker_runner
        self._runtime_signals = runtime_signals
        self._registry_signals = registry_signals
        self._stop = asyncio.Event()
        self._startup_requested = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._source_tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        if not self.settings.catalog_sync_enabled:
            return
        if self._task is None or self._task.done():
            self._stop.clear()
            self._startup_requested.set()
            if not self._source_tasks:
                sources = (
                    (self._runtime_signals, {"runner.connection"}, set()),
                    (self._registry_signals, set(), {self.settings.broker_runner_service_name}),
                )
                self._source_tasks = [
                    asyncio.create_task(
                        run_change_worker(
                            signals,
                            self._request_startup_check,
                            topics=topics,
                            registry_services=services,
                            logger=LOGGER,
                        ),
                        name="screeners-catalog-source",
                    )
                    for signals, topics, services in sources
                    if signals is not None
                ]
            self._task = asyncio.create_task(self._loop(), name="screeners-catalog-sync")

    async def stop(self) -> None:
        self._stop.set()
        tasks, self._source_tasks = self._source_tasks, []
        if self._task is not None:
            tasks.append(self._task)
        self._task = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

    async def _request_startup_check(self, _subjects: set[str] | None) -> None:
        self._startup_requested.set()

    async def sync(
        self,
        *,
        idempotency_key: str | None = None,
        trigger_type: str = "MANUAL",
    ) -> CatalogSyncResult:
        checked_at = datetime.now(timezone.utc)
        cache_key = self._idempotency_key(idempotency_key)
        if cache_key:
            cached = await self.redis.get(cache_key)
            if cached:
                if isinstance(cached, bytes):
                    cached = cached.decode("utf-8")
                return CatalogSyncResult(**json.loads(str(cached)))

        token = uuid4().hex
        acquired = await self.redis.set(
            self.settings.catalog_lock_key,
            token,
            nx=True,
            ex=self.settings.catalog_lock_ttl_seconds,
        )
        if not acquired:
            return CatalogSyncResult(
                status="SKIPPED_LOCKED",
                changed=False,
                version=None,
                item_count=0,
                source_sha256=None,
                checked_at=checked_at.isoformat(),
                code="screener_catalog_sync_in_progress",
                attempts=0,
            )

        sync_run_id = f"catalog-sync-{uuid4().hex}"
        lock_lost = asyncio.Event()
        renew = asyncio.create_task(
            self._renew_lock(token, lock_lost), name="screeners-catalog-lock-renew"
        )
        try:
            await self.repository.begin_catalog_sync(
                sync_run_id,
                provider="ib",
                trigger_type=trigger_type,
                adapter_id=None,
                started_at=checked_at,
            )
            last_error: Exception | None = None
            result: CatalogSyncResult | None = None
            document: CatalogDocument | None = None
            for attempt in range(1, self.settings.catalog_retry_attempts + 1):
                try:
                    xml = await self.broker_runner.scanner_parameters()
                    document = parse_ib_scanner_catalog(
                        xml, max_bytes=self.settings.catalog_max_xml_bytes
                    )
                    await self._validate_counts(document)
                    if lock_lost.is_set():
                        raise CatalogError(
                            "Catalog sync lock ownership was lost",
                            code="screener_catalog_lock_lost",
                        )
                    stored = await self.repository.activate_catalog(
                        document, fetched_at=checked_at
                    )
                    result = CatalogSyncResult(
                        status="ACTIVE",
                        changed=bool(stored["changed"]),
                        version=str(stored["version"]),
                        item_count=int(stored["item_count"]),
                        source_sha256=document.source_sha256,
                        checked_at=checked_at.isoformat(),
                        attempts=attempt,
                    )
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_error = exc
                    from ati_shared_sdk.common.event_consumers import transport_failure
                    if not transport_failure(exc):
                        break
                    if attempt < self.settings.catalog_retry_attempts:
                        await asyncio.sleep(
                            self.settings.catalog_retry_delay_seconds * attempt
                        )
            if result is None or document is None:
                error = last_error or RuntimeError("screener_catalog_sync_failed")
                code = str(
                    getattr(error, "code", None)
                    or str(error)
                    or "screener_catalog_sync_failed"
                )
                await self.repository.finish_catalog_sync(
                    sync_run_id,
                    status="FAILED",
                    finished_at=datetime.now(timezone.utc),
                    error_code=code,
                    error_detail={
                        "type": type(error).__name__,
                        "message": str(error)[:1000],
                        "attempts": attempt,
                        "lastKnownGoodPreserved": True,
                    },
                )
                raise error
            await self.repository.finish_catalog_sync(
                sync_run_id,
                status="SUCCEEDED",
                finished_at=datetime.now(timezone.utc),
                catalog_version=result.version,
                source_hash=result.source_sha256,
                counts=dict(document.source_counts),
            )
            if cache_key:
                await self.redis.set(
                    cache_key,
                    json.dumps(asdict(result), sort_keys=True, separators=(",", ":")),
                    ex=24 * 60 * 60,
                )
            return result
        except asyncio.CancelledError:
            with suppress(Exception):
                await self.repository.finish_catalog_sync(
                    sync_run_id,
                    status="FAILED",
                    finished_at=datetime.now(timezone.utc),
                    error_code="screener_catalog_sync_cancelled",
                    error_detail={"lastKnownGoodPreserved": True},
                )
            raise
        finally:
            renew.cancel()
            with suppress(asyncio.CancelledError):
                await renew
            await self.redis.eval(
                _RELEASE_SCRIPT, 1, self.settings.catalog_lock_key, token
            )

    async def _validate_counts(self, document: CatalogDocument) -> None:
        previous = await self.repository.active_catalog_counts(document.provider)
        for kind in ("discovery_source", "native_field"):
            old_count = int(previous.get(kind) or 0)
            new_count = int(document.source_counts.get(kind) or 0)
            if old_count and new_count < old_count * self.settings.catalog_min_count_ratio:
                raise CatalogError(
                    f"Catalog {kind} count dropped from {old_count} to {new_count}",
                    code="screener_catalog_count_anomaly",
                )

    async def _renew_lock(self, token: str, lock_lost: asyncio.Event) -> None:
        interval = max(1.0, self.settings.catalog_lock_ttl_seconds / 3)
        while not self._stop.is_set():
            await asyncio.sleep(interval)
            renewed = await self.redis.eval(
                _RENEW_SCRIPT,
                1,
                self.settings.catalog_lock_key,
                token,
                self.settings.catalog_lock_ttl_seconds,
            )
            if not renewed:
                lock_lost.set()
                return

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_sync: float | None = None
        while not self._stop.is_set():
            if next_sync is None:
                next_sync = loop.time() + _seconds_until_next_sync(
                    timezone_name=self.settings.catalog_sync_timezone,
                    hour=self.settings.catalog_sync_hour,
                    minute=self.settings.catalog_sync_minute,
                )
            try:
                async with asyncio.timeout_at(next_sync):
                    await self._startup_requested.wait()
            except asyncio.TimeoutError:
                next_sync = None
                try:
                    await self.sync(trigger_type="SCHEDULED")
                except Exception:
                    LOGGER.exception("Scheduled Screener catalog synchronization failed")
            else:
                self._startup_requested.clear()
                try:
                    await self.sync_on_startup_if_needed()
                except Exception:
                    LOGGER.exception("Startup Screener catalog synchronization failed")

    async def sync_on_startup_if_needed(
        self, *, now: datetime | None = None
    ) -> CatalogSyncResult | None:
        """Refresh a missing or stale catalog at startup or source recovery.

        The daily scheduler alone is insufficient for a new database: a
        service started after the configured refresh time would otherwise stay
        unusable until the next day. A catalog checked in the last 24 hours is
        already fresh enough to wait for the normal schedule.
        """

        active = await self.repository.active_catalog("ib")
        if active is not None:
            checked_at = _catalog_datetime(active.get("last_checked_at"))
            current = now or datetime.now(timezone.utc)
            if checked_at is not None and current - checked_at <= timedelta(hours=24):
                return None
        return await self.sync(trigger_type="STARTUP")

    @staticmethod
    def _idempotency_key(value: str | None) -> str | None:
        normalized = str(value or "").strip()
        if not normalized:
            return None
        if len(normalized) > 128:
            raise ValueError("screener_catalog_idempotency_key_invalid")
        return f"screeners:catalog:idempotency:{normalized}"


def _seconds_until_next_sync(
    *, timezone_name: str, hour: int, minute: int, now: datetime | None = None
) -> float:
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("screener_catalog_timezone_invalid") from exc
    current = (now or datetime.now(timezone.utc)).astimezone(zone)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return max(1.0, (target - current).total_seconds())


def _catalog_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


__all__ = ["CatalogCoordinator", "CatalogSyncResult", "_seconds_until_next_sync"]
