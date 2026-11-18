"""Orders processes committed receipts even when an independent source is down."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders import options_collector as module
from src.orders.options_collector import OptionJournalCollector
from tests.orders.test_options_ownership_collection_budget import TARGET


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_client', [False, True])
async def test_collect_replays_local_receipts_before_reporting_unavailable_source(monkeypatch, missing_client):
    events = []
    @asynccontextmanager
    async def sessions():
        yield N()
    async def local(*args, **kwargs):
        events.append('local-replay')
        assert kwargs == dict(limit=100, refresh_identity=False)
        return []
    async def remote(*args):
        events.append('remote-source')
        raise OptionDomainError('BROKER_JOURNAL_UNAVAILABLE', 'Source offline', status=503)
    monkeypatch.setattr(module, 'lock_account', AsyncMock())
    client = None if missing_client else N(option_journal_events=AsyncMock(side_effect=remote))
    collector = OptionJournalCollector(sessions, client, None)
    collector.replay = AsyncMock(side_effect=local)
    collector._cursor = AsyncMock(return_value=dict(consumed_sequence=7, replay_sequence=3))
    collector.ingest = AsyncMock()
    with pytest.raises(OptionDomainError, match='BROKER_JOURNAL_UNAVAILABLE'):
        await collector.collect(TARGET)
    expected = ['local-replay'] if missing_client else ['local-replay', 'remote-source']
    assert events == expected
    collector.ingest.assert_not_awaited()


def retained(fact, **overrides):
    return dict(normalized=fact, normalized_hash=digest(fact), native_identity_evidence=None,
        native_identity_evidence_hash=None, source_sequence=2, **overrides)


def legacy_fact():
    return dict(kind='EXECUTION', native_evidence=dict(source='fixture-native', order_id='17',
        native_contract_id='contract-17', local_symbol='option-leg'))


@pytest.mark.asyncio
async def test_one_receipt_missing_remote_identity_stays_pending_while_later_local_fact_applies(monkeypatch):
    session = N(execute=AsyncMock())
    @asynccontextmanager
    async def sessions():
        yield session
    records = {'legacy': retained(legacy_fact()), 'local': retained(dict(kind='STATUS'))}
    originals = deepcopy(records)
    async def lookup(session, sql, params):
        return records[params['id']]
    monkeypatch.setattr(module, 'lock_account', AsyncMock())
    monkeypatch.setattr(module, 'row', lookup)
    monkeypatch.setattr(module, 'rows', AsyncMock(return_value=[
        dict(receipt_id='legacy', receive_sequence=1), dict(receipt_id='local', receive_sequence=2)]))
    client = N(option_journal_events=AsyncMock(side_effect=ConnectionError('Runner offline')))
    collector = OptionJournalCollector(sessions, client, None)
    collector._cursor = AsyncMock(return_value=dict(consumed_sequence=7, replay_sequence=0))
    collector.inbox = N(apply=AsyncMock(return_value=dict(receipt_id='local', processing_state='APPLIED')),
        get=AsyncMock(return_value=dict(receipt_id='legacy', processing_state='PENDING')))
    results = await collector.replay(TARGET)
    assert [result['processing_state'] for result in results] == ['PENDING', 'APPLIED']
    collector.inbox.apply.assert_awaited_once_with(TARGET, 'local')
    client.option_journal_events.assert_awaited_once()
    assert records == originals, 'No raw/normalized facts or identity proof can be fabricated on source failure.'
    writes = [call.args[0] for call in session.execute.await_args_list]
    assert any("NATIVE_IDENTITY_EVIDENCE_PENDING" in sql for sql in writes)
    assert not any('SET consumed_sequence' in sql for sql in writes)


@pytest.mark.asyncio
@pytest.mark.parametrize('conflicting_hash', [False, True])
async def test_local_proof_never_needs_source_and_local_integrity_failure_reaches_inbox(monkeypatch, conflicting_hash):
    @asynccontextmanager
    async def sessions():
        yield N()
    fact = legacy_fact()
    fact['native_evidence'].update(provider_id='ALPACA', order_namespace='fixture', match_candidate='execution')
    original = retained(fact)
    if conflicting_hash:
        original['normalized_hash'] = '0' * 64
    monkeypatch.setattr(module, 'row', AsyncMock(return_value=original))
    client = N(option_journal_events=AsyncMock(side_effect=ConnectionError('offline')))
    collector = OptionJournalCollector(sessions, client, None)
    collector.inbox = N(apply=AsyncMock(return_value=dict(processing_state='QUARANTINED' if conflicting_hash else 'APPLIED')))
    result = await collector._replay_receipt(TARGET, 'retained')
    assert result['processing_state'] == ('QUARANTINED' if conflicting_hash else 'APPLIED')
    collector.inbox.apply.assert_awaited_once_with(TARGET, 'retained')
    client.option_journal_events.assert_not_awaited()


@pytest.mark.asyncio
async def test_catchup_finishes_local_projection_after_a_partially_acquired_source_fails():
    collector = OptionJournalCollector(None, None, None)
    error = OptionDomainError('BROKER_JOURNAL_UNAVAILABLE', 'Source offline', status=503)
    collector.collect = AsyncMock(side_effect=[dict(consumed_sequence=2, observed_runner_head=4), error])
    collector._replay_retained = AsyncMock()
    with pytest.raises(OptionDomainError, match='BROKER_JOURNAL_UNAVAILABLE'):
        await collector.catch_up(TARGET)
    collector._replay_retained.assert_awaited_once_with(TARGET, refresh_identity=False)
    assert all(call.kwargs == dict(project=False) for call in collector.collect.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize('code, status, expected_level', [
    ('OPTION_CONTEXT_REQUIRED', 422, 'INFO'),
    ('BROKER_CONNECTION_UNAVAILABLE', 422, 'WARNING'),
    ('BROKER_CONNECTION_UNAVAILABLE', 503, 'WARNING'),
    ('BROKER_OPTIONS_TRANSPORT_UNAVAILABLE', 503, 'WARNING'),
    ('BROKER_CONNECTION_UNAVAILABLE', 403, 'ERROR'),
    ('ACCOUNT_FEE_CONFLICT', 409, 'ERROR'),
])
async def test_catchup_distinguishes_a_missing_option_connection_from_fee_errors(code, status, expected_level, caplog):
    collector = OptionJournalCollector(None, None, None)
    head = dict(consumed_sequence=2, observed_runner_head=2)
    collector.collect = AsyncMock(return_value=head)
    collector._replay_retained = AsyncMock()
    collector.account_fees = N(collect=AsyncMock(side_effect=OptionDomainError(code, 'Fixture fee source error', status=status)))
    caplog.set_level('INFO', logger=module.__name__)

    assert await collector.catch_up(TARGET) == head
    collector._replay_retained.assert_awaited_once_with(TARGET, refresh_identity=True)
    collector.account_fees.collect.assert_awaited_once_with(TARGET, limit=100)
    record, = caplog.records
    assert record.levelname == expected_level
    assert bool(record.exc_info) == (expected_level == 'ERROR')
    if expected_level != 'ERROR':
        assert code in record.getMessage()


@pytest.mark.asyncio
async def test_cancellation_does_not_start_another_local_financial_pass():
    collector = OptionJournalCollector(None, None, None)
    collector.collect = AsyncMock(side_effect=asyncio.CancelledError())
    collector._replay_retained = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await collector.catch_up(TARGET)
    collector._replay_retained.assert_not_awaited()


@pytest.mark.integration
def test_committed_execution_is_applied_and_raw_hash_preserved_without_runner_transport():
    from src.orders.options_inbox import OptionEventInbox
    from src.orders.options_store import row
    from tests.orders.test_options_groups_mariadb import database, inputs, lots, prepare
    from tests.orders.test_options_inbox_mariadb import execution, staged
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            receipt = await staged(inbox, target, execution(target, command))
            before = await inbox.get(target, receipt, include_raw=True)
            with pytest.raises(OptionDomainError, match='BROKER_JOURNAL_UNAVAILABLE'):
                await OptionJournalCollector(sessions, None, None).collect(target)
            after = await inbox.get(target, receipt, include_raw=True)
            assert after['processing_state'] == 'APPLIED'
            assert after['raw_hash'] == before['raw_hash'] and after['raw_payload'] == before['raw_payload']
            assert len(await lots(sessions, target)) == 1
            async with sessions() as session:
                cursor = await row(session, 'SELECT consumed_sequence FROM option_broker_feed_cursor WHERE account_key=:key',
                    {'key': account_key(target)})
                assert cursor['consumed_sequence'] == 0, 'Local progress cannot invent a source head or consumed event.'
    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_sync_progress_exposes_bounded_native_pending_reasons_without_raw_payload(monkeypatch, caplog):
    @asynccontextmanager
    async def sessions():
        yield N()
    monkeypatch.setattr(module, 'lock_account', AsyncMock())
    monkeypatch.setattr(module, 'row', AsyncMock(return_value={'n': 1}))
    monkeypatch.setattr('src.orders.options_progress.project_progress', AsyncMock())
    page=N(context=TARGET,after_sequence=7,events=[],head_sequence=7)
    collector=OptionJournalCollector(sessions,N(option_journal_events=AsyncMock(return_value=page)),None)
    collector.replay=AsyncMock(return_value=[])
    collector.ingest=AsyncMock(return_value=7)
    collector._cursor=AsyncMock(return_value={'consumed_sequence':7,'replay_sequence':0})
    retained={'receipt_id':'synthetic-native-receipt','processing_state':'RECEIVED','reason':'BROKER_CORRELATION_CONFLICT','source':'IB_OPTION_CALLBACK'}
    collector.inbox=N(pending=AsyncMock(return_value=[retained]),get=AsyncMock(return_value={'raw_payload':b'{"kind":"commissionReport","native_account_ref":"private-account","contract":{"secType":"BAG"},"execution":{"price":99}}'}))
    result=await collector.collect(TARGET)
    from ati_shared_sdk.common.options.broker_journal import JournalSyncReceipt
    assert JournalSyncReceipt.model_validate(result).unresolved_receipts == 1
    assert 'BROKER_CORRELATION_CONFLICT' in caplog.text and 'synthetic-native-receipt' in caplog.text
    collector.inbox.pending.assert_awaited_once_with(TARGET,limit=20)
    assert 'raw_payload' not in str(result)
    assert 'commissionReport' in caplog.text and 'BAG' in caplog.text
    assert 'private-account' not in caplog.text and 'price' not in caplog.text
    await collector.collect(TARGET)
    collector.inbox.get.assert_awaited_once_with(TARGET,'synthetic-native-receipt',include_raw=True)
    assert caplog.text.count('Native option receipt unresolved') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('project', [False, True])
async def test_empty_native_sync_reprojects_retained_group_progress_without_rewriting_receipts(monkeypatch, project):
    session = N()
    @asynccontextmanager
    async def sessions():
        yield session
    lock = AsyncMock()
    refresh = AsyncMock()
    monkeypatch.setattr(module, 'lock_account', lock)
    monkeypatch.setattr(module, 'row', AsyncMock(return_value={'n': 0}))
    monkeypatch.setattr('src.orders.options_progress.project_progress', refresh)
    page = N(context=TARGET, after_sequence=7, events=[], head_sequence=7)
    collector = OptionJournalCollector(sessions, N(option_journal_events=AsyncMock(return_value=page)), None)
    collector.replay = AsyncMock(return_value=[])
    collector.ingest = AsyncMock(return_value=7)
    collector._cursor = AsyncMock(return_value={'consumed_sequence': 7, 'replay_sequence': 0})
    collector.inbox = N(pending=AsyncMock(), stage=AsyncMock(), receive=AsyncMock())
    result = await collector.collect(TARGET, project=project)
    assert result['consumed_sequence'] == result['observed_runner_head'] == 7
    assert not result['has_more'] and result['unresolved_receipts'] == 0
    if project:
        refresh.assert_awaited_once_with(session, TARGET)
    else:
        refresh.assert_not_awaited()
    collector.inbox.pending.assert_not_awaited()
    collector.inbox.stage.assert_not_awaited()
    collector.inbox.receive.assert_not_awaited()
    assert lock.await_count == 2
