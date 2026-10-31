from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from algo_trader_broker_sdk.dto import (
    HistoricalBar,
    ScreenerSnapshot,
    ScreenerSymbolRow,
)
from src.screeners.compiler import CompiledScreenerPlan, ScreenerDefinition
from src.screeners.preview import (
    PreviewCoordinator,
    PreviewRequest,
    TransientPreviewRepository,
    _normalize_fields,
)

from .test_compiler import _definition


class MemoryPreviewRepository:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.stages: dict[str, dict[str, dict[str, Any]]] = {}
        self.finished = asyncio.Event()
        self.cached_fields: dict[str, dict[str, Any]] = {}
        self.cache_writes: list[dict[str, Any]] = []

    async def fail_interrupted_previews(self) -> int:
        return 0

    async def create_preview_run(
        self, screener_id: str, *, revision: int, through_stage: str
    ) -> dict[str, Any]:
        run_id = f"preview-{len(self.runs) + 1}"
        self.runs[run_id] = {
            "run_id": run_id,
            "screener_id": screener_id,
            "revision": revision,
            "status": "QUEUED",
            "through_stage": through_stage,
        }
        return dict(self.runs[run_id])

    async def begin_preview_run(self, run_id: str) -> None:
        self.runs[run_id]["status"] = "RUNNING"

    async def finish_preview_run(
        self, run_id: str, *, status: str, counts: dict[str, Any]
    ) -> None:
        self.runs[run_id].update(status=status, counts=counts)
        self.finished.set()

    async def preview_cancel_requested(self, run_id: str) -> bool:
        return self.runs[run_id]["status"] == "CANCELLING"

    async def save_preview_stage(self, run_id: str, **kwargs: Any) -> None:
        self.stages.setdefault(run_id, {})[kwargs["stage_key"]] = kwargs

    async def preview_field_cache(self, **_kwargs):
        return dict(self.cached_fields)

    async def upsert_preview_field_cache(self, **kwargs):
        self.cache_writes.append(kwargs)


class FakeRedis:
    def __init__(self) -> None:
        self.events: list[dict[str, str]] = []

    async def publish(self, channel: str, message: str) -> None:
        self.events.append({"channel": channel, "message": message})


class FakePreviewBroker:
    async def manifest(self):
        return {'capabilities': {'native': {'screener': {'provider': 'ib'}}}}

    def __init__(self) -> None:
        self.discovery_requests: list[Any] = []

    async def stream_discovery(self, request):
        self.discovery_requests.append(request)
        common = ScreenerSymbolRow(
            rank=0,
            symbol="TEST",
            contract_id=101,
            sec_type="STK",
            primary_exchange="NASDAQ",
            currency="USD",
        )
        different = ScreenerSymbolRow(
            rank=1,
            symbol=("ONLY_GAIN" if request.source_key == "TOP_PERC_GAIN" else "ONLY_VOL"),
            contract_id=(102 if request.source_key == "TOP_PERC_GAIN" else 103),
        )

        async def snapshots():
            yield ScreenerSnapshot(
                source_key=request.source_key,
                rows=(common, different),
                received_at=datetime.now(timezone.utc),
            )

        return snapshots()

    async def contract_details(self, contract):
        assert contract["conId"] == 101
        return [
            {
                "contract": {"conId": 101},
                "industry": "Technology",
                "category": "Computers",
                "subcategory": "Software",
            }
        ]

    async def market_snapshot(self, contract, **kwargs):
        assert contract["conId"] == 101
        assert kwargs["generic_tick_list"] == "233"
        return {"bid": 9.9, "ask": 10.1, "last": 10.0, "close": 8.0, "high": 10.0}

    async def historical_bars(self, contract, **kwargs):
        assert contract["conId"] == 101
        assert kwargs == {
            "duration": "35 D",
            "bar_size": "5 mins",
            "what_to_show": "TRADES",
            "use_rth": False,
        }
        start = datetime(2026, 7, 1, 14, 30, tzinfo=timezone.utc)
        return [
            HistoricalBar(
                time=start + timedelta(days=index),
                open=8.0,
                high=10.0,
                low=7.5,
                close=10.0,
                volume=(500.0 if index == 20 else 100.0),
                wap=None,
                count=None,
            )
            for index in range(21)
        ]

    async def news_provider_codes(self):
        return ("BRFG",)

    async def historical_news(self, request):
        assert request.contract_id == 101
        return [object()]


