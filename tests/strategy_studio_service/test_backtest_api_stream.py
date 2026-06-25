from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.strategy_studio_service.backtest_api import router
from src.strategy_studio_service.backtest_runner import StudioBacktestRunner


class _CompletedBacktestRunner(StudioBacktestRunner):
    def __init__(self) -> None:
        pass

    def progress_payload(self, run_id: str) -> dict[str, Any]:
        return {
            "run": {
                "runId": run_id,
                "workflowId": "wf_stream",
                "strategyName": "Stream Test",
                "symbols": ["MNQ"],
                "timeframe": "1m",
                "timeframes": ["1m"],
                "status": "completed",
                "progress": 1.0,
                "createdAt": datetime(2026, 1, 1, tzinfo=timezone.utc),
                "updatedAt": datetime(2026, 1, 1, tzinfo=timezone.utc),
            },
            "recentLogs": [],
            "streamVersion": 1,
        }

    async def wait_for_update(
        self,
        run_id: str,
        last_version: int,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        raise AssertionError("terminal backtest streams must not wait for another update")


def test_completed_backtest_stream_emits_done_immediately() -> None:
    app = FastAPI()
    app.include_router(router)
    app.state.strategy_studio_backtest_runner = _CompletedBacktestRunner()

    with TestClient(app) as client:
        with client.stream("GET", "/strategy-studio/backtests/runs/sbt_done/stream") as response:
            body = response.read().decode("utf-8")

    assert response.status_code == 200
    assert "event: progress" in body
    assert "event: done" in body
    assert '"status": "completed"' in body
