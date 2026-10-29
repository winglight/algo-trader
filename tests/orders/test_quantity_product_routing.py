from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.position_limits import PositionQuantityLimits
from src.orders.exposure_providers import ConfiguredCashExposurePlanner


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol,asset',[('MNQ','FUT'),('QQQ','STK')])
async def test_quantity_managed_products_do_not_query_option_cash_budget_or_permissions(symbol,asset):
    planner=object.__new__(ConfiguredCashExposurePlanner)
    planner.position_limits=PositionQuantityLimits('ibkr_paper','PAPER',{'MNQ':1,'QQQ':40})
    planner.policies=N(runner=N(current_option_context=AsyncMock(return_value=N(profile_id='ibkr_paper',environment='PAPER'))),
                       resolve=AsyncMock(side_effect=AssertionError('unrelated option cash policy')))
    submission=N(symbol=symbol,sec_type=asset)
    assert await planner.plan(N(),submission) is None
    planner.policies.resolve.assert_not_awaited()
