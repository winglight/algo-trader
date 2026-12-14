"""Exit authorization observes current sources under its existing account lock."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import utc_string
from src.risk_service.options_protection import OptionProtectionRepository, terminal_archive_clock


def test_direct_terminal_archive_uses_sealed_proof_and_fences_newer_facts():
    checked = datetime.now(timezone.utc)
    group = N(order_group_id='group')
    orders = N(groups=[N(active_close=False, order_group=group, resource_version=3)], financial_sequence=5, raw_sequence=8)
    receipt = N(checked_at=utc_string(checked), orders=orders, account=object())
    known = N(order_group=group, resource_version=3)
    details = N(reservation_id=None, orders_evidence=N(financial_sequence=4, raw_sequence=8, groups=[known]))
    now = checked + timedelta(seconds=7)
    assert terminal_archive_clock(details, receipt, same_snapshot=True, now=now) == checked
    with pytest.raises(OptionDomainError, match='TERMINAL_EVIDENCE_STALE'):
        terminal_archive_clock(details, receipt, same_snapshot=False, now=now)
    with pytest.raises(OptionDomainError, match='TERMINAL_EVIDENCE_STALE'):
        terminal_archive_clock(details, receipt, same_snapshot=True, now=checked + timedelta(seconds=16))
    known.resource_version = 4
    with pytest.raises(OptionDomainError, match='TERMINAL_EVIDENCE_CHANGED'):
        terminal_archive_clock(details, receipt, same_snapshot=True, now=now)
    details.reservation_id = 'cash-claim'
    with pytest.raises(OptionDomainError, match='TERMINAL_EVIDENCE_STALE'):
        terminal_archive_clock(details, receipt, same_snapshot=True, now=now)


@pytest.mark.asyncio
@pytest.mark.parametrize('stale', [False, True])
async def test_atomic_close_merges_under_writer_fence_and_saves_authority_once(stale):
    events = []
    @asynccontextmanager
    async def sessions():
        events.append('transaction')
        yield object()
        events.append('commit')
    target = N(broker='IBKR',environment='PAPER',account_id='synthetic')
    original = N(close_authorization=None)
    merged = N(exit_policy_override=N(overnight='ALLOW'))
    final = object()
    authority = N(model_dump=Mock(return_value={'fixture':'authority'}))
    market = N(quotes=[N(contract_id='fixture-contract', as_of='2026-12-14T15:00:00Z')])
    repository = OptionProtectionRepository(N(sessions=sessions, _lock=AsyncMock()))
    repository._read = AsyncMock(return_value=original)
    repository._writer = AsyncMock()
    async def merge(session, details, orders, account):
        assert repository._writer.await_count == 1
        assert details is original and (orders,account) == ('current-orders','current-funds')
        if stale:
            raise OptionDomainError('PROTECTION_EVIDENCE_STALE','Actual source moved backwards')
        return merged
    repository._merge_inputs = AsyncMock(side_effect=merge)
    repository._now = AsyncMock(return_value='original-clock')
    repository._change = Mock(return_value=final)
    repository._save = AsyncMock()
    with patch('src.risk_service.options_protection.build_close_authorization', return_value=authority) as build:
        if stale:
            with pytest.raises(OptionDomainError,match='PROTECTION_EVIDENCE_STALE'):
                await repository.authorize_close('session',target,owner='owner',epoch=1,
                    market=market,inputs=('current-orders','current-funds'))
            repository._save.assert_not_awaited()
            build.assert_not_called()
        else:
            assert await repository.authorize_close('session',target,owner='owner',epoch=1,
                market=market,inputs=('current-orders','current-funds')) is authority
            assert build.call_args.args == (merged,)
            assert build.call_args.kwargs['market_override'] is market
            assert build.call_args.kwargs['now'] == 'original-clock'
            assert repository._change.call_args.kwargs['priced_quote_times'] == {'fixture-contract': market.quotes[0].as_of}
            repository._save.assert_awaited_once()
            assert repository._save.call_args.args[1:] == (final,'CLOSE_PERMIT_ISSUED')
            assert events == ['transaction','commit']
