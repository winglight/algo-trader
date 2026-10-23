"""BUG350: positions use their pinned account, including notification receipts."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from src.risk_service.global_state import GlobalRiskCache
from tests.risk_service.test_account_settings_no_fallback import POLICY, runtime


def payload(account='A', logical=None, pnl=-50):
    result = {'adapter_id': 'ibkr_paper', 'account': account,
              'positions': [{'symbol': 'MNQ', 'position': 1, 'unrealized_pnl': pnl}]}
    if logical:
        result['broker_account_id'] = logical
    return result


async def consume(actor, pubsub, *items):
    async def stream():
        for item in items:
            yield item
    pubsub.listen = AsyncMock(return_value=stream())
    await actor._consume_account_positions('positions')


@pytest.mark.asyncio
@pytest.mark.parametrize('a_limit,expected_closes', [(100, 0), (20, 1)])
async def test_positions_keep_a_policy_when_concurrent_b_repoints_adapter(monkeypatch, a_limit, expected_closes):
    actor, manager, pubsub = runtime()
    cache = actor._cache
    await cache.bind_scope(adapter_id='ibkr_paper', account='A', broker_account_id='a')
    manager.client.values['risk:broker_account:settings:a'] = json.dumps({**POLICY, 'single_trade_max_loss': a_limit})
    manager.client.values['risk:broker_account:settings:b'] = json.dumps({**POLICY, 'single_trade_max_loss': 10 if a_limit == 100 else 100})
    bound_a, bound_b = asyncio.Event(), asyncio.Event()
    original = cache.bind_scope
    async def barrier(**kwargs):
        scope = await original(**kwargs)
        if kwargs['account'] == 'A':
            bound_a.set()
            await bound_b.wait()
        return scope
    monkeypatch.setattr(cache, 'bind_scope', barrier)
    actor._force_close_position = AsyncMock()
    async def concurrent_b():
        await bound_a.wait()
        await cache.bind_scope(adapter_id='ibkr_paper', account='B', broker_account_id='b')
        bound_b.set()
    await asyncio.wait_for(asyncio.gather(consume(actor, pubsub, payload()), concurrent_b()), 2)
    assert actor._force_close_position.await_count == expected_closes


@pytest.mark.asyncio
async def test_adapter_only_read_retains_matching_pinned_identity():
    actor, manager, _ = runtime()
    cache = actor._cache
    scope_a = await cache.bind_scope(adapter_id='ibkr_paper', account='A', broker_account_id='a')
    manager.client.values['risk:broker_account:settings:a'] = json.dumps({**POLICY, 'single_trade_max_loss': 100})
    manager.client.values['risk:broker_account:settings:b'] = json.dumps({**POLICY, 'single_trade_max_loss': 10})
    other = GlobalRiskCache(manager)
    await other.bind_scope(adapter_id='ibkr_paper', account='B', broker_account_id='b')
    assert (await cache.load_settings('ibkr_paper')).single_trade_max_loss == 100
    assert await cache.active_scope() == scope_a
    # An explicit different logical account is still honored, without rebinding.
    assert (await cache.load_settings('ibkr_paper', broker_account_id='b')).single_trade_max_loss == 10
    assert await cache.active_scope() == scope_a


@pytest.mark.asyncio
@pytest.mark.parametrize('record,reason', [(None, 'missing'), ({**POLICY, 'single_trade_max_loss': 'bad'}, 'invalid')])
async def test_positions_only_warn_once_and_recover_without_equity_or_halt_changes(record, reason):
    actor, manager, pubsub = runtime()
    actor._force_close_position = AsyncMock()
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='A', broker_account_id='a')
    await actor._cache.set_daily_halt(True)
    if record is not None:
        manager.client.values['risk:broker_account:settings:a'] = json.dumps(record)
    await consume(actor, pubsub, payload(logical='a'), payload(logical='a'))
    notices = [c.args[1] for c in pubsub.publish.await_args_list if c.args[0] == 'notifications']
    assert len(notices) == 1
    assert notices[0]['metadata']['event'] == 'ACCOUNT_RISK_SETTINGS_REQUIRED'
    assert actor._cache.settings_problem['reason'] == reason
    assert await actor._cache.is_daily_halt()
    actor._force_close_position.assert_not_awaited()
    manager.client.values['risk:broker_account:settings:a'] = json.dumps({**POLICY, 'single_trade_max_loss': 100})
    await consume(actor, pubsub, payload(logical='a'))
    notices = [c.args[1] for c in pubsub.publish.await_args_list if c.args[0] == 'notifications']
    assert len(notices) == 2
    assert notices[-1]['metadata']['event'] == 'ACCOUNT_RISK_SETTINGS_RESTORED'
    assert await actor._cache.is_daily_halt()


@pytest.mark.asyncio
async def test_unbound_actual_account_does_not_borrow_other_accounts_adapter_policy():
    actor, manager, _ = runtime()
    cache = actor._cache
    scope = await cache.bind_scope(adapter_id='ibkr_paper', account='NO_LOGICAL_BINDING')
    other = GlobalRiskCache(manager)
    await other.bind_scope(adapter_id='ibkr_paper', account='B', broker_account_id='b')
    manager.client.values['risk:broker_account:settings:b'] = json.dumps(POLICY)
    assert await cache.load_settings('ibkr_paper') is None
    assert cache.settings_problem['reason'] == 'unbound'
    assert await cache.active_scope() == scope
    # Fresh lookups can still discover the current adapter account.
    assert await GlobalRiskCache(manager).load_settings('ibkr_paper') is not None


@pytest.mark.asyncio
async def test_positions_warning_receipt_stays_on_a_during_b_concurrent_binding(monkeypatch):
    actor, manager, pubsub = runtime()
    cache = actor._cache
    scope_a = await cache.bind_scope(adapter_id='ibkr_paper', account='A', broker_account_id='a')
    bound_a, bound_b = asyncio.Event(), asyncio.Event()
    original = cache.bind_scope
    async def barrier(**kwargs):
        scope = await original(**kwargs)
        if kwargs['account'] == 'A':
            bound_a.set()
            await bound_b.wait()
        return scope
    monkeypatch.setattr(cache, 'bind_scope', barrier)
    b = []
    async def concurrent_b():
        await bound_a.wait()
        b.append(await cache.bind_scope(adapter_id='ibkr_paper', account='B', broker_account_id='b'))
        manager.client.values['risk:broker_account:settings:b'] = json.dumps(POLICY)
        bound_b.set()
    await asyncio.wait_for(asyncio.gather(consume(actor, pubsub, payload()), concurrent_b()), 2)
    assert json.loads(manager.client.values[f'risk:account:settings_notice:{scope_a}'])['reason'] == 'missing'
    assert f'risk:account:settings_notice:{b[0]}' not in manager.client.values
    notices = [c.args[1] for c in pubsub.publish.await_args_list if c.args[0] == 'notifications']
    assert len(notices) == 1 and notices[0]['metadata']['event'] == 'ACCOUNT_RISK_SETTINGS_REQUIRED'
