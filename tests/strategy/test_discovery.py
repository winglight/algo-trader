from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from src.optimizer_service.generation import (
    StrategyGenerationRequest,
    StrategyGenerator,
)
from src.strategy.discovery import discover_strategy_templates
from src.strategy.resources import StrategyServiceResources


def test_registry_lists_candle_subscription_strategy(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    resources = StrategyServiceResources()
    resources.initialise(settings)

    identifiers = {info.identifier for info in resources.registry.list_templates()}

    assert "CandleSubscriptionStrategy" in identifiers


def test_refresh_templates_discovers_generated_strategy(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    resources = StrategyServiceResources()
    resources.initialise(settings)

    identifiers = {info.identifier for info in resources.registry.list_templates()}

    assert "test_dom_1" in identifiers


def _cleanup_generated_strategy(file_path: Path, module_name: str) -> None:
    try:
        file_path.unlink()
    except FileNotFoundError:
        pass

    pycache = file_path.parent / "__pycache__"
    if pycache.exists():
        for compiled in pycache.glob(f"{file_path.stem}*.pyc"):
            try:
                compiled.unlink()
            except OSError:
                continue
        with contextlib.suppress(OSError):
            pycache.rmdir()

    for key in list(sys.modules):
        if key == module_name or key.startswith(f"{module_name}."):
            sys.modules.pop(key, None)


def test_refresh_templates_registers_generated_strategy(strategy_settings_factory):
    pytest.importorskip("pyarrow")

    settings = strategy_settings_factory({"publish_status_events": False})
    resources = StrategyServiceResources()
    resources.initialise(settings)

    output_dir = Path("src/strategies").resolve()
    generator = StrategyGenerator(output_dir)
    unique_suffix = uuid4().hex[:8]
    class_name = f"IntegrationStrategy{unique_suffix}"
    request = StrategyGenerationRequest(
        template="dom",
        class_name=class_name,
        symbol="ES",
        overwrite=True,
    )
    result = generator.generate(request)

    try:
        resources.refresh_templates()
        identifiers = {info.identifier for info in resources.registry.list_templates()}
        assert result.strategy_type in identifiers
    finally:
        _cleanup_generated_strategy(result.file_path, result.module)


def test_refresh_templates_is_idempotent(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    resources = StrategyServiceResources()
    resources.initialise(settings)

    initial_templates = resources.registry.list_templates()
    initial_count = len(initial_templates)

    resources.refresh_templates()
    after_first = resources.registry.list_templates()
    resources.refresh_templates()
    after_second = resources.registry.list_templates()

    assert len(after_first) == initial_count
    assert len(after_second) == initial_count


def test_refresh_templates_names_do_not_include_alias(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    resources = StrategyServiceResources()
    resources.initialise(settings)

    resources.refresh_templates()
    names = [info.name for info in resources.registry.list_templates()]

    assert all("Alias" not in name for name in names)


def test_discover_strategy_templates_deduplicates_reexports():
    templates = discover_strategy_templates("src.strategies")

    assert len(templates) == len({id(template) for template in templates})
