from unittest.mock import AsyncMock, MagicMock

import pytest

from src.strategy.routes import (
    _build_runtime_market_data_view,
    get_market_data_snapshot,
    get_strategy_market_data_targets,
)
from src.strategy.repository import StrategyRecord


def _build_snapshot_payload() -> dict:
    return {
        "timestamp": "2026-02-26T08:00:00+00:00",
        "subscriptions": [
            {
                "subscription_id": "sub-mnq",
                "symbol": "MNQ",
                "timeframe": "bar_1m",
                "streams": ["bar"],
                "started_at": "2026-02-26T07:59:00+00:00",
            }
        ],
        "strategies": {
            "1": {
                "targets": [
                    {
                        "role": "primary",
                        "symbol": "MNQ",
                        "timeframe": "bar_1m",
                        "streams": ["bar"],
                        "active": True,
                    },
                    {
                        "role": "secondary",
                        "symbol": "NVDA",
                        "timeframe": "bar_1m",
                        "streams": ["bar"],
                        "active": True,
                    },
                ]
            }
        },
        "health": {
            "1": {
                "missing_streams": ["dom"],
                "last_failure_reason": "none",
                "last_refresh_at": "2026-02-26T08:00:00+00:00",
            }
        },
        "telemetry": {
            "1": {
                "data_pushes": {
                    "MNQ": {
                        "symbol": "MNQ",
                        "last_data_timestamp": "2026-02-26T07:59:55+00:00",
                        "last_event_timestamp": "2026-02-26T07:59:56+00:00",
                    }
                }
            }
        },
    }


@pytest.mark.asyncio
async def test_get_market_data_snapshot_returns_latest_payload():
    request = MagicMock()
    request.app = MagicMock()
    request.app.state = MagicMock()
    resources = MagicMock()
    snapshot = _build_snapshot_payload()
    resources.get_latest_market_data_snapshot.return_value = snapshot
    request.app.state.strategy_resources = resources

    payload = await get_market_data_snapshot(request)

    assert payload["timestamp"] == snapshot["timestamp"]
    assert payload["updated_at"] == snapshot["timestamp"]
    assert isinstance(payload["subscriptions"], list)


def test_build_runtime_market_data_view_includes_targets_and_health():
    resources = MagicMock()
    resources.get_latest_market_data_snapshot.return_value = _build_snapshot_payload()
    record = MagicMock(spec=StrategyRecord)
    record.id = 1
    record.name = "pair-test"
    record.title = "pair-test"
    strategy = MagicMock()
    strategy.identifier = 1
    strategy.name = "pair-test"

    payload = _build_runtime_market_data_view(
        resources,
        record=record,
        runtime_name="pair-test",
        strategy=strategy,
    )

    assert payload is not None
    assert payload["strategy_id"] == 1
    assert len(payload["targets"]) == 2
    primary = payload["targets"][0]
    assert primary["symbol"] == "MNQ"
    assert primary["subscription_id"] == "sub-mnq"
    assert primary["staleness_seconds"] is not None
    secondary = payload["targets"][1]
    assert secondary["symbol"] == "NVDA"
    assert secondary["subscription_id"] is None


def test_build_runtime_market_data_view_falls_back_to_subscription_activity() -> None:
    resources = MagicMock()
    snapshot = _build_snapshot_payload()
    snapshot["telemetry"] = {"1": {"data_pushes": {}}}
    snapshot["subscriptions"][0]["bar_subscribers"] = [
        {
            "owner_id": "strategy-service",
            "source": "pair-test",
            "timeframe": "bar_1m",
            "pushed_at": "2026-02-26T07:59:57+00:00",
        }
    ]
    resources.get_latest_market_data_snapshot.return_value = snapshot
    record = MagicMock(spec=StrategyRecord)
    record.id = 1
    record.name = "pair-test"
    record.title = "pair-test"
    strategy = MagicMock()
    strategy.identifier = 1
    strategy.name = "pair-test"

    payload = _build_runtime_market_data_view(
        resources,
        record=record,
        runtime_name="pair-test",
        strategy=strategy,
    )

    assert payload is not None
    primary = payload["targets"][0]
    assert primary["last_data_timestamp"] == "2026-02-26T07:59:57+00:00"
    assert primary["refreshed_at"] == "2026-02-26T07:59:57+00:00"
    assert primary["staleness_seconds"] is not None


@pytest.mark.asyncio
async def test_get_strategy_market_data_targets_uses_record_and_manager():
    request = MagicMock()
    request.app = MagicMock()
    request.app.state = MagicMock()

    repository = AsyncMock()
    record = MagicMock(spec=StrategyRecord)
    record.id = 1
    record.name = "pair-test"
    record.title = "pair-test"
    repository.get_record.return_value = record
    request.app.state.strategy_repository = repository

    manager = MagicMock()
    strategy = MagicMock()
    strategy.identifier = 1
    strategy.name = "pair-test"
    manager.get.return_value = strategy
    request.app.state.strategy_manager = manager

    resources = MagicMock()
    resources.get_latest_market_data_snapshot.return_value = _build_snapshot_payload()
    request.app.state.strategy_resources = resources

    payload = await get_strategy_market_data_targets(1, request)

    assert payload["strategy_id"] == 1
    assert payload["name"] == "pair-test"
    assert len(payload["targets"]) == 2