class HangingPreviewBroker(FakePreviewBroker):
    async def stream_discovery(self, request):
        async def snapshots():
            await asyncio.Event().wait()
            if False:  # pragma: no cover - keeps this an async generator
                yield None

        return snapshots()


class SlowFieldPreviewBroker(FakePreviewBroker):
    async def market_snapshot(self, contract, **kwargs):
        if contract["conId"] == 101:
            await asyncio.sleep(2)
        return await super().market_snapshot(contract, **kwargs)


class TimedOutSnapshotPreviewBroker(FakePreviewBroker):
    async def market_snapshot(self, contract, **kwargs):
        await asyncio.sleep(0.05)
        return await super().market_snapshot(contract, **kwargs)


class BlockingFieldPreviewBroker(FakePreviewBroker):
    def __init__(self) -> None:
        super().__init__()
        self.field_started = asyncio.Event()

    async def market_snapshot(self, contract, **kwargs):
        self.field_started.set()
        await asyncio.Event().wait()


class FiniteSnapshotPreviewBroker(FakePreviewBroker):
    def __init__(self) -> None:
        super().__init__()
        self.snapshot_requests: list[Any] = []

    async def discovery_snapshot(self, request, *, timeout_seconds):
        self.snapshot_requests.append((request, timeout_seconds))
        stream = await super().stream_discovery(request)
        return await anext(stream)

    async def stream_discovery(self, request):  # pragma: no cover - must not run
        raise AssertionError("Preview must use the finite scanner snapshot API")


def _plan(definition: ScreenerDefinition) -> CompiledScreenerPlan:
    return CompiledScreenerPlan(
        definitionId=definition.id,
        definitionRevision=definition.revision,
        definitionHash="hash",
        adapterBinding=definition.adapterBinding,
        tasks=[],
        featurePlan=[],
        filters=[item.model_dump(mode="json") for item in definition.filters],
        detector=(definition.detector.model_dump(mode="json") if definition.detector else None),
        runtime=definition.runtime.model_dump(mode="json"),
        actions=definition.actions.model_dump(mode="json"),
        estimatedCost={},
    )


def _bar(at: datetime, *, close: float, volume: float = 100.0) -> HistoricalBar:
    return HistoricalBar(
        time=at,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=volume,
        wap=None,
        count=None,
    )


def test_preview_change_falls_back_to_previous_extended_session_before_market_open() -> None:
    bars = [
        # 20:00 New York belongs to the preceding local trading date even
        # though it is midnight UTC.
        _bar(datetime(2026, 8, 13, 0, 0, tzinfo=timezone.utc), close=10.0),
        _bar(datetime(2026, 8, 14, 0, 0, tzinfo=timezone.utc), close=11.0),
    ]

    fields = _normalize_fields(
        {},
        bars,
        has_news=None,
        now=datetime(2026, 8, 14, 11, 0, tzinfo=timezone.utc),
    )

    assert fields["price"] == 11.0
    assert fields["close"] == 10.0
    assert fields["change_pct"] == pytest.approx(10.0)


def test_preview_change_includes_current_pre_market_bar() -> None:
    bars = [
        _bar(datetime(2026, 8, 13, 0, 0, tzinfo=timezone.utc), close=10.0),
        _bar(datetime(2026, 8, 14, 0, 0, tzinfo=timezone.utc), close=11.0),
        _bar(datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc), close=12.0),
    ]

    fields = _normalize_fields(
        {},
        bars,
        has_news=None,
        now=datetime(2026, 8, 14, 12, 5, tzinfo=timezone.utc),
    )

    assert fields["price"] == 12.0
    assert fields["close"] == 11.0
    assert fields["change_pct"] == pytest.approx((12.0 - 11.0) / 11.0 * 100)


