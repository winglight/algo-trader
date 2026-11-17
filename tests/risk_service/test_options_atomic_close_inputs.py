"""Exit authorization observes current sources under its existing account lock."""
from contextlib import asynccontextmanager
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.options_protection import OptionProtectionRepository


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
    merged = object()
    final = object()
    authority = N(model_dump=Mock(return_value={'fixture':'authority'}))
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
                    market='actual-quote',inputs=('current-orders','current-funds'))
            repository._save.assert_not_awaited()
            build.assert_not_called()
        else:
            assert await repository.authorize_close('session',target,owner='owner',epoch=1,
                market='actual-quote',inputs=('current-orders','current-funds')) is authority
            assert build.call_args.args == (merged,)
            assert build.call_args.kwargs['market_override'] == 'actual-quote'
            assert build.call_args.kwargs['now'] == 'original-clock'
            repository._save.assert_awaited_once()
            assert repository._save.call_args.args[1:] == (final,'CLOSE_PERMIT_ISSUED')
            assert events == ['transaction','commit']
