from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["closed", "wrong_owner", "older_close", "missing", "in_session", "wrong_timeframe"])
async def test_startup_separates_previous_session_coverage_from_live_market_input(case):
    now = datetime.fromisoformat("2026-12-19T13:28:52+00:00")
    end = "2026-12-19T01:00:00+00:00"
    if case == "older_close":
        end = "2026-12-18T01:00:00+00:00"
    if case == "in_session":
        now = datetime.fromisoformat("2026-12-21T15:00:00+00:00")
    sid = "QQQ|bar_5m"
    binding = dict(symbol="QQQ", stream="bars", subscriptionId=sid, timeframe="5m")
    deployment = dict(deployment_id=43, subscription_bindings=[binding])
    snapshot = dict(symbol="QQQ", subscription_id=sid, timeframe="1h" if case == "wrong_timeframe" else "bar_5m",
                    enable_bars=True, sec_type="STK", exchange="SMART",
                    bar_subscribers=[{"owner_id":"spec-deployment:6" if case == "wrong_owner" else "spec-deployment:43"}])
    workflow = SimpleNamespace(execution_profile=SimpleNamespace(symbol="QQQ", timeframe="5m"),
        nodes=[SimpleNamespace(node_id="q", type="source.market_bars", config={})])
    service = StrategySpecService(repository=object())
    service._load_market_data_subscription_snapshots_for_bindings = AsyncMock(return_value={sid:snapshot})
    service._build_workflow_definition = lambda *a: workflow
    start = (datetime.fromisoformat(end) - timedelta(minutes=5)).isoformat()
    rows = {} if case == "missing" else {"q":[{"timestamp":start,"end":end,"is_closed":True}]}
    service._build_workflow_runtime_inputs = AsyncMock(return_value=rows)
    assert await service._startup_waits_for_next_session(deployment, object(), now) is (case == "closed")
    assert service._workflow_market_input_issues(workflow=workflow, deployment=deployment,
        workflow_inputs=rows, evaluation_at=now), "the same cache must still fail live freshness"
