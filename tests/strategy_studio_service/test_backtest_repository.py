from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from src.strategy_studio_service.backtest_repository import StudioBacktestRepository
from src.strategy_studio_service.backtest_schemas import StudioBacktestRunCreateRequest, StudioBacktestRunSummary


def _request(start: datetime) -> StudioBacktestRunCreateRequest:
    return StudioBacktestRunCreateRequest(
        workflowId="wf_a",
        symbols=["MNQ"],
        timeframe="5m",
        startTime=start,
        endTime=start + timedelta(days=1),
    )


def _summary(start: datetime) -> StudioBacktestRunSummary:
    return StudioBacktestRunSummary(
        runId="sbt_1",
        workflowId="wf_a",
        strategyName="Workflow A",
        symbols=["MNQ"],
        timeframe="5m",
        status="completed",
        progress=1.0,
        createdAt=start,
        updatedAt=start,
    )


@pytest.mark.asyncio
async def test_list_runs_page_uses_sql_limit_offset_and_hydrates_page_only() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    request = _request(start)
    summary = _summary(start)

    class _Repository(StudioBacktestRepository):
        count_parameters: tuple[Any, ...]
        page_sql: str
        page_parameters: tuple[Any, ...]

        async def fetch_one(self, sql: str, parameters: tuple[Any, ...] = ()) -> dict[str, Any] | None:  # type: ignore[override]
            self.count_parameters = tuple(parameters)
            return {"total": 1}

        async def fetch_all(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:  # type: ignore[override]
            self.page_sql = sql
            self.page_parameters = tuple(parameters)
            return [
                {
                    "request_json": json.dumps(request.model_dump(mode="json", by_alias=True), default=str),
                    "summary_json": json.dumps(summary.model_dump(mode="json", by_alias=True), default=str),
                }
            ]

    repository = object.__new__(_Repository)

    items, total = await StudioBacktestRepository.list_runs_page(
        repository,
        workflow_id="wf_a",
        status="completed",
        symbol="mnq",
        page=3,
        page_size=10,
    )

    assert total == 1
    assert [item.run_id for item in items] == ["sbt_1"]
    assert repository.count_parameters == ("wf_a", "completed", '%"MNQ"%')
    assert "LIMIT ? OFFSET ?" in repository.page_sql
    assert repository.page_parameters == ("wf_a", "completed", '%"MNQ"%', 10, 20)
