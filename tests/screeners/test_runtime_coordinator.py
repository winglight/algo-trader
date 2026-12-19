from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import httpx

from algo_trader_broker_sdk.dto import (
    HistoricalBar,
    RealTimePrice,
    ScreenerSnapshot,
    ScreenerSymbolRow,
)
from src.screeners.compiler import CompiledScreenerPlan, ScreenerDefinition
from src.screeners.runtime_coordinator import RuntimeCoordinator, _Worker, _ranked_unique_rows
from src.screeners.settings import ScreenersSettings

from .test_compiler import _definition


def test_runtime_deduplicates_best_rank_before_result_limit() -> None:
    rows = (
        ScreenerSymbolRow(rank=3, symbol="AAA", contract_id=101),
        ScreenerSymbolRow(rank=1, symbol="AAA", contract_id=101),
        ScreenerSymbolRow(rank=2, symbol="BBB", contract_id=102),
    )
    selected = _ranked_unique_rows(rows, max_rows=2)
    assert [(row["symbolKey"], row["rank"]) for row in selected] == [
        ("conid:101", 1),
        ("conid:102", 2),
    ]


@pytest.mark.asyncio
async def test_duplicate_scan_contract_creates_one_result_and_keeps_running() -> None:
    class DuplicateBroker(FakeRuntimeBroker):
        async def stream_discovery(self, request):
            async def stream():
                yield ScreenerSnapshot(
                    source_key=request.source_key,
                    rows=(
                        ScreenerSymbolRow(rank=2, symbol="TEST", contract_id=101),
                        ScreenerSymbolRow(rank=1, symbol="TEST", contract_id=101),
                    ),
                    received_at=datetime(2026, 8, 11, 14, 0, tzinfo=timezone.utc),
                )
                await asyncio.Event().wait()

            return stream()

    repository = MemoryRuntimeRepository()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=DuplicateBroker(),  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )
    await coordinator.start(definition=definition, plan=_plan(definition))
    try:
        for _ in range(100):
            if any(trace["stage_key"] == "RESULTS" for trace in repository.traces):
                break
            await asyncio.sleep(0.01)
        results = [trace for trace in repository.traces if trace["stage_key"] == "RESULTS"]
        assert {trace["symbol_key"] for trace in results} == {"conid:101"}
        assert results[0]["input_payload"]["rank"] == 1
        assert repository.state == "RUNNING"
        assert not coordinator._retry_jobs
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()


