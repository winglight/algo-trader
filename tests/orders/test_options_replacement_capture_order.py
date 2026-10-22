from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.orders.options_terminal import OptionTerminalService


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'changed_financials', 'stale_native', 'slow_capture'])
async def test_slow_baseline_precedes_native_capture_without_weakening_freshness_or_locked_sequence(failure):
    now = [datetime.now(timezone.utc)]
    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    query = N(context=target, protection_session_id='session')
    request = N(query=query, guardian_epoch=1, guardian_instance_id='guardian',
                order_group_id='close', purpose='REPLACE', model_dump=lambda **kw: {})
    group = N(order_group=N(order_group_id='close', status='CANCELED', action='CLOSE'),
              progress_reasons=[], active_close=True)
    def evidence():
        return N(query=query, financial_sequence=1, raw_sequence=1, groups=[group],
                 ownership=N(complete=True, unresolved_order_refs=[], as_of=utc_string(now[0]),
                             lots=[], owned_order_refs=[]))
    async def baseline(*args):
        now[0] += timedelta(seconds=6)
        return evidence()
    async def locked(*args, **kwargs):
        now[0] += timedelta(milliseconds=100)
        value = evidence()
        if failure == 'changed_financials':
            value.financial_sequence += 1
        return value
    async def capture(*args, **kwargs):
        now[0] += timedelta(seconds=6 if failure == 'slow_capture' else 0)
        captured = now[0] - timedelta(seconds=6 if failure == 'stale_native' else 0)
        now[0] += timedelta(milliseconds=300)
        def require_fresh(checked):
            require(0 <= (checked-captured).total_seconds() <= 5,
                    'ACCOUNT_SNAPSHOT_STALE', 'Native capture is stale')
        return N(complete=True, require_fresh=require_fresh,
                 ownership=N(lots=[], owned_order_refs=[], as_of=utc_string(now[0])),
                 observation=N(execution_target=target, as_of=utc_string(captured), positions=[]))
    @asynccontextmanager
    async def sessions():
        yield object()
    source = N(sessions=sessions, snapshot=AsyncMock(side_effect=locked), _cursor=AsyncMock(return_value=0))
    service = OptionTerminalService(N(repository=source, protection_snapshot=AsyncMock(side_effect=baseline)),
                                   account=N(snapshot=AsyncMock(side_effect=capture)))
    async def database_time(*args):
        return {'now': now[0].replace(tzinfo=None)}
    with patch('src.orders.options_terminal.ProtectionReplacementRequest.model_validate', return_value=request), \
         patch('src.orders.options_terminal.lock_account', AsyncMock()), \
         patch('src.orders.options_terminal.OptionWriterLeaseRepository', return_value=N(assert_writer=AsyncMock())), \
         patch('src.orders.options_terminal.row', side_effect=database_time), \
         patch('src.orders.options_terminal.terminal_groups', AsyncMock(side_effect=RuntimeError('terminal evidence checked'))):
        if failure in {'changed_financials', 'stale_native'}:
            with pytest.raises(OptionDomainError, match='REPLACEMENT_EVIDENCE_CHANGED' if failure == 'changed_financials'
                               else 'ACCOUNT_SNAPSHOT_STALE'):
                await service.replacement(request)
        else:
            with pytest.raises(RuntimeError, match='terminal evidence checked'):
                await service.replacement(request)
