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
