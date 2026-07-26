from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService


@pytest.mark.asyncio
async def test_exit_log_page_is_filtered_and_paginated_on_the_server() -> None:
    service = RiskService(RiskServiceSettings())
    start = datetime(2026, 7, 26, tzinfo=timezone.utc)
    for index in range(25):
        service._exit_logs.append(
            {
                "timestamp": (start + timedelta(minutes=index)).isoformat(),
                "symbol": "MNQ",
                "event": f"event-{index}",
                "level": "INFO",
                "details": {"hidden": index},
            }
        )
    service._exit_logs.append(
        {
            "timestamp": (start - timedelta(seconds=1)).isoformat(),
            "symbol": "MNQ",
            "event": "outside-range",
            "level": "INFO",
        }
    )

    page = await service.list_exit_logs_page(
        page=2,
        page_size=10,
        start=start,
        end=start + timedelta(days=1),
    )

    assert page["total"] == 25
    assert page["page_size"] == 10
    assert page["has_next"] is True
    assert [item["event"] for item in page["items"]] == [
        f"event-{index}" for index in range(14, 4, -1)
    ]


@pytest.mark.asyncio
async def test_exit_simulation_overview_aggregates_without_returning_full_history() -> None:
    service = RiskService(RiskServiceSettings())
    service._exit_intents.extend(
        {
            "id": f"intent-{index}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "symbol": "MNQ",
            "strategy_id": "test",
            "exec_plan_id": "plan" if index % 2 == 0 else None,
            "simulation": {"dry_run": index % 3 == 0},
            "order": {"id": index} if index % 4 == 0 else None,
        }
        for index in range(20)
    )

    payload = await service.exit_simulation_overview()

    assert payload["metrics"] == {
        "dry_run_intents": 7,
        "executed_intents": 5,
        "exec_plan_ready": 10,
    }
    assert len(payload["recent_intents"]) == 12
    assert payload["recent_intents"][0]["id"] == "intent-19"
