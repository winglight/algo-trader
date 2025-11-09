import asyncio
import importlib
import logging
import sys
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

import pytest

from src.strategy.scanner.models import (
    ScannerScheduleConfig,
    ScannerSelection,
    ScannerSubscriptionSpec,
)
from src.strategy.routes import _manual_scan_metadata

if TYPE_CHECKING:
    from typing import Iterable


class FakeScannerClient:
    def __init__(self, selections: list[ScannerSelection]) -> None:
        self._selections = selections
        self.calls = 0

    async def fetch_once(self, spec: ScannerSubscriptionSpec) -> list[ScannerSelection]:
        self.calls += 1
        return list(self._selections)


class FakeChildController:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[list[ScannerSelection]] = []
        self.metadata: list[dict[str, Any] | None] = []

    async def sync_children(
        self,
        parent: "StrategyHarness",
        selections: list[ScannerSelection],
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.calls.append(list(selections))
        self.metadata.append(dict(metadata) if metadata is not None else None)
        if self.fail:
            raise RuntimeError("boom")


class FakePerformanceService:
    def __init__(self) -> None:
        self.snapshots: list[tuple[str, dict[str, Any]]] = []

    async def publish_runtime_snapshot(self, strategy_id: str, payload: dict[str, Any]) -> None:
        self.snapshots.append((strategy_id, payload))


@dataclass
class FakeScheduler:
    registered: list[tuple[str, Any]] | None = None

    async def register(
        self,
        strategy_id: str,
        schedule: ScannerScheduleConfig,
        *,
        metadata: dict[str, Any] | None = None,
        run_immediately: bool = False,
    ) -> None:
        if self.registered is None:
            self.registered = []
        self.registered.append((strategy_id, schedule))

    async def unregister(self, strategy_id: str) -> None:
        pass


def _load_scanner_module():
    module_name = "src.strategy.scanner.strategy"
    if module_name in sys.modules:
        return sys.modules[module_name]

    import dataclasses

    original_dataclass = dataclasses.dataclass

    def _patched_dataclass(*args, **kwargs):
        kwargs.setdefault("kw_only", True)
        return original_dataclass(*args, **kwargs)

    dataclasses.dataclass = _patched_dataclass  # type: ignore[assignment]
    try:
        return importlib.import_module(module_name)
    finally:
        dataclasses.dataclass = original_dataclass  # type: ignore[assignment]


_SCANNER_MODULE = _load_scanner_module()


class StrategyHarness:
    """Lightweight facade exposing :class:`ScannerStrategy` runtime methods."""

    run_scan = _SCANNER_MODULE.ScannerStrategy.run_scan
    _normalise_timestamp = _SCANNER_MODULE.ScannerStrategy._normalise_timestamp
    _update_snapshot = _SCANNER_MODULE.ScannerStrategy._update_snapshot
    _sync_children = _SCANNER_MODULE.ScannerStrategy._sync_children
    _strategy_identifier = _SCANNER_MODULE.ScannerStrategy._strategy_identifier
    _publish_snapshot = _SCANNER_MODULE.ScannerStrategy._publish_snapshot
    _current_time_iso = staticmethod(_SCANNER_MODULE.ScannerStrategy._current_time_iso)

    def __init__(
        self,
        *,
        spec: ScannerSubscriptionSpec,
        schedule: ScannerScheduleConfig,
        selection_limit: int,
        max_children: int,
        child_strategy_type: str,
    ) -> None:
        self.name = "scanner-parent"
        self.identifier = "scanner-parent"
        self.description = "Scanner"
        self.scanner_spec = spec
        self.schedule = schedule
        self.selection_limit = selection_limit
        self.max_children = max_children
        self.child_strategy_type = child_strategy_type
        self.child_parameters: dict[str, Any] = {}
        self.run_on_start = False
        self.active = True
        self.logger = logging.getLogger("strategy.scanner-parent")
        self._scan_lock = asyncio.Lock()
        self._scheduler_registered = False
        self._runtime_snapshot = {
            "scanner": {
                "status": "created",
                "child_strategy_type": child_strategy_type,
                "max_children": max_children,
                "selection_limit": selection_limit,
            }
        }
        self.ib_scanner_client: FakeScannerClient | None = None
        self.child_controller: FakeChildController | None = None
        self.performance_service: FakePerformanceService | None = None
        self.scanner_scheduler: FakeScheduler | None = None

    def set_dependencies(self, **dependencies: Any) -> None:
        for key, value in dependencies.items():
            setattr(self, key, value)


def build_strategy(selection_limit: int = 2) -> StrategyHarness:
    spec = ScannerSubscriptionSpec(
        instrument="STK",
        location_code="STK.US.MAJOR",
        scan_code="TOP_PERC_GAIN",
        number_of_rows=10,
    )
    schedule = ScannerScheduleConfig(frequency="daily", time_of_day="00:00", timezone="UTC")
    return StrategyHarness(
        spec=spec,
        schedule=schedule,
        selection_limit=selection_limit,
        max_children=5,
        child_strategy_type="scanner-child",
    )


@pytest.mark.asyncio
async def test_run_scan_limits_selection_and_publishes_snapshot() -> None:
    selections = [
        ScannerSelection(symbol="AAPL", rank=1, score=1.0),
        ScannerSelection(symbol="MSFT", rank=2, score=2.0),
        ScannerSelection(symbol="TSLA", rank=3, score=3.0),
    ]
    strategy = build_strategy(selection_limit=2)
    client = FakeScannerClient(selections)
    controller = FakeChildController()
    performance = FakePerformanceService()
    scheduler = FakeScheduler()
    strategy.set_dependencies(
        ib_scanner_client=client,
        child_controller=controller,
        performance_service=performance,
        scanner_scheduler=scheduler,
    )

    await strategy.run_scan(reason="unit", triggered_at="2024-01-01T00:00:00Z", metadata={"source": "test"})

    assert controller.calls and len(controller.calls[0]) == 2
    assert client.calls == 1

    assert len(performance.snapshots) == 1
    strategy_id, payload = performance.snapshots[0]
    assert strategy_id == "scanner-parent"
    snapshot = payload["scanner"]
    assert snapshot["status"] == "ok"
    assert snapshot["trigger_reason"] == "unit"
    assert snapshot["last_run"] == "2024-01-01T00:00:00Z"
    assert snapshot["metadata"] == {"source": "test"}
    assert snapshot["total_candidates"] == 3
    assert [entry["symbol"] for entry in snapshot["selections"]] == ["AAPL", "MSFT"]


@pytest.mark.asyncio
async def test_run_scan_records_error_when_child_sync_fails() -> None:
    selections = [
        ScannerSelection(symbol="AAPL", rank=1, score=1.0),
        ScannerSelection(symbol="MSFT", rank=2, score=2.0),
        ScannerSelection(symbol="TSLA", rank=3, score=3.0),
    ]
    strategy = build_strategy(selection_limit=2)
    client = FakeScannerClient(selections)
    controller = FakeChildController(fail=True)
    performance = FakePerformanceService()
    scheduler = FakeScheduler()
    strategy.set_dependencies(
        ib_scanner_client=client,
        child_controller=controller,
        performance_service=performance,
        scanner_scheduler=scheduler,
    )

    await strategy.run_scan(reason="failure", triggered_at="2024-02-02T00:00:00Z", metadata={"source": "error"})

    assert controller.calls and len(controller.calls[0]) == 2
    assert len(performance.snapshots) == 1
    _, payload = performance.snapshots[0]
    snapshot = payload["scanner"]
    assert snapshot["status"] == "error"
    assert snapshot["trigger_reason"] == "failure"
    assert snapshot["last_error"].startswith("child sync failed")
    assert [entry["symbol"] for entry in snapshot["selections"]] == ["AAPL", "MSFT"]


@pytest.mark.asyncio
async def test_manual_scan_metadata_includes_tag_filters() -> None:
    selections = [
        ScannerSelection(symbol="AAPL", rank=1, score=1.0),
        ScannerSelection(symbol="MSFT", rank=2, score=2.0),
    ]
    strategy = build_strategy(selection_limit=2)
    strategy.scanner_tag_filters = {"volumeAbove": 750_000, "priceAbove": 3.5}
    client = FakeScannerClient(selections)
    controller = FakeChildController()
    performance = FakePerformanceService()
    scheduler = FakeScheduler()
    strategy.set_dependencies(
        ib_scanner_client=client,
        child_controller=controller,
        performance_service=performance,
        scanner_scheduler=scheduler,
    )

    metadata = _manual_scan_metadata(strategy, None)
    assert metadata["selection_limit"] == 2
    names = [entry["name"] for entry in metadata["filters"]]
    assert set(names) == {"priceAbove", "volumeAbove"}

    await strategy.run_scan(reason="manual", metadata=metadata)

    assert controller.metadata
    recorded = controller.metadata[-1]
    assert recorded == metadata
    assert len(performance.snapshots) == 1
    snapshot = performance.snapshots[0][1]["scanner"]
    assert snapshot["metadata"]["filters"] == metadata["filters"]
