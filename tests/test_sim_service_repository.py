from __future__ import annotations

from typing import Any

import pytest

from src.sim_service.repository import SimulationRepository


class _RunDetailsRepository(SimulationRepository):
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.fetch_one_calls: list[tuple[str, tuple[Any, ...] | None]] = []

    async def _get_table_columns(self, table_name: str) -> set[str]:
        if table_name == "sim_runs":
            return {
                "sim_run_id",
                "status",
                "decision_trace_id",
                "exec_plan_id",
                "trade_candidate_json",
                "created_at",
                "updated_at",
            }
        if table_name == "sim_results":
            return {"summary_json", "recommendations_json", "diagnostics_json"}
        return set()

    async def fetch_all(
        self,
        query: str,
        params: tuple[Any, ...] | list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        return self.rows

    async def fetch_one(
        self,
        query: str,
        params: tuple[Any, ...] | list[Any] | None = None,
    ) -> dict[str, Any] | None:
        self.fetch_one_calls.append((query, tuple(params) if params is not None else None))
        return None


@pytest.mark.asyncio
async def test_list_run_details_reuses_selected_exec_plan_id() -> None:
    repository = _RunDetailsRepository(
        [
            {
                "sim_run_id": "sr_1",
                "status": "completed",
                "decision_trace_id": "dt_1",
                "exec_plan_id": "ep_1",
                "trade_candidate_json": '{"symbol":"MNQ"}',
                "created_at": "2026-06-26T06:56:18+00:00",
                "updated_at": "2026-06-26T06:56:19+00:00",
                "summary_json": '{"ev_pnl":1}',
                "recommendations_json": '{"exit_urgency":"normal"}',
                "diagnostics_json": '{"latency_ms":20}',
            }
        ]
    )

    items = await repository.list_run_details(limit=20)

    assert items[0].exec_plan_id == "ep_1"
    assert items[0].result is not None
    assert items[0].result.exec_plan_id == "ep_1"
    assert repository.fetch_one_calls == []
