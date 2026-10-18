from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.strategy_spec_service.api import _get_evaluation_service
from src.strategy_spec_service.runtime_evaluation_repository import (
    StrategySpecRuntimeEvaluationRepository,
)


@pytest.mark.asyncio
async def test_startup_does_not_touch_old_reports_or_execution_facts():
    repo = object.__new__(StrategySpecRuntimeEvaluationRepository)
    statements = []

    async def execute(sql):
        statements.append(sql)

    repo.execute = execute
    await repo.ensure_schema()
    drops = [s for s in statements if s.startswith("DROP TABLE")]
    assert not drops
    assert all("spec_runtime_backtest_baselines" not in s for s in drops)
    assert all("orders" not in s and "order_fills" not in s for s in drops)
    assert "CREATE TABLE IF NOT EXISTS spec_runtime_backtest_baselines" in statements[0]
    assert not any("INSERT" in s or "SELECT" in s for s in statements)


@pytest.mark.parametrize(
    "path",
    [
        "/spec/runtime/reports",
        "/spec/runtime/report-catalog",
        "/spec/runtime/evaluation/settings",
        "/spec/runtime/reports/scheduled/run",
    ],
)
def test_retired_read_and_generation_endpoints_fail_before_loading_service(path):
    request = SimpleNamespace(
        url=SimpleNamespace(path=path), app=SimpleNamespace(state=SimpleNamespace())
    )
    with pytest.raises(HTTPException) as failure:
        _get_evaluation_service(request)
    assert failure.value.status_code == 410
    assert failure.value.detail["code"] == "REPORTS_RETIRED"
