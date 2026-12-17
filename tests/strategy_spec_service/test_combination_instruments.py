"""Broker references are opt-in, exact, timestamped and frozen with each job."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker.errors import BrokerConnectionError, BrokerError
from src.strategy_spec_service.combination_instruments import CURRENT_REFERENCE, ReplayInstrumentReferences
from src.strategy_spec_service.combination_refresh import ReportInputsUnavailable
from src.strategy_spec_service.combination_reports import CombinationReports
from tests.strategy_spec_service.test_combination_refresh import service, SESSION
from tests.strategy_spec_service.test_combination_engine import fixture
from tests.strategy_spec_service.test_combination_jobs import Database, enqueue, result

NOW = datetime(2026, 11, 4, 4, tzinfo=timezone.utc)
CONTRACT = {'conId': 1, 'symbol': 'A', 'secType': 'STK', 'currency': 'USD'}


@pytest.mark.asyncio
async def test_real_broker_response_is_timestamped_and_shared_only_within_calculation():
    broker = SimpleNamespace(request_contract_details=AsyncMock(return_value=[{'contract': CONTRACT, 'minTick': .005}]))
    refs = ReplayInstrumentReferences(broker, clock=lambda: NOW)
    first = await refs.resolve(contract=CONTRACT, instrument_id='conid:1', reference_request='intent-1')
    assert first['observedAt'] == NOW.isoformat()
    assert first['historicalValidity'] == 'not-attested' and first['tickSize'] == .005
    first['tickSize'] = 10
    second = await refs.resolve(contract=CONTRACT, instrument_id='conid:1', reference_request='intent-1')
    assert second['tickSize'] == .005 and broker.request_contract_details.await_count == 1
    await refs.resolve(contract=CONTRACT, instrument_id='conid:1', reference_request='intent-2')
    assert broker.request_contract_details.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('detail', [[], [{'contract': {**CONTRACT, 'conId': 2}, 'minTick': .01}],
                                    [{'contract': CONTRACT, 'minTick': 0}]])
async def test_missing_or_wrong_identity_never_becomes_a_reference(detail):
    refs = ReplayInstrumentReferences(SimpleNamespace(request_contract_details=AsyncMock(return_value=detail)))
    with pytest.raises(ReportInputsUnavailable, match='REFERENCE_INVALID'):
        await refs.resolve(contract=CONTRACT, instrument_id='conid:1', reference_request='intent')


@pytest.mark.asyncio
@pytest.mark.parametrize(('error', 'code'), [
    (BrokerError('No unique contract', code='broker_contract_qualification_unresolved'),
     'REPORT_INSTRUMENT_REFERENCE_UNRESOLVED'),
    (BrokerConnectionError('Temporarily disconnected'), 'REPORT_INSTRUMENT_REFERENCE_UNAVAILABLE'),
])
async def test_broker_identity_refusal_is_distinct_from_transport_unavailability(error, code):
    refs = ReplayInstrumentReferences(SimpleNamespace(request_contract_details=AsyncMock(side_effect=error)))
    with pytest.raises(ReportInputsUnavailable, match=code):
        await refs.resolve(contract=CONTRACT, instrument_id='conid:1', reference_request='intent')


@pytest.mark.asyncio
async def test_explicit_current_reference_reaches_kernel_without_backdating(monkeypatch):
    engine, args, client = await fixture(monkeypatch)
    observed = datetime.fromisoformat(args['calendar']['sessionClose'])
    args['instrument_spec'].update(observedAt=observed.isoformat(), usagePolicy=CURRENT_REFERENCE,
                                   historicalValidity='not-attested', referenceRequest='intent')
    prepared = await engine.prepare_instance(**args)
    assert prepared.manifest['instrument']['metadataEvidence']['observedAt'] == observed.isoformat()
    assert prepared.manifest['instrument']['metadataEvidence']['historicalValidity'] == 'not-attested'
    assert client.fetch_historical.await_count == 1
    args['instrument_spec']['observedAt'] = (engine.clock()+timedelta(days=1)).isoformat()
    with pytest.raises(ReportInputsUnavailable, match='NOT_CAUSAL'):
        await engine.prepare_instance(**args)


@pytest.mark.asyncio
async def test_fallback_requires_saved_policy_and_ready_job_reuses_frozen_reference():
    refresh, row, _ = await service(selected=True)
    resolver = SimpleNamespace(resolve=AsyncMock(side_effect=lambda **kw: {
        'instrumentId': kw['instrument_id'], 'usagePolicy': CURRENT_REFERENCE, 'tickSize': .005,
        'observedAt': NOW.isoformat(), 'historicalValidity': 'not-attested', 'referenceRequest':'intent'}))
    refresh.instrument_references = resolver
    refresh.jobs.published_instrument_references = AsyncMock(return_value={})
    prepare = refresh.engine.prepare_instance = AsyncMock(side_effect=refresh.engine.prepare_instance)
    strict = await refresh.prepare_day(row, SESSION)
    resolver.resolve.assert_not_awaited()
    assert all(call.kwargs['instrument_spec'] is None for call in prepare.await_args_list)
    row['instrument_spec_policy'] = CURRENT_REFERENCE
    await refresh.prepare_day(row, SESSION, frozen_inputs={'phase': 'REPLAN_REQUEST'})
    resolver.resolve.assert_not_awaited()  # Old queued work keeps its original strict policy.
    prepared = await refresh.prepare_day(row, SESSION, frozen_inputs={
        'instrumentSpecPolicy': CURRENT_REFERENCE, 'instrumentReferenceRequest': 'intent'})
    assert resolver.resolve.await_count == 3
    repeated = await refresh.prepare_day(row, SESSION, frozen_inputs=json.loads(json.dumps(prepared.manifest)))
    assert repeated.manifest == prepared.manifest and resolver.resolve.await_count == 3
    assert strict.selection == prepared.selection


@pytest.mark.asyncio
async def test_recalculation_reuses_published_same_day_reference_with_original_provenance():
    db = Database()
    original = {'instrumentId': 'conid:1', 'usagePolicy': CURRENT_REFERENCE, 'tickSize': .01,
                'observedAt': NOW.isoformat(), 'historicalValidity': 'not-attested',
                'referenceRequest': 'original'}
    manifest = {'instrumentReferences': {'conid:1': original}}
    await enqueue(db, manifest)
    job = await db.repo.claim()
    assert await db.repo.published_instrument_references('c', SESSION.session_date, 'frozen') == {}
    await db.repo.complete(job, result(job))
    # A change to upstream capital can invalidate the published PnL and move the job
    # out of COMPLETE, while the accepted broker observation remains immutable.
    db.conn.execute("UPDATE report_combination_jobs SET state='WAITING_DATA'")
    assert await db.repo.published_instrument_references('c', SESSION.session_date, 'other') == {}
    assert await db.repo.published_instrument_references('c', SESSION.session_date + timedelta(days=1), 'frozen') == {}

    refresh, row, _ = await service(selected=True)
    refresh.jobs = db.repo
    resolver = AsyncMock(side_effect=lambda **kwargs: {**original, 'instrumentId': kwargs['instrument_id']})
    refresh.instrument_references = SimpleNamespace(resolve=resolver)
    prepared = await refresh.prepare_day(row, SESSION, frozen_inputs={
        'instrumentSpecPolicy': CURRENT_REFERENCE, 'instrumentReferenceRequest': 'new'})
    reused = prepared.manifest['instrumentReferences']['conid:1']
    assert reused == {**original, 'reusedFromJobId': job['job_id']}
    assert [call.kwargs['instrument_id'] for call in resolver.await_args_list] == ['conid:2', 'conid:3']


@pytest.mark.asyncio
async def test_policy_save_is_scoped_idempotent_and_does_not_start_calculation():
    db = Database()
    db.conn.execute("ALTER TABLE report_combinations ADD COLUMN instrument_spec_policy TEXT DEFAULT 'historical-only'")
    refresh = SimpleNamespace(wake=AsyncMock())
    reports = CombinationReports(db.repo, refresh_service=refresh)
    reports.get = AsyncMock(return_value={'comboId': 'c'})
    await reports.set_instrument_policy('c', CURRENT_REFERENCE, 1)
    assert db.one('report_combinations')['instrument_spec_policy'] == CURRENT_REFERENCE
    assert db.one('report_combinations')['revision'] == 2
    await reports.set_instrument_policy('c', CURRENT_REFERENCE, 1)
    assert db.one('report_combinations')['revision'] == 2
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 0
    refresh.wake.assert_not_called()
    with pytest.raises(ValueError, match='OPERATION_CONFLICT'):
        await reports.set_instrument_policy('c', 'historical-only', 1)


def test_published_day_exposes_reference_time_without_claiming_historical_validity():
    days = CombinationReports._public_days([{'session_date':'2026-11-03','state':'COMPLETE','reason':None,
        'instrument_references_json':json.dumps({'conid:1':{'instrumentId':'conid:1','symbol':'A',
          'tickSize':.005,'observedAt':NOW.isoformat(),'source':'broker-contract-details',
          'usagePolicy':CURRENT_REFERENCE,'historicalValidity':'not-attested'}})}])
    assert days[0]['instrumentReferences'][0]['observedAt'] == NOW.isoformat()
    assert days[0]['instrumentReferences'][0]['historicalValidity'] == 'not-attested'