@pytest.mark.asyncio
async def test_failed_cycle_waits_for_real_source_before_restarting(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.screeners import runtime_coordinator as runtime_module

    original = runtime_module._ranked_unique_rows
    failed = False

    def fail_once(rows, *, max_rows):
        nonlocal failed
        if not failed:
            failed = True
            raise ValueError("bad_scan_cycle")
        return original(rows, max_rows=max_rows)

    monkeypatch.setattr(runtime_module, "_ranked_unique_rows", fail_once)

    class FailureRepository(MemoryRuntimeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.degraded = asyncio.Event()

        async def transition_runtime(self, screener_id: str, **kwargs: Any) -> dict[str, Any]:
            result = await super().transition_runtime(screener_id, **kwargs)
            if kwargs["state"] == "DEGRADED":
                self.degraded.set()
            return result

    repository = FailureRepository()
    broker = FakeRuntimeBroker()
    redis = MemoryRedis()
    definition = ScreenerDefinition.model_validate(_definition())
    definition.runtime.scanIntervalSeconds = 1
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=redis,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )
    await coordinator.start(definition=definition, plan=_plan(definition))
    try:
        await asyncio.wait_for(repository.degraded.wait(), timeout=2)
        for _ in range(100):
            if definition.id in coordinator._retry_jobs:
                break
            await asyncio.sleep(0.005)
        assert repository.state == "DEGRADED"
        assert repository.enabled
        assert definition.id not in coordinator._workers
        assert definition.id in coordinator._retry_jobs
        assert any(trace["status"] == "ERROR" for trace in repository.traces)
        assert any("screener.runtime.failed" in payload for _, payload in redis.events)
        assert any(
            channel == "screeners.notification.request"
            and "bad_scan_cycle" in payload
            for channel, payload in redis.events
        )

        for _ in range(20):
            await asyncio.sleep(0)
        assert broker.discovery_calls.get("TOP_PERC_GAIN", 0) == 1
        coordinator.notify_source_change()
        for _ in range(300):
            if broker.discovery_calls.get("TOP_PERC_GAIN", 0) >= 2:
                break
            await asyncio.sleep(0.005)
        assert broker.discovery_calls["TOP_PERC_GAIN"] >= 2
        assert repository.state == "RUNNING"
        assert any(trace["stage_key"] == "RESULTS" for trace in repository.traces)
        failed_cycle_ids = {
            trace["input_payload"]["cycleId"]
            for trace in repository.traces
            if trace["status"] == "ERROR" and "cycleId" in trace["input_payload"]
        }
        result_cycle_ids = {
            trace["input_payload"]["cycleId"]
            for trace in repository.traces
            if trace["stage_key"] == "RESULTS"
        }
        assert failed_cycle_ids.isdisjoint(result_cycle_ids)
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()


class MemoryRuntimeRepository:
    def __init__(self) -> None:
        self.state = "STOPPED"
        self.enabled = False
        self.summary: dict[str, Any] = {}
        self.transitions: list[str] = []
        self.traces: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.event_created = asyncio.Event()
        self.finished_runs: list[str] = []
        self.recovery_records: list[dict[str, Any]] = []

    async def prepare_runtime(self, screener_id: str, **kwargs: Any) -> dict[str, Any]:
        assert screener_id == "small-cap-hod"
        assert kwargs["max_active_definitions"] == 3
        if self.state in {"PREPARING", "RUNNING", "PAUSED"}:
            raise RuntimeError("screener_runtime_already_active")
        self.state = "PREPARING"
        self.enabled = True
        return await self.runtime_state(screener_id)

    async def transition_runtime(
        self,
        screener_id: str,
        *,
        expected_states: frozenset[str],
        state: str,
        summary: dict[str, Any],
        enabled: bool | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        assert screener_id == "small-cap-hod"
        if self.state not in expected_states:
            raise RuntimeError("screener_runtime_state_conflict")
        self.state = state
        self.transitions.append(state)
        self.summary = dict(summary)
        if enabled is not None:
            self.enabled = enabled
        return await self.runtime_state(screener_id)

    async def runtime_state(self, screener_id: str) -> dict[str, Any]:
        return {
            "screener_id": screener_id,
            "state": self.state,
            "enabled": self.enabled,
            "summary": self.summary,
        }

    async def create_session_run(
        self, screener_id: str, *, revision: int, session_date
    ) -> dict[str, Any]:
        return {"run_id": f"session-{screener_id}-{revision}-{session_date.isoformat()}"}

    async def finish_session_run(self, run_id: str, *, status: str, counts: dict[str, Any]) -> None:
        self.finished_runs.append(f"{run_id}:{status}")

    async def append_recommendations(self, _run_id: str, observations) -> None:
        self.traces.extend({
            "stage_key": "RESULTS", "symbol_key": row.symbol_key, "status": row.status,
            "input_payload": row.input_payload, "output_payload": row.output_payload,
        } for row in observations)

    async def create_screener_event(self, _screener_id: str, **kwargs: Any) -> bool:
        if any(item["event_id"] == kwargs["event_id"] for item in self.events):
            return False
        self.events.append(dict(kwargs))
        self.event_created.set()
        return True

    async def recoverable_runtimes(self) -> list[dict[str, Any]]:
        return list(self.recovery_records)


@pytest.fixture(autouse=True)
def observe_transient_diagnostics(monkeypatch):
    publish = _Worker._trace

    async def capture(worker, stage_key, **details):
        worker.repository.traces.append({"stage_key": stage_key, **details})
        await publish(worker, stage_key, **details)

    monkeypatch.setattr(_Worker, "_trace", capture)


class MemoryRedis:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def publish(self, channel: str, message: str) -> None:
        self.events.append((channel, message))


class FakeRuntimeBroker:
    def __init__(self) -> None:
        self.discovery_calls: dict[str, int] = {}
        self.discovery_requests: list[Any] = []
        self.discovery_failure_once: set[str] = set()
        self.closed_streams = 0
        self.contract_details_requests = 0
        self.snapshot_requests: list[dict[str, Any]] = []
        self.adapter_id = "ibkr_paper"
        self.snapshot_error: BaseException | None = None
        self.news_error: BaseException | None = None

    async def manifest(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "environment": "PAPER",
            "capabilities": {"native": {"screener": {"provider": "ib"}}},
        }

    async def stream_discovery(self, request):
        self.discovery_requests.append(request)
        source = request.source_key
        self.discovery_calls[source] = self.discovery_calls.get(source, 0) + 1
        call = self.discovery_calls[source]

        async def stream():
            try:
                if source in self.discovery_failure_once and call == 1:
                    raise ConnectionError("screener_stream_sequence_gap")
                yield ScreenerSnapshot(
                    source_key=source,
                    rows=(
                        ScreenerSymbolRow(
                            rank=0,
                            symbol="TEST",
                            contract_id=101,
                            sec_type="STK",
                            primary_exchange="NASDAQ",
                            currency="USD",
                        ),
                    ),
                    received_at=datetime(2026, 8, 11, 14, 0, tzinfo=timezone.utc),
                )
                await asyncio.Event().wait()
            finally:
                self.closed_streams += 1

        return stream()

    async def market_snapshot(self, contract, **_kwargs):
        assert contract["conId"] == 101
        self.snapshot_requests.append(dict(contract))
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return {
            "bid": 9.99,
            "ask": 10.01,
            "last": 10.0,
            "close": 8.0,
            "high": 10.0,
            "volume": 600.0,
        }

    async def contract_details(self, contract):
        self.contract_details_requests += 1
        assert contract["conId"] == 101
        return [
            {
                "contract": {"conId": 101},
                "industry": "Technology",
                "category": "Computers",
                "subcategory": "Software",
            }
        ]

    async def historical_bars(self, contract, **_kwargs):
        assert contract["conId"] == 101
        start = datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc)
        return [
            HistoricalBar(
                time=start + timedelta(days=index),
                open=8.0,
                high=10.0,
                low=7.5,
                close=9.0,
                volume=600.0 if index == 20 else 100.0,
                wap=None,
                count=None,
            )
            for index in range(21)
        ]

    async def news_provider_codes(self):
        if self.news_error is not None:
            raise self.news_error
        return ("BRFG",)

    async def historical_news(self, _request):
        return [object()]

    async def stream_realtime_price(self, contract):
        assert contract["conId"] == 101

        async def prices():
            try:
                yield RealTimePrice(
                    symbol="TEST",
                    bid=10.0,
                    ask=10.02,
                    last=10.01,
                    last_size=100,
                    close=8.0,
                    high=10.01,
                    low=9.0,
                    volume=600.0,
                    timestamp=datetime(2026, 8, 11, 14, 0, 1, tzinfo=timezone.utc),
                )
                await asyncio.Event().wait()
            finally:
                self.closed_streams += 1

        return prices()


class FullSnapshotRuntimeBroker(FakeRuntimeBroker):
    async def stream_discovery(self, request):
        self.discovery_requests.append(request)
        self.discovery_calls[request.source_key] = 1

        async def stream():
            try:
                yield ScreenerSnapshot(
                    source_key=request.source_key,
                    rows=tuple(
                        ScreenerSymbolRow(
                            rank=index,
                            symbol=f"TEST{index + 1}",
                            contract_id=101 + index,
                            sec_type="STK",
                            primary_exchange="NASDAQ",
                            currency="USD",
                        )
                        for index in range(5)
                    ),
                    received_at=datetime(2026, 8, 11, 14, 0, tzinfo=timezone.utc),
                )
                await asyncio.Event().wait()
            finally:
                self.closed_streams += 1

        return stream()


class SecondarySortRuntimeBroker(FullSnapshotRuntimeBroker):
    volumes = {101: 100.0, 102: 900.0, 103: 500.0}

    async def market_snapshot(self, contract, **_kwargs):
        contract_id = int(contract["conId"])
        return {
            "last": 10.0,
            "close": 9.0,
            "high": 10.0,
            "volume": self.volumes[contract_id],
        }

    async def historical_bars(self, contract, **_kwargs):
        contract_id = int(contract["conId"])
        start = datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc)
        return [
            HistoricalBar(
                time=start + timedelta(days=index),
                open=9.0,
                high=10.0,
                low=8.5,
                close=9.5,
                volume=self.volumes[contract_id],
                wap=None,
                count=None,
            )
            for index in range(2)
        ]

    async def stream_realtime_price(self, contract):
        contract_id = int(contract["conId"])

        async def prices():
            yield RealTimePrice(
                symbol=str(contract.get("symbol") or "TEST"),
                bid=9.99,
                ask=10.01,
                last=10.0,
                last_size=100,
                close=9.0,
                high=10.0,
                low=9.0,
                volume=self.volumes[contract_id],
                timestamp=datetime(2026, 8, 11, 14, 0, 1, tzinfo=timezone.utc),
            )
            await asyncio.Event().wait()

        return prices()


