from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.position_limits import PositionQuantityLimits
from src.orders.exposure_providers import ConfiguredCashExposurePlanner


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol,asset',[('MNQ','FUT'),('QQQ','STK'),('MES','FUT'),('NQ','FUT'),('AAPL','STK'),('SPY','STK')])
@pytest.mark.parametrize('modification',[False,True])
async def test_all_ordinary_products_do_not_query_option_cash_budget_or_permissions(symbol,asset,modification):
    planner=object.__new__(ConfiguredCashExposurePlanner)
    planner.position_limits=PositionQuantityLimits('ibkr_paper','PAPER',{'MNQ':1,'QQQ':40})
    planner.policies=N(runner=N(current_option_context=AsyncMock(return_value=N(profile_id='ibkr_paper',environment='PAPER'))),
                       resolve=AsyncMock(side_effect=AssertionError('unrelated option cash policy')))
    submission=N(symbol=symbol,sec_type=asset)
    assert await planner.plan(N(),submission,modification=modification) is None
    planner.policies.resolve.assert_not_awaited()
    planner.policies.runner.current_option_context.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('ownership', [dict(order_source='options'), dict(metrics_owner_id='delivery:round'),
    dict(raw_payload={'delivery_request_ref':'request'})])
async def test_option_owned_stock_delivery_keeps_its_own_admission(ownership):
    from unittest.mock import patch
    from src.orders.exposure_planner import CashExposurePlanner
    planner=object.__new__(ConfiguredCashExposurePlanner)
    submission=N(symbol='AAPL',sec_type='STK',**ownership)
    with patch.object(CashExposurePlanner,'plan',new_callable=AsyncMock,return_value='option-owned') as original:
        assert await planner.plan(N(),submission)=='option-owned'
        original.assert_awaited_once()
