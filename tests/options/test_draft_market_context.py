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


@pytest.mark.asyncio
async def test_accepted_selection_can_read_quotes_without_execution_preferences():
    import json
    from pathlib import Path
    from copy import deepcopy
    from src.options_service.market_views import AnalysisMarketContext, quote_frame
    from datetime import datetime, timezone
    spec=json.loads((Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())['plan']['spec']
    basket=dict(resource_version=1,status='DRAFT',draft=None,plan=None,execution_target=spec['execution_target'],
        origin=dict(selection=dict(legs=spec['legs']),bindings=[dict(canonical_id=b['contract_id'],
            broker_contract_id=b['provider_contract_id'],local_symbol=b['local_symbol'],exchange=b['exchange']) for b in spec['bindings']]))
    original=deepcopy(basket)
    service=SimpleNamespace(repository=SimpleNamespace(read=AsyncMock(return_value=basket)),
        guard=SimpleNamespace(guard=AsyncMock()),proposals=SimpleNamespace(market=object()))
    context,_=await frozen_market(service,'accepted','owner',None,1)
    assert isinstance(context,AnalysisMarketContext)
    assert not hasattr(context,'order_policy') and not hasattr(context,'confirmation')
    assert context.plan_version==0 and [leg.model_dump(mode='json') for leg in context.legs]==spec['legs']
    assert quote_frame(context,'provider_native',{},datetime.now(timezone.utc))['display_only']
    assert basket==original
    service.repository.read.assert_awaited_once_with('accepted','owner')
    with pytest.raises(OptionDomainError,match='Refresh the saved analysis draft'):
        await frozen_market(service,'accepted','owner',None,2)
    with pytest.raises(OptionDomainError,match='Refresh the confirmed workspace plan'):
        await frozen_market(service,'accepted','owner','made-up-plan')