class BlockingSecondarySortRuntimeBroker(SecondarySortRuntimeBroker):
    async def market_snapshot(self, contract, **_kwargs):
        await asyncio.Event().wait()
        return await super().market_snapshot(contract, **_kwargs)


class EndingPriceRuntimeBroker(FakeRuntimeBroker):
    async def stream_realtime_price(self, contract):
        assert contract["conId"] == 101

        async def prices():
            if False:
                yield

        return prices()


def _plan(definition: ScreenerDefinition) -> CompiledScreenerPlan:
    return CompiledScreenerPlan(
        definitionId=definition.id,
        definitionRevision=definition.revision,
        definitionHash="runtime-test",
        adapterBinding=definition.adapterBinding,
        tasks=[],
        featurePlan=[],
        filters=[item.model_dump(mode="json") for item in definition.filters],
        detector=(definition.detector.model_dump(mode="json") if definition.detector else None),
        runtime=definition.runtime.model_dump(mode="json"),
        actions=definition.actions.model_dump(mode="json"),
        estimatedCost={},
    )


def _settings() -> ScreenersSettings:
    return replace(
        ScreenersSettings(),
        runtime_session_check_interval_seconds=0.01,
        runtime_heartbeat_interval_seconds=0.01,
        runtime_adapter_check_interval_seconds=0.02,
        runtime_reconnect_initial_seconds=0.001,
        runtime_reconnect_max_seconds=0.01,
        runtime_detach_delay_seconds=0,
    )


