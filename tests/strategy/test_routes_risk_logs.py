"""Tests covering the strategy risk log HTTP endpoint."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.app_logging.config import LoggingConfig
from src.strategy.registry import StrategyConfigModel
from tests.strategy.test_strategy_api import _create_app


@pytest.fixture()
def strategy_app_with_logs(
    tmp_path: Path, strategy_settings_factory
) -> Iterator[tuple[TestClient, Path]]:
    """Provide a strategy app instance backed by a temporary log file."""

    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)

    log_config = LoggingConfig(module_name="strategy", log_dir=tmp_path, json_format=True)
    resources.logging_config = log_config
    app.state.strategy_resources = resources
    log_path = log_config.resolve_log_path()

    runner = app.state.strategy_runner
    metrics_scheduler = app.state.strategy_metrics_scheduler
    engine = app.state.strategy_engine

    with client:
        yield client, log_path

    asyncio.run(runner.shutdown())
    if metrics_scheduler is not None:
        asyncio.run(metrics_scheduler.shutdown())
    asyncio.run(engine.dispose())


def _persist_strategy(client: TestClient, title: str) -> int:
    repository = client.app.state.strategy_repository
    config = StrategyConfigModel(strategy_type="test_dom_1", title=title)
    record = asyncio.run(repository.save(config))
    return int(record.id)


def _seed_log_file(log_path: Path, entries: list[dict]) -> None:
    log_path.write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
        encoding="utf-8",
    )


def test_get_strategy_risk_logs_filters_and_orders(strategy_app_with_logs) -> None:
    client, log_path = strategy_app_with_logs
    strategy_id = _persist_strategy(client, "Risk Aware")

    _seed_log_file(
        log_path,
        [
            {
                "timestamp": "2024-06-01T10:05:00+00:00",
                "level": "warning",
                "message": "Stop triggered for other strategy",
                "strategy_id": 999,
                "event": "strategy.protective_stop.triggered",
                "payload": {"strategy_id": 999, "risk_status": "triggered"},
            },
            {
                "timestamp": "2024-06-01T10:00:00+00:00",
                "level": "warning",
                "message": "Protective stop triggered",
                "strategy_id": strategy_id,
                "event": "strategy.protective_stop.triggered",
                "payload": {
                    "risk_action": "protective_stop",
                    "risk_status": "triggered",
                },
            },
            {
                "timestamp": "2024-06-01T09:00:00+00:00",
                "level": "info",
                "message": "Order blocked by guard",
                "event": "strategy.order.blocked",
                "payload": {
                    "strategy_id": str(strategy_id),
                    "risk_status": "blocked",
                    "reason": "position_limit",
                },
            },
            {
                "message": "Trailing stop pending",
                "event": "strategy.protective_stop.pending",
                "payload": {"strategy_id": strategy_id},
            },
            {
                "timestamp": "2024-06-01T08:30:00+00:00",
                "level": "info",
                "message": "Lifecycle event",
                "strategy_id": strategy_id,
                "event": "strategy.lifecycle.started",
            },
        ],
    )

    response = client.get(
        f"/strategies/{strategy_id}/risk-logs",
        params={"page": 1, "page_size": 10},
    )
    assert response.status_code == 200

    payload = response.json()
    assert payload["strategy_id"] == strategy_id
    assert payload["page"] == 1
    assert payload["total"] == 3

    messages = [entry["message"] for entry in payload["entries"]]
    assert messages == [
        "Protective stop triggered",
        "Order blocked by guard",
        "Trailing stop pending",
    ]

    timestamps = [entry["timestamp"] for entry in payload["entries"]]
    assert timestamps == [
        "2024-06-01T10:00:00+00:00",
        "2024-06-01T09:00:00+00:00",
        None,
    ]


def test_get_strategy_risk_logs_respects_limit(strategy_app_with_logs) -> None:
    client, log_path = strategy_app_with_logs
    strategy_id = _persist_strategy(client, "Limit Test")

    _seed_log_file(
        log_path,
        [
            {
                "timestamp": "2024-06-02T12:00:00+00:00",
                "level": "error",
                "message": "Stop failed",
                "strategy_id": strategy_id,
                "event": "strategy.protective_stop.failed",
                "payload": {"risk_status": "failed"},
            },
            {
                "timestamp": "2024-06-02T11:00:00+00:00",
                "level": "warning",
                "message": "Stop triggered",
                "strategy_id": strategy_id,
                "event": "strategy.protective_stop.triggered",
            },
        ],
    )

    response = client.get(
        f"/strategies/{strategy_id}/risk-logs",
        params={"page": 1, "page_size": 5, "limit": 1},
    )
    assert response.status_code == 200

    payload = response.json()
    assert payload["page_size"] == 1
    assert len(payload["entries"]) == 1
    assert payload["entries"][0]["message"] == "Stop failed"
