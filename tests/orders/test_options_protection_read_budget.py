"""Only a real native boundary plus full scoped proof may avoid idle replay."""
import asyncio
from hashlib import sha256
from time import perf_counter
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, call

import pytest

from ati_shared_sdk.common.options.account_evidence import OrdersOwnershipEvidence
from ati_shared_sdk.common.options.broker_journal import JournalPage, journal_event_id
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.protection import ProtectionOrdersEvidence, ProtectionOrdersQuery
from src.orders.options_ownership_evidence import OptionOwnershipService


TARGET = ExecutionTarget(account_id='synthetic-account', broker='IBKR', environment='PAPER',
    profile_id='synthetic-paper', expected_generation=1)
QUERY = ProtectionOrdersQuery(context=TARGET, protection_session_id='synthetic-protection',
    basket_id='synthetic-basket', round_id='synthetic-round', plan_hash='a' * 64)


def page(*, lag=False):
    if not lag:
        return JournalPage(context=TARGET, after_sequence=7, head_sequence=7,
            next_sequence=7, has_more=False, events=[])
    event = dict(kind='RAW', sequence=8, created_at='2026-11-13T19:10:00Z',
        raw=dict(receipt_id='synthetic-late-raw', source='synthetic-source', native_event_id=None,
            observed_target=TARGET.model_dump(mode='json'), raw_payload_base64='e30=',
            raw_hash=sha256(b'{}').hexdigest()))
    event['event_id'] = journal_event_id(TARGET, event)
    return JournalPage(context=TARGET, after_sequence=7, head_sequence=9,
        next_sequence=8, has_more=True, events=[event])


def evidence(*, pending=False):
    ownership = OrdersOwnershipEvidence(execution_target=TARGET, checkpoint='synthetic-ownership',
        as_of='2026-11-13T19:10:00Z', complete=not pending, lots=[], allocated_lifecycle_refs=[],
        allocated_fee_refs=['b' * 64], unresolved_order_refs=['synthetic-late-raw'] if pending else [],
        quality_reasons=['ORDER_EVENTS_UNRESOLVED'] if pending else [])
    body = dict(query=QUERY.model_dump(mode='json'), ownership=ownership.model_dump(mode='json'),
        financial_sequence=2, raw_sequence=7, groups=[], lots=[])
    return ProtectionOrdersEvidence(**body, checkpoint=digest(body))


@pytest.mark.asyncio
async def test_complete_scoped_native_proof_returns_before_a_blocked_idle_collector():
    # A real bounded-time assertion: the obsolete unconditional replay waits
    # forever on a busy source, despite an independently complete scoped proof.
    # No source timestamp is refreshed to manufacture time for a financial send.
    blocker = asyncio.Event()
    async def blocked(*args, **kwargs):
        await blocker.wait()
        raise AssertionError('Complete scoped native proof must not use idle replay')
    result = evidence()
    original = result.model_dump(mode='json')
    repository = N(delivery_cursor=AsyncMock(return_value=7), snapshot=AsyncMock(return_value=result))
    runner = N(option_journal_events=AsyncMock(return_value=page()))
    collector = N(collect=AsyncMock(side_effect=blocked))
    service = OptionOwnershipService(repository, N(), runner, collector)
    started = perf_counter()
    async with asyncio.timeout(0.2):
        assert await service.protection_snapshot(QUERY) is result
    assert perf_counter() - started < 0.2
    assert result.model_dump(mode='json') == original
    repository.snapshot.assert_awaited_once_with(TARGET,
        observed_runner_head=7, protection_query=QUERY, research=False)
    collector.collect.assert_not_awaited()
    assert result.ownership.allocated_fee_refs == ['b' * 64]


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['lag', 'pending', 'unknown_source'])
async def test_scoped_unknown_pending_and_lag_keep_bounded_native_catchup_and_final_verification(state):
    runner = N(option_journal_events=AsyncMock(return_value=page(lag=state == 'lag')))
    if state == 'unknown_source':
        runner.option_journal_events.side_effect = OptionDomainError('BROKER_JOURNAL_UNAVAILABLE', 'synthetic')
    result = evidence(pending=True)
    repository = N(delivery_cursor=AsyncMock(return_value=7), snapshot=AsyncMock(return_value=result))
    collector = N(collect=AsyncMock(side_effect=[
        dict(observed_runner_head=11, has_more=page_index < 4, unresolved_receipts=1)
        for page_index in range(5)]))
    service = OptionOwnershipService(repository, N(), runner, collector)

    assert await service.protection_snapshot(QUERY) is result

    assert not result.ownership.complete
    assert result.ownership.unresolved_order_refs == ['synthetic-late-raw']
    assert collector.collect.await_count == 5
    assert repository.snapshot.await_args == call(TARGET,
        observed_runner_head=11, protection_query=QUERY, research=False)
    assert repository.snapshot.await_count == (2 if state == 'pending' else 1)


@pytest.mark.asyncio
async def test_late_native_raw_after_an_earlier_complete_scoped_read_is_never_hidden():
    complete, pending = evidence(), evidence(pending=True)
    runner = N(option_journal_events=AsyncMock(side_effect=[page(), page(lag=True)]))
    repository = N(delivery_cursor=AsyncMock(return_value=7),
        snapshot=AsyncMock(side_effect=[complete, pending]))
    collector = N(collect=AsyncMock(return_value=dict(
        observed_runner_head=9, has_more=False, unresolved_receipts=1)))
    service = OptionOwnershipService(repository, N(), runner, collector)

    assert await service.protection_snapshot(QUERY) is complete
    assert await service.protection_snapshot(QUERY) is pending

    assert not pending.ownership.complete
    collector.collect.assert_awaited_once()
    assert repository.snapshot.await_args_list == [
        call(TARGET, observed_runner_head=7, protection_query=QUERY, research=False),
        call(TARGET, observed_runner_head=9, protection_query=QUERY, research=False)]


@pytest.mark.asyncio
async def test_scoped_integrity_rejection_is_not_replaced_by_an_empty_complete_view():
    error = OptionDomainError('PROTECTION_SCOPE_CONFLICT', 'synthetic altered query')
    repository = N(delivery_cursor=AsyncMock(return_value=7), snapshot=AsyncMock(side_effect=error))
    collector = N(collect=AsyncMock())
    service = OptionOwnershipService(repository, N(),
        N(option_journal_events=AsyncMock(return_value=page())), collector)
    with pytest.raises(OptionDomainError, match='PROTECTION_SCOPE_CONFLICT'):
        await service.protection_snapshot(QUERY)
    collector.collect.assert_not_awaited()