@pytest.mark.asyncio
async def test_runtime_runs_full_pipeline_emits_hod_and_closes_streams() -> None:
    repository = MemoryRuntimeRepository()
    broker = FakeRuntimeBroker()
    redis = MemoryRedis()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=redis,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    accepted = await coordinator.start(definition=definition, plan=_plan(definition))
    assert accepted.state == "PREPARING"
    await asyncio.wait_for(repository.event_created.wait(), timeout=2)

    assert repository.state == "RUNNING"
    assert repository.events[0]["event_type"] == "NEW_HIGH_OF_DAY"
    assert coordinator._workers[definition.id].membership.candidates["conid:101"].result_status == "WATCHING"
    assert coordinator._workers[definition.id].membership.candidates["conid:101"].fields["sector"] == "Technology"
    assert broker.contract_details_requests == 1
    assert broker.snapshot_requests == [{
        "conId": 101,
        "symbol": "TEST",
        "secType": "STK",
        "exchange": "SMART",
        "primaryExchange": "NASDAQ",
        "currency": "USD",
    }]
    assert "fields" not in repository.events[0]["payload"]
    assert len(broker.discovery_requests) == 1
    assert broker.discovery_requests[0].source_key == "TOP_PERC_GAIN"
    assert broker.discovery_requests[0].parameters == {
        "priceAbove": 2,
        "priceBelow": 20,
    }
    assert {trace["stage_key"] for trace in repository.traces} >= {
        "DISCOVERY",
        "RESULTS",
        "FIELDS",
        "EVENT",
    }
    discovery_trace = next(
        trace
        for trace in repository.traces
        if trace["stage_key"] == "DISCOVERY" and trace["status"] == "PASS"
    )
    assert discovery_trace["input_payload"]["primaryScanCode"] == "TOP_PERC_GAIN"
    assert discovery_trace["input_payload"]["nativeFilterOptions"] == {
        "priceAbove": 2,
        "priceBelow": 20,
    }
    result_trace = next(
        trace
        for trace in repository.traces
        if trace["stage_key"] == "RESULTS" and trace["status"] == "WATCHING"
    )
    assert result_trace["input_payload"]["rank"] == 1
    assert result_trace["output_payload"]["symbol"] == "TEST"
    assert set(result_trace["output_payload"]["fields"]) <= {"reportInstrumentSpec"}
    assert coordinator._workers[definition.id].membership.candidates["conid:101"].fields["subIndustry"] == "Software"
    assert any(channel.endswith(":events") for channel, _message in redis.events)

    paused = await coordinator.pause(definition.id)
    assert paused.state == "PAUSED"
    resumed = await coordinator.resume(definition.id)
    assert resumed.state in {"PREPARING", "RUNNING"}
    stopped = await coordinator.stop(definition.id)
    assert stopped.state == "STOPPED"
    assert stopped.enabled is False
    assert broker.closed_streams >= 3
    await coordinator.close()


