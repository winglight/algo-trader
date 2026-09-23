from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import pytest

from src.screeners.repository import ScreenersRepository


class RecordingCandidateRepository(ScreenersRepository):
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_one(
        self, statement: str, parameters: tuple[Any, ...] = ()
    ) -> dict[str, Any] | None:
        self.calls.append((statement, parameters))
        return {"total": 1}

    async def fetch_all(
        self, statement: str, parameters: tuple[Any, ...] = ()
    ) -> list[dict[str, Any]]:
        self.calls.append((statement, parameters))
        if "GROUP BY result.cycle_id" in statement:
            return [{"cycle_id": "cycle-1", "cycle_at": "2026-09-08T12:00:00Z"}]
        return [
            {
                "id": 1,
                "run_id": "run-1",
                "symbol_key": "conid:1",
                "status": "WATCHING",
                "input_json": '{"cycleId":"cycle-1","rank":1}',
                "output_json": '{"symbol":"TEST","fields":{"price":10}}',
                "reason_code": None,
                "error_json": None,
                "duplicate_count": 10,
                "created_at": datetime(2026, 9, 8, 12, tzinfo=timezone.utc),
            }
        ]


@pytest.mark.asyncio
async def test_runtime_candidates_filters_latest_cycle_projection_by_lifecycle() -> None:
    repository = RecordingCandidateRepository()

    page = await repository.runtime_candidates(
        "screener-1",
        lifecycle="WATCHING",
        session_date=date(2026, 9, 8),
        cycle_id=None,
        offset=0,
        limit=10,
    )

    filtered_calls = [
        (statement, parameters)
        for statement, parameters in repository.calls
        if "result.status = ?" in statement
    ]
    assert len(filtered_calls) == 2
    assert all("WATCHING" in parameters for _statement, parameters in filtered_calls)
    assert page["candidateCount"] == 1
    assert page["items"][0]["lifecycle"] == "WATCHING"
    assert page["items"][0]["duplicate_count"] == 10
    row_query = next(
        statement
        for statement, _parameters in repository.calls
        if "LIMIT ? OFFSET ?" in statement
    )
    assert "COUNT(*) OVER (PARTITION BY result.symbol_key)" in row_query


@pytest.mark.asyncio
async def test_runtime_candidates_candidate_projection_includes_partial_top_n_only() -> None:
    repository = RecordingCandidateRepository()

    await repository.runtime_candidates(
        "screener-1",
        lifecycle="CANDIDATE",
        session_date=date(2026, 9, 8),
        cycle_id=None,
        offset=0,
        limit=10,
    )

    candidate_calls = [
        (statement, parameters)
        for statement, parameters in repository.calls
        if "PENDING_FIELDS" in statement
    ]
    assert len(candidate_calls) == 2
    assert all("summaryVisible" in statement for statement, _parameters in candidate_calls)
    assert all("CANDIDATE" not in parameters for _statement, parameters in candidate_calls)
    scoped_calls = [
        statement
        for statement, _parameters in repository.calls
        if "WITH scoped_results AS" in statement
    ]
    assert len(scoped_calls) == 3
    assert all("ROW_NUMBER() OVER" in statement for statement in scoped_calls)
    assert all("SELECT MAX(newest.id)" not in statement for statement in scoped_calls)
    assert all("SELECT MAX(latest.id)" not in statement for statement in scoped_calls)
    row_query, row_parameters = next(
        (statement, parameters)
        for statement, parameters in repository.calls
        if "LIMIT ? OFFSET ?" in statement
    )
    assert "ROW_NUMBER() OVER" in row_query
    assert "result.result_recency = 1" in row_query
    assert "SELECT MAX(latest.id)" not in row_query
    assert "result.cycle_at DESC" in row_query
    assert "cycle-1" not in row_parameters
    assert all("'ERROR'" in statement for statement, _parameters in candidate_calls)