@pytest.mark.asyncio
async def test_preview_runs_primary_scan_then_local_custom_filters_without_actions() -> None:
    repository = MemoryPreviewRepository()
    redis = FakeRedis()
    definition = ScreenerDefinition.model_validate(_definition())
    broker = FakePreviewBroker()
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=redis,
        stage_timeout_seconds=2,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="FILTERS", maxSymbols=10),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)

    run = repository.runs[accepted.runId]
    stages = repository.stages[accepted.runId]
    assert accepted.actionsDisabled is True
    assert run["status"] == "COMPLETED"
    assert set(stages) == {"DISCOVERY"}
    assert len(broker.discovery_requests) == 1
    assert broker.discovery_requests[0].source_key == "TOP_PERC_GAIN"
    assert broker.discovery_requests[0].parameters == {
        "priceAbove": 2,
        "priceBelow": 20,
    }
    assert stages["DISCOVERY"]["output_count"] == 2
    assert stages["DISCOVERY"]["input_payload"]["nativeFilterOptions"] == {
        "priceAbove": 2,
        "priceBelow": 20,
    }
    discovery_top = stages["DISCOVERY"]["output_payload"]["top10"][0]
    assert "sector" not in discovery_top
    assert "industry" not in discovery_top
    assert stages["DISCOVERY"]["output_payload"]["top10"][0]["symbol"] == "TEST"
    assert run["counts"]["enrichmentQueued"] == 2
    assert any("screener.preview.completed" in event["message"] for event in redis.events)
    await coordinator.wait_for_enrichment()
    assert any("screener.preview.enrichment.updated" in event["message"] for event in redis.events)
    updates = [
        json.loads(event["message"])["payload"]
        for event in redis.events
        if "screener.preview.enrichment.updated" in event["message"]
    ]
    assert any(update.get("fields", {}).get("relative_volume") == 5 for update in updates)
    assert repository.cache_writes
    assert repository.cache_writes[0]["expires_at"] - repository.cache_writes[0]["fetched_at"] == timedelta(hours=24)
    await coordinator.stop()


@pytest.mark.asyncio
async def test_transient_preview_remains_queryable_after_completion() -> None:
    repository = TransientPreviewRepository()
    run = await repository.create_preview_run("draft", revision=1, through_stage="FILTERS")
    run_id = str(run["run_id"])
    await repository.begin_preview_run(run_id)
    await repository.save_preview_stage(
        run_id,
        stage_key="FILTERS",
        logical_order=4,
        status="COMPLETED",
        input_count=1,
        output_count=0,
        input_payload={"filters": []},
        output_payload={"count": 0, "evaluatedCount": 1, "top10": []},
        error_payload=None,
        started_at=datetime.now(timezone.utc),
        finished_at=datetime.now(timezone.utc),
        symbols=[{"symbolKey": "TEST", "status": "REJECTED"}],
    )
    await repository.finish_preview_run(run_id, status="COMPLETED", counts={})

    snapshot = await repository.get_preview_run(run_id)
    symbols = await repository.preview_stage_symbols(run_id, "FILTERS", offset=0, limit=10)
    assert snapshot["status"] == "COMPLETED"
    assert snapshot["stages"][0]["output"]["evaluatedCount"] == 1
    assert symbols["items"][0]["status"] == "REJECTED"


@pytest.mark.asyncio
async def test_preview_honors_through_stage() -> None:
    repository = MemoryPreviewRepository()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=FakePreviewBroker(),  # type: ignore[arg-type]
        redis=None,
        stage_timeout_seconds=2,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="DISCOVERY", maxSymbols=10),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)

    assert repository.runs[accepted.runId]["status"] == "COMPLETED"
    assert set(repository.stages[accepted.runId]) == {"DISCOVERY"}
    assert repository.stages[accepted.runId]["DISCOVERY"]["output_payload"]["top10"][0][
        "symbol"
    ] == "TEST"
    await coordinator.stop()