@pytest.mark.asyncio
async def test_supplemental_snapshot_failure_keeps_candidate_streaming() -> None:
    repository = MemoryRuntimeRepository()
    broker = FakeRuntimeBroker()
    request = httpx.Request("POST", "http://broker-runner:8101/broker/market/snapshot")
    broker.snapshot_error = httpx.ReadTimeout("snapshot timed out", request=request)
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _attempt in range(100):
        if any(trace["stage_key"] == "FIELDS" for trace in repository.traces):
            break
        await asyncio.sleep(0.01)

    assert repository.state == "RUNNING"
    assert coordinator._workers[definition.id].membership.candidates["conid:101"].result_status == "WATCHING"
    result = next(trace for trace in reversed(repository.traces) if trace["stage_key"] == "RESULTS")
    assert result["status"] == "WATCHING"
    fields_trace = next(trace for trace in repository.traces if trace["stage_key"] == "FIELDS")
    assert fields_trace["status"] == "PASS"
    assert "last" not in fields_trace["output_payload"]["snapshotFields"]
    assert "bid" not in fields_trace["output_payload"]["snapshotFields"]
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_candidate_field_stream_retries_three_times_then_stays_partial() -> None:
    repository = MemoryRuntimeRepository()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=EndingPriceRuntimeBroker(),  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _attempt in range(200):
        if repository.summary.get("lastCycleResult", {}).get("symbols", [{}])[0].get("status") == "PARTIAL_DATA":
            break
        await asyncio.sleep(0.01)

    watch_traces = [trace for trace in repository.traces if trace["stage_key"] == "WATCH"]
    assert len(watch_traces) == 3
    assert [trace["input_payload"]["attempt"] for trace in watch_traces] == [1, 2, 3]
    assert watch_traces[-1]["reason_code"] == "screener_runtime_field_retry_exhausted"
    assert coordinator._workers[definition.id].membership.candidates["conid:101"].result_status == "PARTIAL_DATA"
    assert repository.summary["lastCycleResult"]["symbols"][0]["status"] == "PARTIAL_DATA"
    assert not any(trace["status"] == "ERROR" for trace in watch_traces)
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_news_failure_preserves_candidate_quote_and_history_fields() -> None:
    repository = MemoryRuntimeRepository()
    broker = FakeRuntimeBroker()
    broker.news_error = TimeoutError("news providers timed out")
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _attempt in range(100):
        if repository.summary.get("lastCycleResult", {}).get("symbols", [{}])[0].get("status") == "WATCHING":
            break
        await asyncio.sleep(0.01)

    fields = coordinator._workers[definition.id].membership.candidates["conid:101"].fields
    assert fields["price"] is not None
    assert fields["bid"] is not None
    assert fields["ask"] is not None
    assert fields["volume"] == 600.0
    assert "has_news" not in fields
    fields_trace = next(trace for trace in repository.traces if trace["stage_key"] == "FIELDS")
    assert fields_trace["status"] == "PASS"
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_runtime_requires_actual_snapshot_change_for_next_cycle() -> None:
    repository = MemoryRuntimeRepository()
    broker = FakeRuntimeBroker()
    definition = ScreenerDefinition.model_validate(_definition())
    current = [datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc)]
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: current[0],
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    await asyncio.wait_for(repository.event_created.wait(), timeout=2)
    current[0] += timedelta(seconds=definition.runtime.scanIntervalSeconds)
    for _ in range(30):
        await asyncio.sleep(0)
    original_cycles = {trace["input_payload"].get("cycleId") for trace in repository.traces
                       if trace["stage_key"] == "RESULTS"}
    assert len(original_cycles) == 1
    from src.screeners.runtime_coordinator import _DiscoveryMessage
    worker = coordinator._workers[definition.id]
    source_id = definition.discoverySources[0].id
    original = worker.latest_snapshots[source_id].snapshot
    assert original is not None
    await coordinator.discovery_queue(definition.id).put(_DiscoveryMessage(
        kind='snapshot', source_id=source_id, snapshot=replace(original, received_at=current[0])))
    assert original.received_at == datetime(2026, 8, 11, 14, 0, tzinfo=timezone.utc)
    for _attempt in range(100):
        cycle_ids = {
            trace["input_payload"].get("cycleId")
            for trace in repository.traces
            if trace["stage_key"] == "RESULTS"
        }
        if len(cycle_ids) >= 2:
            break
        await asyncio.sleep(0.01)

    assert len(cycle_ids) == 2
    assert broker.discovery_calls["TOP_PERC_GAIN"] == 1
    latest_cycle_id = max(str(cycle_id) for cycle_id in cycle_ids if cycle_id)
    latest_results = [
        trace
        for trace in repository.traces
        if trace["stage_key"] == "RESULTS"
        and trace["input_payload"].get("cycleId") == latest_cycle_id
    ]
    assert latest_results
    assert latest_results[-1]["status"] == "WATCHING"
    first_cycle_id = min(str(cycle_id) for cycle_id in cycle_ids if cycle_id)
    first_result = next(
        trace
        for trace in repository.traces
        if trace["stage_key"] == "RESULTS"
        and trace["input_payload"].get("cycleId") == first_cycle_id
        and trace["status"] == "WATCHING"
    )
    assert first_result["output_payload"]["fields"] is not latest_results[-1]["output_payload"]["fields"]
    assert "price" not in first_result["output_payload"]["fields"]
    assert "price" not in latest_results[-1]["output_payload"]["fields"]
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_runtime_persists_only_the_configured_shortlist() -> None:
    repository = MemoryRuntimeRepository()
    broker = FullSnapshotRuntimeBroker()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _attempt in range(100):
        cycle_results = [trace for trace in repository.traces if trace["stage_key"] == "RESULTS"]
        if len({row["symbol_key"] for row in cycle_results}) >= definition.runtime.resultLimit:
            break
        await asyncio.sleep(0.01)

    first_cycle = {}
    for result in cycle_results:
        first_cycle.setdefault(result["symbol_key"], result)
    assert len(first_cycle) == definition.runtime.resultLimit
    assert (
        sum(bool(result["input_payload"]["summaryVisible"]) for result in first_cycle.values())
        == definition.runtime.resultLimit
    )
    assert len(repository.summary["lastCycleResult"]["symbols"]) == 3
    assert all(
        "status" in item and "fields" in item
        for item in repository.summary["lastCycleResult"]["symbols"]
    )
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_runtime_limits_primary_rows_then_applies_secondary_sort_after_fields() -> None:
    repository = MemoryRuntimeRepository()
    broker = SecondarySortRuntimeBroker()
    payload = _definition()
    payload["discoverySources"][0]["maxRows"] = 3
    payload["fields"] = [
        {"key": "price"},
        {"key": "volume"},
        {"key": "high_of_day"},
    ]
    payload["customFields"] = []
    payload["filters"] = []
    payload["secondarySort"] = {"fieldKey": "volume", "direction": "DESC"}
    definition = ScreenerDefinition.model_validate(payload)
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _attempt in range(200):
        if (coordinator.latest_cycle(definition.id) or {}).get("status") == "SUCCESS":
            break
        await asyncio.sleep(0.01)

    cycle_results = [
        trace for trace in repository.traces if trace["stage_key"] == "RESULTS"
    ]
    assert len(cycle_results) == 6
    assert sum(item["status"] == "PENDING_FIELDS" for item in cycle_results) == 3
    latest_by_symbol = {
        item["symbol_key"]: item
        for item in cycle_results
    }
    ordered = sorted(
        latest_by_symbol.values(), key=lambda item: item["input_payload"]["rank"]
    )
    assert [item["output_payload"]["symbol"] for item in ordered] == [
        "TEST2",
        "TEST3",
        "TEST1",
    ]
    assert [item["primaryRank"] for item in coordinator.latest_cycle(definition.id)["symbols"]] == [2, 3, 1]
    assert coordinator.latest_cycle(definition.id)["secondarySort"] == {
        "fieldKey": "volume",
        "direction": "DESC",
    }
    assert len(coordinator._workers[definition.id].membership.candidates) == 3
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_session_close_finalizes_secondary_sort_when_enrichment_is_incomplete() -> None:
    repository = MemoryRuntimeRepository()
    payload = _definition()
    payload["discoverySources"][0]["maxRows"] = 3
    payload["fields"] = [
        {"key": "price"},
        {"key": "volume"},
        {"key": "high_of_day"},
    ]
    payload["customFields"] = []
    payload["filters"] = []
    payload["secondarySort"] = {"fieldKey": "volume", "direction": "DESC"}
    definition = ScreenerDefinition.model_validate(payload)
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=BlockingSecondarySortRuntimeBroker(),  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _attempt in range(100):
        initial = [trace for trace in repository.traces if trace["stage_key"] == "RESULTS"]
        if len(initial) == 3:
            break
        await asyncio.sleep(0.01)

    await coordinator.stop(definition.id)

    cycle_results = [trace for trace in repository.traces if trace["stage_key"] == "RESULTS"]
    latest_by_symbol = {item["symbol_key"]: item for item in cycle_results}
    assert len(latest_by_symbol) == 3
    assert {item["status"] for item in latest_by_symbol.values()} == {"PENDING_FIELDS"}
    assert len(cycle_results) == 3
    assert all("error_payload" not in item for item in latest_by_symbol.values())
    await coordinator.close()


