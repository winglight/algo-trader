from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Iterable

import pytest

from src.strategy.base import StrategyRegistrationError
from src.strategy.scanner.controller import ChildStrategyController
from src.strategy.scanner.models import ScannerSelection


class StubStrategyManager:
    def __init__(self) -> None:
        self._strategies: dict[str, Any] = {}

    def register(self, strategy: Any, *, auto_start: bool = False) -> None:
        self._strategies[strategy.name] = strategy

    def unregister(self, name: str) -> None:
        self._strategies.pop(name, None)

    def get(self, name: str) -> Any:
        try:
            return self._strategies[name]
        except KeyError as exc:
            raise StrategyRegistrationError(name) from exc

    def iter_strategies(self) -> Iterable[Any]:
        return tuple(self._strategies.values())


class StubStrategyRegistry:
    def __init__(self) -> None:
        self.created_configs: list[Any] = []

    def create_instance(self, config: Any) -> "StubChildStrategy":
        self.created_configs.append(config)
        return StubChildStrategy(config.title)


class StubChildStrategy:
    def __init__(self, name: str) -> None:
        self.name = name
        self.applied: list[dict[str, Any]] = []
        self.identifier: str | None = None
        self.metrics_owner_id: str | None = None
        self.parent_strategy: str | None = None
        self.scanner_selection: dict[str, Any] | None = None

    def apply_parameter_updates(self, updates: dict[str, Any]) -> dict[str, Any]:
        self.applied.append(dict(updates))
        return updates


class StubStrategyRunner:
    def __init__(self) -> None:
        self.started: list[tuple[str, bool]] = []

    async def start_strategy(self, name: str, *, ignore_schedule: bool) -> None:
        self.started.append((name, ignore_schedule))

    async def stop_strategy(self, name: str) -> None:
        pass


class StubRiskManager:
    def __init__(self) -> None:
        self.inherited: list[tuple[str, str | None]] = []

    def inherit_strategy(self, child_identifier: str, parent_identifier: str | None) -> None:
        self.inherited.append((child_identifier, parent_identifier))

    def unregister_strategy(self, identifier: str) -> None:
        pass


class StubStrategyHierarchy:
    def __init__(self) -> None:
        self.parents: dict[str, dict[str, Any]] = {}
        self.children: dict[str, dict[str, dict[str, Any]]] = {}

    def register_parent(self, key: str, *, metrics_owner_id: str, metadata: dict[str, Any]) -> None:
        self.parents[key] = {"metrics_owner_id": metrics_owner_id, "metadata": dict(metadata)}

    def map_child(self, key: str, child_slug: str, **metadata: Any) -> None:
        self.children.setdefault(key, {})[child_slug] = dict(metadata)

    def children_of(self, key: str) -> list[SimpleNamespace]:
        entries = self.children.get(key, {})
        return [SimpleNamespace(key=slug, metadata=meta) for slug, meta in entries.items()]

    def remove_child(self, child_slug: str) -> None:
        for children in self.children.values():
            children.pop(child_slug, None)


class StubEventPublisher:
    def __init__(self) -> None:
        self.calls: list[tuple[dict[str, Any], list[SimpleNamespace]]] = []

    async def publish_children(self, parent_payload: dict[str, Any], contexts: Iterable[SimpleNamespace]) -> None:
        self.calls.append((parent_payload, list(contexts)))


@dataclass
class ParentStrategy:
    name: str
    identifier: str
    child_parameters: dict[str, Any]
    child_strategy_type: str
    selection_limit: int
    max_children: int
    description: str = ""


@pytest.mark.asyncio
async def test_child_controller_syncs_children_and_publishes_events() -> None:
    manager = StubStrategyManager()
    registry = StubStrategyRegistry()
    runner = StubStrategyRunner()
    risk_manager = StubRiskManager()
    hierarchy = StubStrategyHierarchy()
    publisher = StubEventPublisher()

    controller = ChildStrategyController(
        strategy_manager=manager,
        strategy_registry=registry,
        strategy_runner=runner,
        max_children=2,
        strategy_hierarchy=hierarchy,
        risk_manager=risk_manager,
        event_publisher=publisher,
    )

    parent = ParentStrategy(
        name="scanner-parent",
        identifier="parent-001",
        child_parameters={"alpha": 1, "beta": 2},
        child_strategy_type="scanner-child",
        selection_limit=5,
        max_children=5,
        description="Scanner parent",
    )

    selections = [
        ScannerSelection(symbol=" aapl ", rank=1, score=1.0),
        ScannerSelection(symbol="AAPL", rank=2, score=2.0),
        ScannerSelection(symbol="msft", rank=3, score=3.0),
        ScannerSelection(symbol="ibm", rank=4, score=4.0),
    ]

    await controller.sync_children(parent, selections, metadata={"bucket": "daily"})

    assert sorted(manager._strategies) == ["parent-001::AAPL", "parent-001::MSFT"]
    child = manager.get("parent-001::AAPL")
    assert child.metrics_owner_id == parent.identifier
    assert child.parent_strategy == parent.name
    assert child.scanner_selection == selections[0].serialize()
    assert child.applied[-1]["symbol"] == "AAPL"
    assert child.applied[-1]["scanner_selection"] == selections[0].serialize()

    assert risk_manager.inherited == [
        ("parent-001::AAPL", parent.identifier),
        ("parent-001::MSFT", parent.identifier),
    ]

    assert hierarchy.parents[parent.identifier]["metadata"] == {"bucket": "daily"}
    contexts = hierarchy.children[parent.identifier]
    assert "parent-001::AAPL" in contexts and "parent-001::MSFT" in contexts
    assert contexts["parent-001::AAPL"]["symbol"] == "AAPL"

    assert runner.started == [
        ("parent-001::AAPL", True),
        ("parent-001::MSFT", True),
    ]

    assert len(publisher.calls) == 1
    parent_payload, published_contexts = publisher.calls[0]
    assert parent_payload["id"] == parent.identifier
    assert {ctx.key for ctx in published_contexts} == {"parent-001::AAPL", "parent-001::MSFT"}


@pytest.mark.asyncio
async def test_child_parameter_placeholders_are_replaced() -> None:
    manager = StubStrategyManager()
    registry = StubStrategyRegistry()
    runner = StubStrategyRunner()

    controller = ChildStrategyController(
        strategy_manager=manager,
        strategy_registry=registry,
        strategy_runner=runner,
        max_children=3,
    )

    parent = ParentStrategy(
        name="scanner-parent",
        identifier="parent-123",
        child_parameters={
            "symbol": "{symbol}",
            "subscribe_id": "{symbol}",
            "custom": "{SYMBOL}",
            "ticker": "ignored",
            "keep": "constant",
        },
        child_strategy_type="scanner-child",
        selection_limit=3,
        max_children=3,
    )

    selection = ScannerSelection(symbol="amzn", rank=1, score=1.0)
    await controller.sync_children(parent, [selection])

    child = manager.get("parent-123::AMZN")
    applied = child.applied[-1]
    assert applied["symbol"] == "AMZN"
    assert applied["subscribe_id"] == "AMZN"
    assert applied["custom"] == "AMZN"
    assert applied["ticker"] == "AMZN"
    assert applied["keep"] == "constant"
