from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.market_views import ChartHistoryQuery, frozen_market


@pytest.mark.asyncio
async def test_analysis_market_uses_owner_saved_draft_without_confirming_plan():
    target = object()
    spec = SimpleNamespace(execution_target=target)
    repository = SimpleNamespace(read=AsyncMock(return_value={"resource_version": 7, "draft": {"spec": {"draft": True}}, "plan": None}))
    guard = SimpleNamespace(guard=AsyncMock())
    market = object()
    service = SimpleNamespace(repository=repository, guard=guard, proposals=SimpleNamespace(market=market))
    with patch("src.options_service.market_views.OptionExecutionSpec.model_validate", return_value=spec):
        assert await frozen_market(service, "basket", "owner", None, 7) == (spec, market)
        repository.read.assert_awaited_once_with("basket", "owner")
        guard.guard.assert_awaited_once_with(target)
        with pytest.raises(OptionDomainError, match="Refresh the saved analysis draft"):
            await frozen_market(service, "basket", "owner", None, 6)
        with pytest.raises(OptionDomainError, match="Refresh the confirmed workspace plan"):
            await frozen_market(service, "basket", "owner", "invented-plan")
    assert ChartHistoryQuery(draft_version=7).plan_id is None
    with pytest.raises(ValueError, match="CHART_CONTEXT_REQUIRED"):
        ChartHistoryQuery(plan_id="plan", draft_version=7)


@pytest.mark.asyncio
async def test_reconnected_chart_does_not_rebind_the_saved_plan():
    old = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper-account', profile_id='ibkr_paper', expected_generation=6)
    fresh = old.model_copy(update={'expected_generation':7})
    binding = SimpleNamespace(generation=6, model_copy=lambda *, update: SimpleNamespace(**update))
    spec = SimpleNamespace(execution_target=old, bindings=[binding])
    spec.model_copy = lambda *, update: SimpleNamespace(**update)
    basket = dict(status='READY', execution_target=old.model_dump(mode='json'), plan={'plan_id':'plan','spec':{}}, draft=None)
    guard = SimpleNamespace(guard=AsyncMock(side_effect=[OptionDomainError('EXECUTION_TARGET_CHANGED','Reconnected',status=409),None]), current=AsyncMock(return_value=fresh))
    service = SimpleNamespace(repository=SimpleNamespace(read=AsyncMock(return_value=basket)), guard=guard, proposals=SimpleNamespace(market=object()))
    with patch('src.options_service.market_views.OptionExecutionSpec.model_validate',return_value=spec):
        display,_ = await frozen_market(service,'basket','owner','plan')
    assert display.execution_target == fresh and display.bindings[0].generation == 7
    assert spec.execution_target == old and binding.generation == 6
    assert basket['execution_target'] == old.model_dump(mode='json')