@pytest.mark.asyncio
async def test_runtime_without_optional_hod_keeps_results_without_detector_events() -> None:
    repository = MemoryRuntimeRepository()
    payload = _definition()
    payload["detector"] = None
    payload["customFields"] = []
    payload["filters"] = []
    definition = ScreenerDefinition.model_validate(payload)
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=FakeRuntimeBroker(),  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _attempt in range(100):
        if any(trace["stage_key"] == "RESULTS" for trace in repository.traces):
            break
        await asyncio.sleep(0.01)

    assert any(trace["stage_key"] == "RESULTS" for trace in repository.traces)
    assert not any(trace["stage_key"] in {"DETECT", "EVENT"} for trace in repository.traces)
    assert repository.events == []
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_stop_clears_persisted_error_when_worker_is_gone() -> None:
    repository = MemoryRuntimeRepository()
    repository.state = "ERROR"
    repository.enabled = True
    repository.summary = {"reason": "process_restart_recovery_failed"}
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=FakeRuntimeBroker(),  # type: ignore[arg-type]
        redis=None,
    )

    stopped = await coordinator.stop("small-cap-hod")

    assert stopped.state == "STOPPED"
    assert stopped.enabled is False
    assert repository.summary["reason"] == "manual_stop"


@pytest.mark.asyncio
async def test_runtime_reconnects_discovery_gap_and_process_restart() -> None:
    repository = MemoryRuntimeRepository()
    broker = FakeRuntimeBroker()
    broker.discovery_failure_once.add("TOP_PERC_GAIN")
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    await asyncio.wait_for(repository.event_created.wait(), timeout=2)
    assert "DEGRADED" in repository.transitions
    assert "RECOVERING" in repository.transitions
    assert repository.state == "RUNNING"
    await coordinator.close()
    assert repository.state == "RECOVERING"

    repository.recovery_records = [
        {
            "screener_id": definition.id,
            "revision": 1,
            "state": "RECOVERING",
            "session_date": None,
            "summary": {},
            "streamHandles": {},
        }
    ]
    recovered = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )

    async def load(_screener_id: str):
        return definition, _plan(definition)

    result = await recovered.recover(definition_loader=load)
    assert result == {"recovered": 1, "failed": 0}
    await asyncio.sleep(0.05)
    assert repository.state in {"RUNNING", "DEGRADED", "RECOVERING"}
    await recovered.stop(definition.id)
    await recovered.close()


