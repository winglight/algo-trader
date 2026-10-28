from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest

from src.risk_service.global_state import GlobalRiskRuntime


SCOPE = {'schemaVersion': 'account-order-history.v1', 'adapter_id': 'test',
         'broker_account_id': 'logical-test', 'account_fingerprint': 'a' * 64}
IDENTITY = {**SCOPE, 'schemaVersion': 'account-risk-identity.v2'}


def runtime(pages):
    instance = object.__new__(GlobalRiskRuntime)
    instance._cache = SimpleNamespace(
        bind_active_scope=AsyncMock(), active_scope=AsyncMock(return_value='scope'),
        scope_identity=AsyncMock(return_value=IDENTITY),
        set_trade_evidence_verified=AsyncMock(), set_loss_streak_trades=AsyncMock())
    instance._orders_client = SimpleNamespace(list_orders=AsyncMock(side_effect=pages))
    instance._evaluate_daily_halt = AsyncMock()
    return instance


def page(items):
    return {'items': items, 'account_scope': SCOPE}


@pytest.mark.asyncio
async def test_partial_and_cancelled_fills_are_kept_without_synthetic_status():
    r = runtime([page([
        {'status': 'Submitted', 'filled_quantity': 0, 'realized_pnl': 0},
        {'status': 'Submitted', 'filled_quantity': 1, 'realized_pnl': -5},
        {'status': 'Cancelled', 'filled_quantity': 2, 'realized_pnl': -3},
        {'status': 'Filled', 'realized_pnl': -1},
        {'status': 'Filled', 'filled_quantity': 1, 'realized_pnl': 2},
        {'status': 'Filled', 'filled_quantity': 1, 'realized_pnl': -8},
    ])])
    await r._evaluate_loss_streak_trades()
    r._cache.set_loss_streak_trades.assert_awaited_once_with(3, sequence=ANY)
    r._cache.set_trade_evidence_verified.assert_awaited_once_with(True)
    args = r._orders_client.list_orders.call_args.args[0]
    assert 'status' not in args and 'statuses' not in args
    for field in ('adapter_id', 'broker_account_id', 'account_fingerprint'):
        assert args[field] == SCOPE[field]


@pytest.mark.asyncio
async def test_page_of_unfilled_orders_does_not_truncate_fill_history():
    r = runtime([page([{'status': 'Submitted', 'filled_quantity': 0}] * 100),
                 page([{'status': 'Cancelled', 'filled_quantity': 1, 'realized_pnl': -4}])])
    await r._evaluate_loss_streak_trades()
    calls = r._orders_client.list_orders.call_args_list
    assert [c.args[0]['page'] for c in calls] == [1, 2]
    assert calls[0].args[0]['end'] == calls[1].args[0]['end']
    r._cache.set_loss_streak_trades.assert_awaited_once_with(1, sequence=ANY)


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [RuntimeError('transport failed'),
    {'items': [], 'account_scope': {**SCOPE, 'broker_account_id': 'other'}},
    {'items': None, 'account_scope': SCOPE}])
async def test_failed_or_cross_account_evidence_never_resets_streak(response):
    r = runtime([response])
    await r._evaluate_loss_streak_trades()
    r._cache.set_trade_evidence_verified.assert_awaited_once_with(False)
    r._cache.set_loss_streak_trades.assert_not_awaited()
    r._evaluate_daily_halt.assert_not_awaited()


@pytest.mark.asyncio
async def test_account_switch_during_query_does_not_publish_old_evidence():
    r = runtime([page([{'status': 'Filled', 'realized_pnl': -1}])])
    r._cache.scope_identity.side_effect = [IDENTITY, {**IDENTITY, 'broker_account_id': 'other'}]
    await r._evaluate_loss_streak_trades()
    r._cache.set_loss_streak_trades.assert_not_awaited()
    r._cache.set_trade_evidence_verified.assert_not_awaited()
