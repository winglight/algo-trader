from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from algo_trader_broker_sdk import BrokerConnectionError
from src.screeners.catalog import CatalogDocument, CatalogError, parse_ib_scanner_catalog
from src.screeners.catalog_sync import CatalogCoordinator, _seconds_until_next_sync
from src.screeners.repository import ScreenersRepository
from src.screeners.settings import ScreenersSettings


ROOT = Path(__file__).resolve().parents[2]
XML = (ROOT / "tests/screeners/fixtures/ib_scanner_parameters_sample.xml").read_text(
    encoding="utf-8"
)


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        del ex
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def eval(self, script: str, _numkeys: int, *args: Any) -> int:
        key = str(args[0])
        token = str(args[1])
        if self.values.get(key) != token:
            return 0
        if "del" in script:
            del self.values[key]
        return 1


class FakeBroker:
    def __init__(self, xml: str = XML) -> None:
        self.xml = xml
        self.calls = 0

    async def scanner_parameters(self) -> str:
        self.calls += 1
        return self.xml


class FakeRepository:
    def __init__(
        self,
        counts: dict[str, int] | None = None,
        active: dict[str, Any] | None = None,
    ) -> None:
        self.counts = counts or {}
        self.active = active
        self.hash: str | None = None
        self.calls: list[CatalogDocument] = []
        self.sync_runs: dict[str, dict[str, Any]] = {}

    async def begin_catalog_sync(
        self,
        sync_run_id: str,
        *,
        provider: str,
        trigger_type: str,
        adapter_id: str | None,
        started_at: datetime,
    ) -> None:
        self.sync_runs[sync_run_id] = {
            "provider": provider,
            "trigger_type": trigger_type,
            "adapter_id": adapter_id,
            "started_at": started_at,
            "status": "RUNNING",
        }

    async def finish_catalog_sync(
        self, sync_run_id: str, *, status: str, **kwargs: Any
    ) -> None:
        self.sync_runs[sync_run_id].update(status=status, **kwargs)

    async def active_catalog_counts(self, _provider: str) -> dict[str, int]:
        return dict(self.counts)

    async def active_catalog(self, _provider: str) -> dict[str, Any] | None:
        return self.active

    async def activate_catalog(
        self, document: CatalogDocument, *, fetched_at: datetime
    ) -> dict[str, object]:
        assert fetched_at.tzinfo is timezone.utc
        self.calls.append(document)
        changed = document.source_sha256 != self.hash
        self.hash = document.source_sha256
        return {
            "changed": changed,
            "version": f"ib:{document.source_sha256[:24]}",
            "item_count": len(document.items),
        }