@pytest.mark.asyncio
async def test_preview_uses_finite_scanner_snapshot_instead_of_remote_stream() -> None:
    repository = MemoryPreviewRepository()
    definition = ScreenerDefinition.model_validate(_definition())
    broker = FiniteSnapshotPreviewBroker()
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        stage_timeout_seconds=12,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="FILTERS", maxSymbols=10),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)

    assert repository.runs[accepted.runId]["status"] == "COMPLETED"
    assert len(broker.snapshot_requests) == 1
    assert broker.snapshot_requests[0][1] == 7
    assert repository.stages[accepted.runId]["DISCOVERY"]["output_count"] == 2
    await coordinator.stop()


@pytest.mark.asyncio
async def test_preview_pushes_terminal_timeout_instead_of_running_forever() -> None:
    repository = MemoryPreviewRepository()
    redis = FakeRedis()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=HangingPreviewBroker(),  # type: ignore[arg-type]
        redis=redis,
        stage_timeout_seconds=0.01,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="DISCOVERY", maxSymbols=10),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)
    await coordinator.wait_for_completion(accepted.runId)

    run = repository.runs[accepted.runId]
    assert run["status"] == "FAILED"
    assert run["counts"]["errorCode"] == "screener_preview_stage_timeout"
    assert any("screener.preview.failed" in event["message"] for event in redis.events)
    assert any("timeoutSeconds" in event["message"] for event in redis.events)
    await coordinator.stop()


@pytest.mark.asyncio
async def test_preview_degrades_a_slow_symbol_without_failing_the_whole_run() -> None:
    repository = MemoryPreviewRepository()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=SlowFieldPreviewBroker(),  # type: ignore[arg-type]
        redis=None,
        stage_timeout_seconds=4,
        symbol_concurrency=4,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="FILTERS", maxSymbols=10),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=5)

    run = repository.runs[accepted.runId]
    assert run["status"] == "COMPLETED"
    assert set(repository.stages[accepted.runId]) == {"DISCOVERY"}
    await coordinator.wait_for_enrichment()
    await coordinator.stop()


@pytest.mark.asyncio
async def test_preview_returns_fresh_cached_snapshot_without_enrichment_requests() -> None:
    repository = MemoryPreviewRepository()
    repository.cached_fields = {
        "conid:101": {
            "fields": {"price": 10.0, "sector": "Technology"},
            "fresh": True,
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
        },
        "conid:102": {
            "fields": {"price": 5.0},
            "fresh": True,
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
        },
    }
    definition = ScreenerDefinition.model_validate(_definition())
    broker = FakePreviewBroker()
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        stage_timeout_seconds=2,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="FILTERS", maxSymbols=10),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)

    run = repository.runs[accepted.runId]
    top = repository.stages[accepted.runId]["DISCOVERY"]["output_payload"]["top10"]
    assert run["counts"]["enrichmentQueued"] == 0
    assert top[0]["price"] == 10.0
    assert top[0]["sector"] == "Technology"
    await coordinator.wait_for_enrichment()
    assert repository.cache_writes == []
    await coordinator.stop()


@pytest.mark.asyncio
async def test_preview_publishes_secondary_rank_after_required_fields_are_ready() -> None:
    repository = MemoryPreviewRepository()
    repository.cached_fields = {
        "conid:101": {
            "fields": {"volume": 100.0},
            "status": "READY",
            "fresh": True,
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
        },
        "conid:102": {
            "fields": {"volume": 900.0},
            "status": "READY",
            "fresh": True,
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
        },
    }
    payload = _definition()
    payload["fields"].append({"key": "volume"})
    payload["secondarySort"] = {"fieldKey": "volume", "direction": "DESC"}
    definition = ScreenerDefinition.model_validate(payload)
    redis = FakeRedis()
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=FakePreviewBroker(),  # type: ignore[arg-type]
        redis=redis,
        stage_timeout_seconds=2,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="FILTERS", maxSymbols=2),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)
    await coordinator.wait_for_enrichment(accepted.runId)

    message = next(
        json.loads(event["message"])
        for event in redis.events
        if "screener.preview.secondary-sort.updated" in event["message"]
    )
    assert [item["symbol"] for item in message["payload"]["top10"]] == [
        "ONLY_GAIN",
        "TEST",
    ]
    assert [item["primaryRank"] for item in message["payload"]["top10"]] == [1, 0]
    await coordinator.stop()


