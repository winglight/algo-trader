from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from algo_trader_broker_sdk.dto import (
    HistoricalBar,
    ScreenerSnapshot,
    ScreenerSymbolRow,
)
from src.screeners.compiler import CompiledScreenerPlan, ScreenerDefinition
from src.screeners.preview import PreviewCoordinator, PreviewRequest, TransientPreviewRepository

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


def _plan(definition: ScreenerDefinition) -> CompiledScreenerPlan:
    return CompiledScreenerPlan(
        definitionId=definition.id,
        definitionRevision=definition.revision,
        definitionHash="hash",
        adapterBinding=definition.adapterBinding,
        tasks=[],
        featurePlan=[],
        filters=[item.model_dump(mode="json") for item in definition.filters],
        detector=definition.detector.model_dump(mode="json"),
        runtime=definition.runtime.model_dump(mode="json"),
        actions=definition.actions.model_dump(mode="json"),
        estimatedCost={},
    )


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
async def test_preview_returns_24_hour_cached_fields_without_enrichment_requests() -> None:
    repository = MemoryPreviewRepository()
    repository.cached_fields = {
        "conid:101": {
            "fields": {"price": 10.0, "sector": "Technology"},
            "fresh": True,
            "fetchedAt": "2026-08-13T00:00:00+00:00",
        },
        "conid:102": {
            "fields": {"price": 5.0},
            "fresh": True,
            "fetchedAt": "2026-08-13T00:00:00+00:00",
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
