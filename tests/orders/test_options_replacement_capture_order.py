from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.orders.options_terminal import OptionTerminalService, same_round_projection


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [None, 'unrelated', 'working_order', 'remaining_quantity',
                                    'unresolved_order', 'raw_regression', 'stale_journal'])
async def test_close_replace_rechecks_only_the_original_round_under_lock(change):
    now = datetime.now(timezone.utc)
    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    query = N(context=target, protection_session_id='session')
    request = N(query=query, guardian_epoch=1, guardian_instance_id='guardian',
                order_group_id='close', purpose='REPLACE', model_dump=lambda **kw: {})
    group = N(order_group=N(order_group_id='close', status='CANCELED', action='CLOSE'),
              progress_reasons=[], active_close=True)
    before = N(query=query, financial_sequence=1, raw_sequence=1, groups=[group],
               lots=[N(lot_id='lot', reserved_close_contracts=1)], opening_fills=[], opening_fee_revisions=[],
               ownership=N(complete=True, unresolved_order_refs=[], quality_reasons=[], as_of=utc_string(now)))
    after = deepcopy(before)
    if change == 'unrelated':
        after.financial_sequence += 1
        after.raw_sequence += 1
        after.ownership.complete = False
        after.ownership.unresolved_order_refs = ['unrelated']
    if change == 'working_order':
        after.groups[0].order_group.status = 'ACKNOWLEDGED'
    if change == 'remaining_quantity':
        after.lots[0].reserved_close_contracts = 0
    if change == 'unresolved_order':
        after.ownership.unresolved_order_refs = ['close']
    if change == 'raw_regression':
        after.raw_sequence = 0
    if change == 'stale_journal':
        before.ownership.as_of = utc_string(now - timedelta(seconds=6))

    @asynccontextmanager
    async def sessions():
        yield object()

    source = N(sessions=sessions, snapshot=AsyncMock(return_value=after), _cursor=AsyncMock(return_value=0))
    service = OptionTerminalService(N(repository=source, protection_snapshot=AsyncMock(return_value=before)))
    with patch('src.orders.options_terminal.ProtectionReplacementRequest.model_validate', return_value=request), \
         patch('src.orders.options_terminal.lock_account', AsyncMock()), \
         patch('src.orders.options_terminal.OptionWriterLeaseRepository', return_value=N(assert_writer=AsyncMock())), \
         patch('src.orders.options_terminal.row', AsyncMock(return_value={'now': now.replace(tzinfo=None)})), \
         patch('src.orders.options_terminal.terminal_groups', AsyncMock(side_effect=RuntimeError('native facts checked'))) as native:
        if change in {None, 'unrelated'}:
            with pytest.raises(RuntimeError, match='native facts checked'):
                await service.replacement(request)
            assert native.await_args.args[1:] == (after, None)
        else:
            code = {'working_order': 'TERMINAL_ORDERS_UNRESOLVED', 'unresolved_order': 'TERMINAL_ORDERS_UNRESOLVED',
                    'remaining_quantity': 'REPLACEMENT_EVIDENCE_CHANGED', 'raw_regression': 'REPLACEMENT_EVIDENCE_CHANGED',
                    'stale_journal': 'ORDERS_EVIDENCE_STALE'}[change]
            with pytest.raises(OptionDomainError, match=code):
                await service.replacement(request)
            native.assert_not_awaited()


def test_round_projection_tracks_group_and_fill_changes_independently_of_fees():
    before = N(raw_sequence=1, query='query', groups=[N(resource_version=5)], lots=[N(reserved_close_contracts=1)],
               opening_fills=[N(price='1.20')], opening_fee_revisions=[N(revision=1)])
    after = deepcopy(before)
    after.raw_sequence += 1
    assert same_round_projection(before, after)
    after.opening_fee_revisions[0].revision = 2
    assert same_round_projection(before, after)
    for section, field, value in [('groups', 'resource_version', 6), ('opening_fills', 'price', '1.21')]:
        changed = deepcopy(after)
        setattr(getattr(changed, section)[0], field, value)
        assert not same_round_projection(before, changed)