@pytest.mark.asyncio
async def test_preview_caches_each_successful_enrichment_stage_after_snapshot_timeout() -> None:
    repository = MemoryPreviewRepository()
    redis = FakeRedis()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=TimedOutSnapshotPreviewBroker(),  # type: ignore[arg-type]
        redis=redis,
        stage_timeout_seconds=2,
        field_timeout_seconds=0.01,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="FILTERS", maxSymbols=1),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)
    await coordinator.wait_for_enrichment()

    assert repository.runs[accepted.runId]["status"] == "COMPLETED"
    assert any(write["fields"].get("sector") == "Technology" for write in repository.cache_writes)
    assert any("sessionCumVolume" in write["fields"] for write in repository.cache_writes)
    assert repository.cache_writes[-1]["status"] == "PARTIAL"
    assert repository.cache_writes[-1]["error"]["stages"]["MARKET_SNAPSHOT"]["code"] == "screener_preview_symbol_timeout"
    assert any(
        '"enrichmentStage":"CONTRACT_DETAILS"' in event["message"]
        for event in redis.events
    )
    enrichment_messages = [event["message"] for event in redis.events]
    history_index = next(
        index
        for index, message in enumerate(enrichment_messages)
        if '"enrichmentStage":"HISTORICAL_BARS"' in message
    )
    snapshot_index = next(
        index
        for index, message in enumerate(enrichment_messages)
        if '"enrichmentStage":"MARKET_SNAPSHOT"' in message
    )
    assert history_index < snapshot_index
    await coordinator.stop()


@pytest.mark.asyncio
async def test_preview_refreshes_partial_cache_even_before_24_hour_expiry() -> None:
    repository = MemoryPreviewRepository()
    repository.cached_fields = {
        "conid:101": {
            "fields": {"sector": "Technology"},
            "status": "PARTIAL",
            "fresh": True,
            "fetchedAt": "2026-08-13T00:00:00+00:00",
        }
    }
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=FakePreviewBroker(),  # type: ignore[arg-type]
        redis=None,
        stage_timeout_seconds=2,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="FILTERS", maxSymbols=1),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)

    assert repository.runs[accepted.runId]["counts"]["enrichmentQueued"] == 1
    await coordinator.wait_for_enrichment()
    assert repository.cache_writes
    await coordinator.stop()


@pytest.mark.asyncio
async def test_preview_cancels_only_the_hidden_runs_enrichment_tasks() -> None:
    repository = MemoryPreviewRepository()
    redis = FakeRedis()
    broker = BlockingFieldPreviewBroker()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = PreviewCoordinator(
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=redis,
        stage_timeout_seconds=2,
        field_timeout_seconds=60,
    )

    accepted = await coordinator.submit(
        definition=definition,
        plan=_plan(definition),
        request=PreviewRequest(throughStage="FILTERS", maxSymbols=1),
    )
    await asyncio.wait_for(repository.finished.wait(), timeout=2)
    await asyncio.wait_for(broker.field_started.wait(), timeout=2)
    writes_before_cancel = len(repository.cache_writes)

    result = await coordinator.cancel(accepted.runId)

    assert result["previewCancelled"] is False
    assert result["enrichmentTasksCancelled"] == 1
    assert len(repository.cache_writes) == writes_before_cancel
    assert any(
        "screener.preview.enrichment.cancelled" in event["message"]
        for event in redis.events
    )
    await coordinator.stop()