@pytest.mark.asyncio
async def test_runtime_uses_current_data_source_without_mutating_legacy_binding() -> None:
    repository = MemoryRuntimeRepository()
    broker = FakeRuntimeBroker()
    broker.adapter_id = "ccxt_crypto"
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _ in range(100):
        if repository.state == "RUNNING":
            break
        await asyncio.sleep(0.01)
    assert repository.state == "RUNNING"
    assert definition.adapterBinding.adapterId == "ibkr_paper"
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_scheduled_pause_is_not_treated_as_manual_pause() -> None:
    repository = MemoryRuntimeRepository()
    broker = FakeRuntimeBroker()
    definition = ScreenerDefinition.model_validate(_definition())
    coordinator = RuntimeCoordinator(
        settings=_settings(),
        repository=repository,  # type: ignore[arg-type]
        broker_runner=broker,  # type: ignore[arg-type]
        redis=None,
        clock=lambda: datetime(2026, 8, 11, 2, 0, tzinfo=timezone.utc),
    )

    await coordinator.start(definition=definition, plan=_plan(definition))
    for _ in range(100):
        if repository.state == "PAUSED":
            break
        await asyncio.sleep(0.01)
    assert repository.summary["reason"] == "outside_session"

    with pytest.raises(RuntimeError, match="screener_runtime_not_paused"):
        await coordinator.resume(definition.id)

    paused = await coordinator.pause(definition.id)
    assert paused.state == "PAUSED"
    assert repository.summary["reason"] == "manual_pause"
    resumed = await coordinator.resume(definition.id)
    assert resumed.state == "PAUSED"
    assert repository.summary["reason"] == "outside_session"
    await coordinator.stop(definition.id)
    await coordinator.close()


