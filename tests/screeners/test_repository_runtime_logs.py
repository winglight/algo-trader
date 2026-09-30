from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from src.screeners.repository import ScreenersRepository


class RecordingRepository(ScreenersRepository):
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def fetch_one(
        self, statement: str, parameters: tuple[Any, ...] = ()
    ) -> dict[str, Any] | None:
        self.queries.append(statement)
        assert parameters == ("screener-1", "screener-1", "screener-1")
        return {"total": 3}

    async def fetch_all(
        self, statement: str, parameters: tuple[Any, ...] = ()
    ) -> list[dict[str, Any]]:
        self.queries.append(statement)
        assert parameters == (
            "screener-1",
            "screener-1",
            "screener-1",
            50,
            0,
        )
        return [
            {
                "entry_id": "state:1",
                "run_id": None,
                "stage_key": "RUNTIME_STATE",
                "logical_order": 0,
                "symbol_key": "runtime",
                "status": "ERROR",
                "input_json": '{}',
                "output_json": '{"reason":"process_restart_recovery_failed"}',
                "reason_code": "process_restart_recovery_failed",
                "error_json": '{"code":"All connection attempts failed","type":"ConnectError"}',
                "created_at": datetime(2026, 9, 7, 2, 13, 23, tzinfo=timezone.utc),
            },
            {
                "entry_id": "run:1",
                "run_id": "session-screener-1-1-2026-09-06",
                "stage_key": "RUNTIME",
                "logical_order": 0,
                "symbol_key": "runtime",
                "status": "COMPLETED",
                "input_json": '{"mode":"SESSION"}',
                "output_json": '{"candidateCount":10}',
                "reason_code": "screener_runtime_run_completed",
                "error_json": None,
                "created_at": datetime(2026, 9, 6, 20, 0, tzinfo=timezone.utc),
            },
        ]


@pytest.mark.asyncio
async def test_runtime_logs_include_state_runs_and_successful_traces() -> None:
    repository = RecordingRepository()

    page = await repository.runtime_logs("screener-1", offset=0, limit=50)

    assert page["total"] == 3
    assert page["items"][0]["id"] == "state:1"
    assert page["items"][0]["error"] == {
        "code": "All connection attempts failed",
        "type": "ConnectError",
    }
    assert page["items"][1]["status"] == "COMPLETED"
    sql = "\n".join(repository.queries)
    assert "RUNTIME_STATE" in sql
    assert "screener_runtime_run_completed" in sql
    assert "result.status = 'ERROR'" not in sql
    assert "result.error_json IS NOT NULL" not in sql


@pytest.mark.asyncio
async def test_enabled_error_runtime_is_recovered_after_restart() -> None:
    class RecoveryRepository(ScreenersRepository):
        def __init__(self) -> None:
            pass

        async def fetch_all(
            self, statement: str, parameters: tuple[Any, ...] = ()
        ) -> list[dict[str, Any]]:
            assert "definition.enabled = 1" in statement
            assert "'ERROR'" in statement
            assert parameters == ()
            return [{
                "screener_id": "screener-1",
                "state": "ERROR",
                "summary_json": '{"reason":"runtime_failed"}',
                "stream_handles_json": "{}",
            }]

    records = await RecoveryRepository().recoverable_runtimes()
    assert records[0]["state"] == "ERROR"
    assert records[0]["summary"]["reason"] == "runtime_failed"
