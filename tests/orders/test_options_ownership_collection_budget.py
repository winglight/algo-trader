"""Fresh Account funds must not wait on a recursive auxiliary Account fee read."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, call, patch

import pytest

from ati_shared_sdk.common.options.account_evidence import OrdersOwnershipEvidence
from ati_shared_sdk.common.options.broker_journal import JournalPage, journal_event_id
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from src.orders import options_collector as module
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_ownership_evidence import OptionOwnershipService, OptionOwnershipRepository


TARGET = ExecutionTarget(account_id='account', broker='ALPACA', environment='PAPER',
    profile_id='alpaca_paper', expected_generation=48)


def lagging_native_page():
    event = dict(kind='RAW', sequence=8, created_at='2026-10-26T14:13:42Z',
        raw=dict(receipt_id='fixture-native-receipt', source='fixture', native_event_id=None,
            observed_target=TARGET.model_dump(mode='json'), raw_payload_base64='e30=',
            raw_hash=sha256(b'{}').hexdigest()))
    event['event_id'] = journal_event_id(TARGET, event)
    return JournalPage(context=TARGET, after_sequence=7, head_sequence=9,
        next_sequence=8, has_more=True, events=[event])


@pytest.mark.asyncio
@pytest.mark.parametrize('foreground', [False, True])
async def test_auxiliary_fee_choice_preserves_journal_ingest_replay_and_pending_evidence(monkeypatch, foreground):
    @asynccontextmanager
    async def sessions():
        yield N()

    monkeypatch.setattr(module, 'lock_account', AsyncMock())
    monkeypatch.setattr(module, 'row', AsyncMock(return_value={'n': 2}))
    monkeypatch.setattr('src.orders.options_progress.project_progress', AsyncMock())
    page = JournalPage(context=TARGET, after_sequence=7, head_sequence=7,
        next_sequence=7, has_more=False, events=[])
    client = N(option_journal_events=AsyncMock(return_value=page))
    collector = OptionJournalCollector(sessions, client, None)
    collector._cursor = AsyncMock(return_value={'consumed_sequence': 7, 'replay_sequence': 3})
    collector.ingest = AsyncMock(return_value=7)
    collector.replay = AsyncMock(return_value=[{'processing_state': 'PENDING'}])
    collector.account_fees = N(collect=AsyncMock())
    collector.inbox = N(pending=AsyncMock(return_value=[{'receipt_id':'synthetic-receipt','processing_state':'PENDING','reason':'UNRESOLVED'}]))

    # Worker callers keep the existing default; only foreground reads opt out.
    kwargs = {'collect_account_fees': False} if foreground else {}
    progress = await collector.collect(TARGET, **kwargs)

    collector.ingest.assert_awaited_once_with(page)
    assert collector.replay.await_args_list == [
        call(TARGET, limit=100, refresh_identity=False), call(TARGET, limit=100)]
    collector.inbox.pending.assert_awaited_once_with(TARGET,limit=20)
    assert progress['observed_runner_head'] == 7
    assert not progress['has_more'] and progress['unresolved_receipts'] == 2
    if foreground:
        collector.account_fees.collect.assert_not_awaited()
    else:
        collector.account_fees.collect.assert_awaited_once_with(TARGET, limit=100)


@pytest.mark.asyncio
@pytest.mark.parametrize('pending', [False, True])
async def test_foreground_catchup_keeps_incomplete_ownership_and_existing_fee_proof(pending):
    progress = dict(observed_runner_head=9, has_more=pending, unresolved_receipts=int(pending))
    collector = N(collect=AsyncMock(return_value=progress))
    evidence = OrdersOwnershipEvidence(execution_target=TARGET, checkpoint='ownership',
        as_of='2026-10-26T14:13:42Z', complete=not pending, lots=[],
        allocated_lifecycle_refs=[], allocated_fee_refs=['a' * 64], owned_order_refs=[],
        unresolved_order_refs=['pending-receipt'] if pending else [],
        quality_reasons=['BROKER_JOURNAL_LAG'] if pending else [])
    repository = N(snapshot=AsyncMock(return_value=evidence))
    guard = N(guard=AsyncMock())
    service = OptionOwnershipService(repository, guard, N(), collector)

    result = await service.option_ownership(TARGET)

    assert result is evidence
    assert result.complete is not pending
    assert result.allocated_fee_refs == ['a' * 64]
    assert collector.collect.await_args_list == [
        call(TARGET, limit=100, collect_account_fees=False)] * (5 if pending else 1)
    repository.snapshot.assert_awaited_once_with(TARGET, observed_runner_head=9,
        protection_query=None, research=False)
    guard.guard.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreground_keeps_retained_facts_with_explicit_unknown_source_coverage():
    error = OptionDomainError('BROKER_JOURNAL_UNAVAILABLE', 'Native journal unavailable.', status=503)
    collector = N(collect=AsyncMock(side_effect=error))
    retained = OrdersOwnershipEvidence(execution_target=TARGET, checkpoint='retained',
        as_of='2026-10-26T14:13:42Z', complete=False, lots=[],
        allocated_lifecycle_refs=[], owned_order_refs=['existing-native-order'],
        unresolved_order_refs=[], quality_reasons=['BROKER_JOURNAL_UNAVAILABLE'])
    repository = N(snapshot=AsyncMock(return_value=retained))
    service = OptionOwnershipService(repository, N(guard=AsyncMock()), N(), collector)

    result = await service.option_ownership(TARGET)
    assert result is retained and not result.complete
    assert result.owned_order_refs == ['existing-native-order']
    repository.snapshot.assert_awaited_once_with(TARGET,
        observed_runner_head=None, protection_query=None, research=False)


@pytest.mark.asyncio
async def test_reporting_returns_durable_fills_when_runner_head_is_slow(monkeypatch):
    monkeypatch.setattr('src.orders.options_ownership_evidence.RESEARCH_SOURCE_WAIT_SECONDS', .015)
    retained = object()
    database_started, runner_started = asyncio.Event(), asyncio.Event()

    async def read_snapshot(*_, research_head_task, **__):
        database_started.set()
        await runner_started.wait()
        assert await research_head_task is None
        return retained

    repository = N(snapshot=AsyncMock(side_effect=read_snapshot))
    service = OptionOwnershipService(repository, N(), N())

    async def wait_for_runner(*_, **__):
        runner_started.set()
        await database_started.wait()
        await asyncio.Future()

    monkeypatch.setattr(service, '_observed_head', wait_for_runner)
    query = ProtectionOrdersQuery(context=TARGET, protection_session_id='protection',
        basket_id='basket', round_id='round', plan_hash='a' * 64)
    assert await asyncio.wait_for(service.research_snapshot(query, include_group_history=True), .5) is retained
    task = repository.snapshot.await_args.kwargs['research_head_task']
    repository.snapshot.assert_awaited_once_with(TARGET, observed_runner_head=None,
        protection_query=query, research=True, include_group_history=True, research_head_task=task)


@pytest.mark.asyncio
async def test_connection_change_does_not_invalidate_already_retained_ownership():
    collector = N(collect=AsyncMock(return_value=dict(
        observed_runner_head=9, has_more=False, unresolved_receipts=0)))
    repository = N(snapshot=AsyncMock(return_value=N(complete=True)))
    error = OptionDomainError('EXECUTION_TARGET_CHANGED', 'Generation changed.', status=409)
    guard = N(guard=AsyncMock(side_effect=[None, error]))
    service = OptionOwnershipService(repository, guard, N(), collector)

    assert (await service.option_ownership(TARGET)).complete
    guard.guard.assert_not_awaited()
    repository.snapshot.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['complete', 'pending', 'lag', 'source_unavailable'])
async def test_verified_current_native_head_avoids_only_unnecessary_foreground_replay(state):
    page=JournalPage(context=TARGET,after_sequence=7,head_sequence=7,next_sequence=7,has_more=False,events=[])
    runner=N(option_journal_events=AsyncMock(return_value=page))
    if state=='source_unavailable':
        runner.option_journal_events.side_effect=OptionDomainError('BROKER_JOURNAL_UNAVAILABLE','Source unavailable')
    first=N(complete=state=='complete',quality_reasons=[] if state=='complete' else ['ORDER_EVENTS_UNRESOLVED'])
    final=N(complete=False,quality_reasons=['BROKER_JOURNAL_LAG'])
    repository=N(delivery_cursor=AsyncMock(return_value=7),snapshot=AsyncMock(side_effect=[first,final]))
    collector=N(collect=AsyncMock(return_value=dict(observed_runner_head=8,has_more=False,unresolved_receipts=0)))
    service=OptionOwnershipService(repository,N(),runner,collector)
    result=await service.option_ownership(TARGET)
    runner.option_journal_events.assert_awaited_once()
    if state=='complete':
        assert result is first
        collector.collect.assert_not_awaited()
        repository.snapshot.assert_awaited_once_with(TARGET,observed_runner_head=7,protection_query=None,research=False)
    else:
        collector.collect.assert_awaited_once_with(TARGET,limit=100,collect_account_fees=False)
        assert result is (first if state=='source_unavailable' else final)
        assert not result.complete
        assert repository.snapshot.await_args.kwargs['observed_runner_head']==8


@pytest.mark.asyncio
@pytest.mark.parametrize('pending', [False, True])
async def test_known_native_lag_catches_up_before_one_full_ownership_projection(pending):
    page = lagging_native_page()
    runner = N(option_journal_events=AsyncMock(return_value=page))
    evidence = N(complete=not pending, quality_reasons=['ORDER_EVENTS_UNRESOLVED'] if pending else [])
    repository = N(delivery_cursor=AsyncMock(return_value=7), snapshot=AsyncMock(return_value=evidence))
    # The collector's actual consumed head remains authoritative, including a
    # newer head observed during catch-up. Pending facts never become complete.
    collector = N(collect=AsyncMock(return_value=dict(
        observed_runner_head=11, has_more=False, unresolved_receipts=int(pending))))
    service = OptionOwnershipService(repository, N(), runner, collector)

    result = await service.option_ownership(TARGET)

    assert result is evidence and result.complete is not pending
    repository.snapshot.assert_awaited_once_with(TARGET,
        observed_runner_head=11, protection_query=None, research=False)
    assert collector.collect.await_count == 1
    assert runner.option_journal_events.await_args.args[0].after_sequence == 7


@pytest.mark.asyncio
async def test_concurrent_cursor_progress_still_requires_a_complete_locked_projection():
    page = lagging_native_page()
    runner = N(option_journal_events=AsyncMock(return_value=page))
    evidence = N(complete=True)
    repository = N(delivery_cursor=AsyncMock(side_effect=[7, 10]),
        snapshot=AsyncMock(return_value=evidence))
    collector = N(collect=AsyncMock())
    service = OptionOwnershipService(repository, N(), runner, collector)

    assert await service.option_ownership(TARGET) is evidence

    repository.snapshot.assert_awaited_once_with(TARGET,
        observed_runner_head=9, protection_query=None, research=False)
    collector.collect.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_cursor_is_a_read_not_a_financial_account_lock(monkeypatch):
    session = N()
    @asynccontextmanager
    async def sessions():
        yield session
    lock = AsyncMock()
    monkeypatch.setattr('src.orders.options_ownership_evidence.lock_account', lock)
    repository = OptionOwnershipRepository(sessions)
    repository._cursor = AsyncMock(return_value=7)

    assert await repository.delivery_cursor(TARGET) == 7

    lock.assert_not_awaited()
    repository._cursor.assert_awaited_once()
@pytest.mark.asyncio
async def test_allocation_proofs_share_an_exact_page_and_one_revision_query(monkeypatch):
    from ati_shared_sdk.common.options.account_evidence import AccountFeeEvidence, account_key
    from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
    from ati_shared_sdk.common.options.errors import OptionDomainError
    from src.orders import options_account_fees as fees

    def entry(cursor):
        fee = AccountFeeEvidence(source='fixture', activity_id=f'fee-{cursor}', fee_subtype=None,
            fee_cash='1', currency='USD', effective_at=None, effective_date='2026-12-08',
            broker_execution_id=None, raw_ref=f'raw-{cursor}')
        return dict(cursor=cursor, fee_key=fee.fee_key, fee=fee.model_dump(mode='json'), allocation_status='ALLOCATED')

    items = [entry(1), entry(2)]
    page = dict(execution_target=TARGET.model_dump(mode='json'), checkpoint='a' * 64, fees=items,
        next_cursor=2, has_more=False, source_complete=True, quality_reasons=[])
    rows = []
    for item in items:
        revision = {'fixture_revision': item['cursor']}
        allocation = {'fee_keys': [item['fee_key']], 'revision': revision}
        rows.append(dict(account_key=account_key(TARGET), source_cursor=item['cursor'], fee_key=item['fee_key'],
            fee_payload=canonical_bytes(item['fee']).decode(), fee_hash=digest(item['fee']),
            account_page=canonical_bytes(page).decode(), page_hash=digest(page),
            allocation_payload=canonical_bytes(allocation).decode(), allocation_hash=digest(allocation),
            revision_ref='account-fees:'+digest(allocation), revision_payload=canonical_bytes(revision).decode(),
            revision_hash=digest(revision)))
    select = AsyncMock(return_value=rows)
    monkeypatch.setattr(fees, 'rows', select)
    with patch.object(fees.AccountFeePage, 'model_validate', wraps=fees.AccountFeePage.model_validate) as validate:
        assert await fees.allocated_fee_refs(object(), account_key(TARGET)) == [item['fee_key'] for item in items]
        assert validate.call_count == 1
    assert select.await_count == 1
    rows[1]['revision_hash'] = 'b' * 64
    with pytest.raises(OptionDomainError, match='ACCOUNT_FEE_CONFLICT'):
        await fees.allocated_fee_refs(object(), account_key(TARGET))
