from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.orders.options_terminal import OptionTerminalService, same_reconciliation_projection


def wire(value):
    if isinstance(value, N):
        return {key: wire(item) for key, item in vars(value).items() if key != 'model_dump'}
    if isinstance(value, list):
        return [wire(item) for item in value]
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'duplicate_raw', 'changed_financials', 'changed_group',
                                    'changed_allocation', 'unresolved_raw', 'raw_regression',
                                    'stale_native', 'slow_capture'])
async def test_slow_baseline_precedes_native_capture_without_weakening_freshness_or_locked_sequence(failure):
    now = [datetime.now(timezone.utc)]
    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    query = N(context=target, protection_session_id='session')
    request = N(query=query, guardian_epoch=1, guardian_instance_id='guardian',
                order_group_id='close', purpose='REPLACE', model_dump=lambda **kw: {})
    group = N(order_group=N(order_group_id='close', status='CANCELED', action='CLOSE',
                            legs=[N(contract_id='fixture-contract')]),
              progress_reasons=[], active_close=True)
    def evidence():
        result = N(query=query, financial_sequence=1, raw_sequence=1, groups=[deepcopy(group)],
                 checkpoint='observed', lots=[N(lot_id='lot', reserved_close_contracts=1)],
                 ownership=N(complete=True, unresolved_order_refs=[], quality_reasons=[], as_of=utc_string(now[0]),
                             lots=[], owned_order_refs=[]))
        result.model_dump = lambda **kw: wire(result)
        return result
    async def baseline(*args):
        now[0] += timedelta(seconds=6)
        return evidence()
    async def locked(*args, **kwargs):
        now[0] += timedelta(milliseconds=100)
        value = evidence()
        if failure == 'changed_financials':
            value.financial_sequence += 1
        if failure in {'duplicate_raw', 'changed_group', 'changed_allocation', 'unresolved_raw'}:
            value.raw_sequence += 1
            value.checkpoint = 'new-observation'
        if failure == 'changed_group':
            value.groups[0].order_group.status = 'REJECTED'
        if failure == 'changed_allocation':
            value.lots[0].reserved_close_contracts = 0
        if failure == 'unresolved_raw':
            value.ownership.complete = False
            value.ownership.unresolved_order_refs = ['close']
        if failure == 'raw_regression':
            value.raw_sequence = 0
        return value
    async def capture(*args, **kwargs):
        now[0] += timedelta(seconds=6 if failure == 'slow_capture' else 0)
        captured = now[0] - timedelta(seconds=6 if failure == 'stale_native' else 0)
        now[0] += timedelta(milliseconds=300)
        def require_fresh(checked, *, contract_ids):
            assert contract_ids == {'fixture-contract'}
            require(0 <= (checked-captured).total_seconds() <= 5,
                    'ACCOUNT_SNAPSHOT_STALE', 'Native capture is stale')
        return N(complete=True, require_fresh=require_fresh,
                 ownership=N(lots=[], owned_order_refs=[], as_of=utc_string(now[0])),
                 unallocated_lifecycle=[], observation=N(execution_target=target, as_of=utc_string(captured),
                    positions=[], positions_complete=True, lifecycle_events=[]))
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
        if failure in {'changed_financials', 'changed_group', 'changed_allocation', 'raw_regression',
                       'unresolved_raw', 'stale_native'}:
            code = ('ACCOUNT_SNAPSHOT_STALE' if failure == 'stale_native' else
                    'TERMINAL_ORDERS_UNRESOLVED' if failure == 'unresolved_raw' else 'REPLACEMENT_EVIDENCE_CHANGED')
            with pytest.raises(OptionDomainError, match=code):
                await service.replacement(request)
        else:
            with pytest.raises(RuntimeError, match='terminal evidence checked'):
                await service.replacement(request)


def test_duplicate_raw_frames_do_not_hide_versions_fills_fees_or_owned_source_changes():
    before = N(raw_sequence=1)
    baseline = dict(financial_sequence=4, raw_sequence=1, checkpoint='old',
                    groups=[dict(resource_version=5)], lots=[dict(reserved_close_contracts=1)],
                    opening_fills=[dict(price='1.20')], opening_fee_revisions=[dict(revision=1)],
                    ownership=dict(as_of='old', checkpoint='old', complete=True,
                                   lots=[dict(source_ref='original')], owned_order_refs=['native']))
    before.model_dump = lambda **kw: deepcopy(baseline)
    changed = deepcopy(baseline)
    changed.update(raw_sequence=2, checkpoint='new')
    changed['ownership'].update(as_of='new', checkpoint='new')
    after = N(raw_sequence=2, model_dump=lambda **kw: deepcopy(changed))
    assert same_reconciliation_projection(before, after)
    for section, field, value in [('groups', 'resource_version', 6), ('opening_fills', 'price', '1.21'),
                                  ('opening_fee_revisions', 'revision', 2)]:
        candidate = deepcopy(changed)
        candidate[section][0][field] = value
        after.model_dump = lambda **kw: deepcopy(candidate)
        assert not same_reconciliation_projection(before, after)
    changed['ownership']['lots'][0]['source_ref'] = 'different'
    after.model_dump = lambda **kw: deepcopy(changed)
    assert not same_reconciliation_projection(before, after)
