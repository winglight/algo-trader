from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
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
