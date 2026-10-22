import asyncio
from types import SimpleNamespace as N
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.risk_service.options_guardian import OptionGuardian
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'account', 'market'])
async def test_exit_collects_independent_sources_concurrently_and_joins_failed_reads(failure):
    started = {source: asyncio.Event() for source in ('account', 'market')}
    finished = []
    original_account_clock = utc_string(datetime.now(timezone.utc))
    account = N(complete=True, blocking_reasons=[], observation=N(as_of=original_account_clock), require_fresh=Mock())
    original_expiry = utc_string(datetime.now(timezone.utc) + timedelta(minutes=1))
    market = N(expires_at=original_expiry)

    async def read(source, result):
        started[source].set()
        await started['market' if source == 'account' else 'account'].wait()
        await asyncio.sleep(0)
        finished.append(source)
        if failure == source:
            raise RuntimeError(source + ' failed')
        return result

    target = object()
    details = N(session=N(execution_target=target, protection_session_id='session', round_id='round',
                          plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
                          entry_policy=N(max_leg_skew_ms=1000)))
    repository = N(record_inputs=AsyncMock(return_value=details), evaluate=AsyncMock())
    orders = N(protection_snapshot=AsyncMock(return_value=object()))
    async def account_read(*a, **kw):
        return await read('account', account)
    async def market_read(*a):
        return await read('market', market)
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian',
        account=N(snapshot=AsyncMock(side_effect=account_read)),
        market=N(snapshot=AsyncMock(side_effect=market_read)))
    guardian.underlying_input = AsyncMock(return_value=None)
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), \
         patch('src.risk_service.options_guardian.OptionMarketQuery'):
        async with asyncio.timeout(2):
            if failure:
                with pytest.raises(RuntimeError, match=failure + ' failed'):
                    await guardian.exit_inputs(details)
            else:
                assert await guardian.exit_inputs(details) == (details, market)
    assert set(finished) == {'account', 'market'}
    if failure:
        orders.protection_snapshot.assert_not_awaited()
        repository.record_inputs.assert_not_awaited()
        repository.evaluate.assert_not_awaited()
    else:
        guardian.account.snapshot.assert_awaited_once_with(target, refresh=True)
        repository.record_inputs.assert_awaited_once_with(orders.protection_snapshot.return_value, account,
                                                       owner='guardian', epoch=2)
        repository.evaluate.assert_not_awaited()
        assert account.observation.as_of == original_account_clock
        assert market.expires_at == original_expiry


@pytest.mark.asyncio
async def test_slow_exit_inputs_recollect_sources_once_without_changing_original_clocks():
    now = datetime.now(timezone.utc)
    old_quote = N(expires_at=utc_string(now - timedelta(seconds=1)))
    new_quote = N(expires_at=utc_string(now + timedelta(seconds=5)))
    old_account = N(require_fresh=Mock(side_effect=OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'slow quote')))
    new_account = N(complete=True, blocking_reasons=[], observation=N(as_of=utc_string(now)))
    target = object()
    details = N(session=N(execution_target=target, protection_session_id='session', round_id='round',
                          plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
                          entry_policy=N(max_leg_skew_ms=1000)))
    repository = N(record_inputs=AsyncMock(return_value=details), evaluate=AsyncMock())
    guardian = OptionGuardian(repository, orders=N(protection_snapshot=AsyncMock(return_value=object())),
        account=N(snapshot=AsyncMock(side_effect=[old_account, new_account])),
        market=N(snapshot=AsyncMock(side_effect=[old_quote, new_quote])), instance_id='guardian')
    guardian.underlying_input = AsyncMock(return_value=None)
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), \
         patch('src.risk_service.options_guardian.OptionMarketQuery'):
        assert await guardian.exit_inputs(details) == (details, new_quote)
    assert guardian.account.snapshot.await_count == guardian.market.snapshot.await_count == 2
    assert repository.record_inputs.await_args.args[1] is new_account
    repository.evaluate.assert_not_awaited()
    assert old_quote.expires_at == utc_string(now - timedelta(seconds=1))


@pytest.mark.asyncio
@pytest.mark.parametrize('retained', [False, True])
async def test_close_freezes_the_captured_quote_once_and_never_reprices_an_ambiguous_retained_command(retained):
    command, market, target = object(), object(), object()
    details = N(close_authorization=object() if retained else None,
                session=N(protection_session_id='session', execution_target=target, guardian_epoch=2))
    authority = N(command=command)
    repository = N(get=AsyncMock(return_value=details), authorize_close=AsyncMock(return_value=authority))
    orders = N(submit_group=AsyncMock(return_value='accepted'))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.exit_inputs = AsyncMock(return_value=(details, market))
    assert await guardian.close(details) == 'accepted'
    repository.authorize_close.assert_awaited_once_with('session', target, owner='guardian', epoch=2,
                                                      market=None if retained else market)
    orders.submit_group.assert_awaited_once_with(command)
    if retained:
        guardian.exit_inputs.assert_not_awaited()
    else:
        guardian.exit_inputs.assert_awaited_once_with(details)


@pytest.mark.asyncio
async def test_exit_reprices_an_unfrozen_close_after_reconciliation_consumes_its_quote_window():
    now = datetime.now(timezone.utc)
    short = N(expires_at=utc_string(now+timedelta(seconds=1)))
    fresh = N(expires_at=utc_string(now+timedelta(seconds=5)))
    account = N(complete=True, blocking_reasons=[], observation=N(as_of=utc_string(now)), require_fresh=Mock())
    details = N(session=N(execution_target=object(), protection_session_id='session', round_id='round',
                          plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
                          entry_policy=N(max_leg_skew_ms=1000)))
    repository = N(record_inputs=AsyncMock(return_value=details), evaluate=AsyncMock())
    guardian = OptionGuardian(repository, orders=N(protection_snapshot=AsyncMock(return_value=object())),
        account=N(snapshot=AsyncMock(return_value=account)),
        market=N(snapshot=AsyncMock(side_effect=[short, fresh])), instance_id='guardian')
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), \
         patch('src.risk_service.options_guardian.OptionMarketQuery'):
        assert await guardian.exit_inputs(details) == (details, fresh)
    assert guardian.market.snapshot.await_count == 2
    assert short.expires_at == utc_string(now+timedelta(seconds=1))
    repository.evaluate.assert_not_awaited()