@pytest.mark.asyncio
async def test_idle_scanner_does_not_retime_or_reevaluate_cached_snapshot(monkeypatch):
    from src.screeners.runtime import SessionWindow
    from src.screeners.runtime_coordinator import _Worker, _DiscoveryMessage
    from unittest.mock import AsyncMock
    definition = ScreenerDefinition.model_validate(_definition())
    definition.runtime.scanIntervalSeconds = 1
    coordinator = RuntimeCoordinator(settings=_settings(), repository=MemoryRuntimeRepository(),
        broker_runner=FakeRuntimeBroker(), redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 20, tzinfo=timezone.utc))
    worker = _Worker(coordinator, definition, _plan(definition), source_version=0,
        last_cycle_at=datetime(2026, 8, 11, 14, 0, 0, tzinfo=timezone.utc))
    snapshot = ScreenerSnapshot(source_key='TOP_PERC_GAIN', rows=(), received_at=worker.last_cycle_at)
    worker.latest_snapshots['source'] = _DiscoveryMessage(kind='snapshot', source_id='source', snapshot=snapshot)
    monkeypatch.setattr(_Worker, "_handle_discovery_message", AsyncMock())
    monkeypatch.setattr(_Worker, "_persist_heartbeat", AsyncMock())
    window = SessionWindow.from_definition(timezone_name=definition.runtime.timezone,
        session_start=definition.runtime.sessionStart, session_end=definition.runtime.sessionEnd)
    task = asyncio.create_task(worker._run_session_tick(window))
    for _ in range(30): await asyncio.sleep(0)
    worker._handle_discovery_message.assert_not_awaited()
    worker._persist_heartbeat.assert_not_awaited()
    worker.stop_requested.set()
    await asyncio.wait_for(task, 1)
    assert snapshot.received_at == worker.last_cycle_at
    await coordinator.close()


def test_session_deadlines_skip_holidays_and_preserve_real_timezone():
    from src.screeners.runtime import SessionWindow
    window = SessionWindow.from_definition(timezone_name='America/New_York', session_start='09:30', session_end='16:00')
    assert window.next_open(datetime(2026, 7, 2, 21, tzinfo=timezone.utc)) == datetime(2026, 7, 6, 13, 30, tzinfo=timezone.utc)
    assert window.next_open(datetime(2026, 10, 30, 21, tzinfo=timezone.utc)) == datetime(2026, 11, 2, 14, 30, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_actual_delayed_snapshot_is_consumed_once_with_original_source_time():
    class BurstBroker(FakeRuntimeBroker):
        async def stream_discovery(self, request):
            self.discovery_calls[request.source_key] = 1
            async def stream():
                for second in (0, 1):
                    yield ScreenerSnapshot(source_key=request.source_key,
                        rows=(ScreenerSymbolRow(rank=0, symbol='TEST', contract_id=101),),
                        received_at=datetime(2026, 8, 11, 14, 0, second, tzinfo=timezone.utc))
                await asyncio.Event().wait()
            return stream()
    repository = MemoryRuntimeRepository()
    broker = BurstBroker()
    definition = ScreenerDefinition.model_validate(_definition())
    definition.runtime.scanIntervalSeconds = 5
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repository,
        broker_runner=broker, redis=None,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 6, tzinfo=timezone.utc))
    await coordinator.start(definition=definition, plan=_plan(definition))
    try:
        for _ in range(100):
            results = [row for row in repository.traces if row['stage_key'] == 'RESULTS']
            if len({row['input_payload']['cycleId'] for row in results}) >= 2:
                break
            await asyncio.sleep(.01)
        assert {row['input_payload']['cycleAt'] for row in results} == {
            '2026-08-11T14:00:00+00:00', '2026-08-11T14:00:01+00:00'}
        worker = coordinator._workers[definition.id]
        assert not worker.pending_discovery
        count = len(results)
        for _ in range(30): await asyncio.sleep(0)
        assert len([row for row in repository.traces if row['stage_key'] == 'RESULTS']) == count
        assert broker.discovery_calls['TOP_PERC_GAIN'] == 1
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
