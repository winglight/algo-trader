from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from src.screeners.repository import ScreenersRepository


class RecordingRetentionRepository(ScreenersRepository):
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_one(
        self, statement: str, parameters: tuple[Any, ...] = ()
    ) -> dict[str, Any] | None:
        if "screeners_stage_symbol_results" in statement:
            return {"total": 12}
        if "screeners_run_stages" in statement:
            return {"total": 3}
        if "screeners_candidates" in statement:
            return {"total": 4}
        if "screeners_symbol_display_cache" in statement:
            return {"total": 5}
        raise AssertionError(statement)

    async def execute(
        self, statement: str, parameters: tuple[Any, ...] = ()
    ) -> Any:
        self.executed.append((statement, parameters))
        return None


@pytest.mark.asyncio
async def test_candidate_rows_and_display_fields_are_removed_after_retention_cutoff() -> None:
    repository = RecordingRetentionRepository()
    cutoff = datetime(2026, 9, 16, 12, tzinfo=timezone.utc)

    plan = await repository.cleanup_retention(cutoff)

    assert plan == {
        "stage_symbol_results": 12,
        "run_stages": 3,
        "candidates": 4,
        "symbol_display_cache": 5,
    }
    statements = [" ".join(statement.split()) for statement, _ in repository.executed]
    assert "DELETE FROM screeners_candidates WHERE last_seen_at < ?" in statements
    assert "DELETE FROM screeners_symbol_display_cache WHERE fetched_at < ?" in statements
    assert all(
        parameters == ("2026-09-16 12:00:00.000000",)
        for _, parameters in repository.executed
    )