def _coordinator(
    *,
    redis: FakeRedis | None = None,
    broker: FakeBroker | None = None,
    repository: FakeRepository | None = None,
    min_ratio: float = 0.5,
) -> CatalogCoordinator:
    return CatalogCoordinator(
        settings=ScreenersSettings(
            catalog_sync_enabled=False,
            catalog_min_count_ratio=min_ratio,
            catalog_retry_delay_seconds=0,
        ),
        repository=repository or FakeRepository(),  # type: ignore[arg-type]
        redis=redis or FakeRedis(),
        broker_runner=broker or FakeBroker(),  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_same_xml_checks_catalog_without_creating_new_version() -> None:
    repository = FakeRepository()
    coordinator = _coordinator(repository=repository)

    first = await coordinator.sync()
    second = await coordinator.sync()

    assert first.changed is True
    assert second.changed is False
    assert first.version == second.version
    assert len(repository.calls) == 2


@pytest.mark.asyncio
async def test_retired_catalog_can_be_reactivated_without_reinserting_items() -> None:
    from sqlalchemy import create_engine

    # Both providers enforce the same version uniqueness. SQLite only lacks the row lock.
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        connection.exec_driver_sql("""CREATE TABLE screeners_catalog_versions (
            id INTEGER PRIMARY KEY, provider TEXT, version TEXT, status TEXT, source_hash TEXT,
            fetched_at TEXT, last_checked_at TEXT, activated_at TEXT, error_json TEXT,
            UNIQUE (provider, version))""")
        connection.exec_driver_sql("""CREATE TABLE screeners_catalog_items (
            version_id INTEGER, kind TEXT, item_key TEXT, name TEXT, description TEXT,
            value_type TEXT, operators_json TEXT, enum_values_json TEXT, compatibility_json TEXT,
            search_text TEXT, created_at TEXT, UNIQUE (version_id, kind, item_key))""")
        connection.commit()

        class Session:
            async def execute(self, sql, params):
                return connection.exec_driver_sql(sql.replace("FOR UPDATE", ""), params)

        @asynccontextmanager
        async def sessions():
            with connection.begin():
                yield Session()

        repository = ScreenersRepository(sessions)
        first = parse_ib_scanner_catalog(XML, max_bytes=1_000_000)
        second = replace(first, source_sha256="b" * 64)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        await repository.activate_catalog(first, fetched_at=now)
        await repository.activate_catalog(second, fetched_at=now + timedelta(minutes=1))
        refreshed = await repository.activate_catalog(first, fetched_at=now + timedelta(minutes=2))
        repeated = await repository.activate_catalog(first, fetched_at=now + timedelta(minutes=3))

        saved = connection.exec_driver_sql("""SELECT source_hash, status, fetched_at, last_checked_at
            FROM screeners_catalog_versions ORDER BY id""").all()
        counts = connection.exec_driver_sql("""SELECT COUNT(*) FROM screeners_catalog_items
            GROUP BY version_id ORDER BY version_id""").scalars().all()
        assert refreshed["changed"] is True and repeated["changed"] is False
        assert refreshed["version"] == repeated["version"] == f"ib:{first.source_sha256[:24]}"
        assert [(row.source_hash, row.status) for row in saved] == [
            (first.source_sha256, "ACTIVE"), (second.source_sha256, "RETIRED")]
        assert datetime.fromisoformat(saved[0].fetched_at) == now.replace(tzinfo=None)
        assert datetime.fromisoformat(saved[0].last_checked_at) == (now + timedelta(minutes=3)).replace(tzinfo=None)
        assert counts == [len(first.items), len(second.items)]


@pytest.mark.asyncio
async def test_manual_refresh_idempotency_returns_cached_result() -> None:
    redis = FakeRedis()
    broker = FakeBroker()
    coordinator = _coordinator(redis=redis, broker=broker)

    first = await coordinator.sync(idempotency_key="manual-1")
    second = await coordinator.sync(idempotency_key="manual-1")

    assert asdict(second) == asdict(first)
    assert broker.calls == 1
    cached = redis.values["screeners:catalog:idempotency:manual-1"]
    assert json.loads(cached)["status"] == "ACTIVE"


@pytest.mark.asyncio
async def test_existing_lock_prevents_a_second_instance_fetch() -> None:
    redis = FakeRedis()
    redis.values["screeners:catalog:sync:ib"] = "other-owner"
    broker = FakeBroker()
    result = await _coordinator(redis=redis, broker=broker).sync()

    assert result.status == "SKIPPED_LOCKED"
    assert result.code == "screener_catalog_sync_in_progress"
    assert broker.calls == 0


@pytest.mark.asyncio
async def test_abnormal_item_count_drop_does_not_activate() -> None:
    repository = FakeRepository(
        counts={"discovery_source": 100, "native_field": 100}
    )
    coordinator = _coordinator(repository=repository, min_ratio=0.5)

    with pytest.raises(CatalogError, match="count dropped"):
        await coordinator.sync()

    assert repository.calls == []
    assert coordinator.broker_runner.calls == 1
    assert next(iter(repository.sync_runs.values()))["error_detail"]["attempts"] == 1
    assert next(iter(repository.sync_runs.values()))["status"] == "FAILED"
    assert next(iter(repository.sync_runs.values()))["error_detail"][
        "lastKnownGoodPreserved"
    ] is True


@pytest.mark.asyncio
async def test_startup_immediately_syncs_an_empty_catalog() -> None:
    repository = FakeRepository(active=None)
    broker = FakeBroker()
    result = await _coordinator(repository=repository, broker=broker).sync_on_startup_if_needed()

    assert result is not None
    assert result.status == "ACTIVE"
    assert broker.calls == 1
    assert next(iter(repository.sync_runs.values()))["trigger_type"] == "STARTUP"


@pytest.mark.asyncio
async def test_startup_keeps_fresh_catalog_and_refreshes_old_catalog() -> None:
    now = datetime(2026, 8, 12, 12, 0, tzinfo=timezone.utc)
    fresh_broker = FakeBroker()
    fresh = _coordinator(
        repository=FakeRepository(active={"last_checked_at": now - timedelta(hours=23)}),
        broker=fresh_broker,
    )
    assert await fresh.sync_on_startup_if_needed(now=now) is None
    assert fresh_broker.calls == 0

    old_broker = FakeBroker()
    old = _coordinator(
        repository=FakeRepository(active={"last_checked_at": now - timedelta(hours=25)}),
        broker=old_broker,
    )
    assert await old.sync_on_startup_if_needed(now=now) is not None
    assert old_broker.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_source", ["registration", "connection"])
async def test_cold_catalog_recovers_after_a_committed_broker_change(
    recovery_source: str,
) -> None:
    class Hints:
        def __init__(self):
            self.queue = asyncio.Queue()

        async def open(self):
            return self

        async def wait(self):
            hints = await self.queue.get()
            self.queue.task_done()
            return hints

    class Repository(FakeRepository):
        def __init__(self):
            super().__init__()
            self.failed = asyncio.Event()
            self.recovered = asyncio.Event()
            self.checked_fresh = asyncio.Event()

        async def active_catalog(self, provider):
            active = await super().active_catalog(provider)
            if active is not None:
                self.checked_fresh.set()
            return active

        async def activate_catalog(self, document, *, fetched_at):
            saved = await super().activate_catalog(document, fetched_at=fetched_at)
            self.active = {"last_checked_at": fetched_at}
            return saved

        async def finish_catalog_sync(self, sync_run_id, *, status, **kwargs):
            await super().finish_catalog_sync(sync_run_id, status=status, **kwargs)
            (self.failed if status == "FAILED" else self.recovered).set()

    class Broker(FakeBroker):
        available = False

        async def scanner_parameters(self):
            if not self.available:
                self.calls += 1
                raise BrokerConnectionError(
                    "Broker Runner is starting", details={"status_code": 502}
                )
            return await super().scanner_parameters()

    repository, broker = Repository(), Broker()
    registry, runtime = Hints(), Hints()
    coordinator = CatalogCoordinator(
        settings=ScreenersSettings(catalog_sync_enabled=True, catalog_retry_attempts=1),
        repository=repository,  # type: ignore[arg-type]
        redis=FakeRedis(),
        broker_runner=broker,  # type: ignore[arg-type]
        runtime_signals=runtime,  # type: ignore[arg-type]
        registry_signals=registry,  # type: ignore[arg-type]
    )
    coordinator.start()
    try:
        await asyncio.wait_for(repository.failed.wait(), timeout=1)
        assert broker.calls == 1
        broker.available = True
        registry.queue.put_nowait([("service.registry", "unrelated-service")])
        runtime.queue.put_nowait([("runner.options.journal", "*")])
        await asyncio.wait_for(registry.queue.join(), timeout=1)
        await asyncio.wait_for(runtime.queue.join(), timeout=1)
        assert broker.calls == 1
        if recovery_source == "registration":
            registry.queue.put_nowait(
                [("service.registry", coordinator.settings.broker_runner_service_name)]
            )
        else:
            runtime.queue.put_nowait([("runner.connection", "*")])
        await asyncio.wait_for(repository.recovered.wait(), timeout=1)
        assert broker.calls == 2
        assert len(repository.calls) == 1

        runtime.queue.put_nowait([("runner.connection", "*")])
        await asyncio.wait_for(repository.checked_fresh.wait(), timeout=1)
        assert broker.calls == 2
    finally:
        await coordinator.stop()


def test_daily_schedule_uses_configured_iana_timezone() -> None:
    now = datetime(2026, 8, 11, 6, 0, tzinfo=timezone.utc)  # 02:00 New York
    seconds = _seconds_until_next_sync(
        timezone_name="America/New_York", hour=3, minute=15, now=now
    )
    assert seconds == 75 * 60

    with pytest.raises(ValueError, match="timezone"):
        _seconds_until_next_sync(timezone_name="Mars/Olympus", hour=3, minute=15)
