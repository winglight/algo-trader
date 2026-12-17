"""Offline end-to-end orchestration with immutable scan API and fake pure runner."""
import asyncio
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ati_shared_sdk.common.schemas import StrategyPackageBundle
from ati_shared_sdk.common.screener_report_replay import (
    ARCHIVE_VERSION, ReportScanPlan, ScanEvidenceError, ScanRow,
    archive_scan_revision, payload_hash, scan_revision_to_payload,
)
from ati_shared_sdk.common.workflow_storage_encryption import InlineAesGcmJsonStorageCodec, WorkflowEncryptionSettings
from src.strategy_spec_service.combination_calendar import CashSession
from src.strategy_spec_service.combination_jobs import input_digest
from src.strategy_spec_service.combination_refresh import CombinationRefreshService, ReportInputsUnavailable, ReportReplayCapability

from tests.strategy_spec_service.test_combination_input_queue import InputQueueDatabase

UTC = timezone.utc
DAY = date(2026, 10, 16)
OPEN = datetime(2026, 10, 16, 13, 30, tzinfo=UTC)
CLOSE = OPEN + timedelta(hours=6, minutes=30)
SESSION = CashSession(DAY, OPEN, CLOSE, 'test-version', 'calendar-hash')
EXECUTION = {'flattenAtEnd': True}


def bundle():
    return StrategyPackageBundle.model_validate({
        'manifest': {}, 'normalizedSpec': {'metadata': {'workflowId': 'w', 'name': 'Strategy'}, 'specHash': 'spec'},
        'releaseMetadata': {'packageKey': 'p', 'versionLabel': '1', 'specHash': 'spec',
                            'compilerVersion': '1', 'exportedAt': '2026-10-15', 'exportedBy': 'test'},
    })


def archived_day(selected=False):
    definition = {'id': 's', 'runtime': {'timezone': 'America/New_York', 'sessionStart': '09:30',
                                        'sessionEnd': '16:00', 'scanIntervalSeconds': 300}}
    plan = ReportScanPlan.freeze(definition, definition_hash=payload_hash(definition), session_date=DAY)
    scans = []
    for minute in range(0, 390, 5):
        slot = OPEN + timedelta(minutes=minute)
        rows = tuple(ScanRow.from_values(instrument_id=f'conid:{i}', symbol=f'S{i}', rank=i,
                                         eligible=True, fields={}, contract={'secType': 'STK', 'conId': i})
                     for i in range(1, 4)) if selected else ()
        scan = archive_scan_revision(screener_id='s', definition_hash=plan.definition_hash,
            logical_scan_id=plan.logical_scan_id(slot), revision=1, scheduled_at=slot,
            observed_at=slot + timedelta(seconds=1), available_at=slot + timedelta(seconds=2),
            source_snapshot_id=f'source-{minute}', source_observed_at=slot,
            source_valid_until=slot + timedelta(minutes=5), expected_row_count=len(rows), rows=rows,
            complete_replace=True)
        scans.append(scan_revision_to_payload(scan))
    return {'archiveVersion': ARCHIVE_VERSION, 'screenerId': 's', 'definitionHash': plan.definition_hash,
            'sessionDate': DAY.isoformat(), 'plan': plan.to_payload(), 'planHash': plan.content_hash, 'scans': scans}


class Engine:
    def __init__(self):
        self.thread_ids = []
        self.runs = 0
    def capability(self, bundle, execution):
        return ReportReplayCapability(True, engine_digest='engine')
    async def prepare_instance(self, **kwargs):
        return SimpleNamespace(manifest={'symbol': kwargs['symbol'], 'dataHash': 'bars-v1'})
    def run_prepared(self, instance, *, cancelled):
        self.thread_ids.append(threading.get_ident())
        self.runs += 1
        return {'complete': True, 'engineDigest': 'engine', 'tradeCount': 1, 'netRealizedPnl': '2.15', 'grossRealizedPnl': '3.15', 'fees': '1'}


@pytest.mark.asyncio
async def test_preparation_only_passes_same_instrument_published_checkpoints():
    coordinator, row, *_ = await service(selected=True)
    coordinator.engine.supports_feature_checkpoints = True
    checkpoint = {'state': 'opaque-derived-SDK-state'}
    coordinator.jobs.latest_feature_checkpoints = AsyncMock(return_value={'conid:1': checkpoint})
    prepare = coordinator.engine.prepare_instance = AsyncMock(side_effect=coordinator.engine.prepare_instance)
    day = await coordinator.prepare_day(row, SESSION)
    assert len(day.instances) == 3
    coordinator.jobs.latest_feature_checkpoints.assert_awaited_once_with('c', DAY, 'frozen', 'engine')
    assert [call.kwargs['feature_checkpoint'] for call in prepare.await_args_list] == [checkpoint, None, None]
    assert all(call.kwargs['history_anchor'] == coordinator._history_anchor(row) for call in prepare.await_args_list)


async def service(*, selected=False, encrypted=False, engine=True):
    archive = archived_day(selected)
    codec = InlineAesGcmJsonStorageCodec(master_key=b'x' * 32)
    stored = await codec.encode_json_for_storage(bundle().model_dump(mode='json', by_alias=True),
             settings=WorkflowEncryptionSettings(enabled=encrypted), context_id='c', ref_kind='report-combination-bundle')
    row = {'combo_id': 'c', 'screener_id': 's', 'snapshot_hash': 'frozen', 'auto_update': 1,
           'history_start': DAY, 'created_at': OPEN,
           'snapshot_json': json.dumps({'specHash': 'spec', 'definitionHash': archive['definitionHash'],
                'execution': EXECUTION, 'ruleVersion': 'screener-combination.v1',
                'selection': {'cadenceMinutes': 20, 'minAppearances': 3, 'dailyLimit': 3}}),
           'bundle_storage_json': json.dumps(asdict(stored))}
    repo = SimpleNamespace(session_factory=lambda: None, _bundle_storage_codec=codec,
                           fetch_all=AsyncMock(return_value=[row]), fetch_one=AsyncMock(return_value=row))
    client = SimpleNamespace(request=AsyncMock(return_value=httpx.Response(200, json=archive)))
    calendar = SimpleNamespace(session=AsyncMock(return_value=SESSION))
    result = CombinationRefreshService(repo, screeners_client=client, engine=Engine() if engine else None,
                                       calendar=calendar, clock=lambda: CLOSE+timedelta(minutes=5),
                                       input_queue=InputQueueDatabase().queue())
    result._archived_dates = AsyncMock(return_value=[DAY])
    result.jobs = SimpleNamespace(enqueue=AsyncMock(), complete=AsyncMock(), fail=AsyncMock(), heartbeat=AsyncMock(), current_inputs=AsyncMock(return_value={}), request_result=AsyncMock(return_value=None), published_day_input=AsyncMock(return_value={}))
    return result, row, archive


@pytest.mark.asyncio
async def test_encrypted_frozen_bundle_uses_envelope_not_reference_uri():
    svc, row, _ = await service(encrypted=True)
    assert (await svc.frozen_bundle(row)).normalized_spec.spec_hash == 'spec'
    snapshot = json.loads(row['snapshot_json'])
    snapshot['specHash'] = 'changed'
    with pytest.raises(ReportInputsUnavailable, match='HASH_MISMATCH'):
        await svc.frozen_bundle({**row, 'snapshot_json': json.dumps(snapshot)})


@pytest.mark.asyncio
async def test_no_engine_fails_closed_and_starts_no_tasks():
    svc, row, _ = await service(engine=False)
    assert not (await svc.capability_for_combination(row)).available
    svc.start()
    assert svc._tasks == []
    await svc.schedule_once()
    svc.jobs.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_complete_empty_proof_publishes_zero_without_running_strategy():
    svc, row, _ = await service()
    prepared = await svc.prepare_day(row, SESSION)
    job = {'job_id': 'j', 'combo_id': 'c', 'session_date': DAY, 'lease_token': 'lease',
           'input_hash': input_digest(prepared.manifest)}
    await svc.run_claimed(job)
    result = svc.jobs.complete.call_args.args[1]
    assert result.state == 'COMPLETE_NO_SELECTION' and result.net_pnl == 0
    assert svc.engine.runs == 0
    svc.jobs.fail.assert_not_called()


@pytest.mark.asyncio
async def test_three_independent_instances_execute_off_event_loop_and_commit_once():
    svc, row, _ = await service(selected=True)
    prepared = await svc.prepare_day(row, SESSION)
    assert len(prepared.instances) == 3
    assert all(item.selected_at == OPEN+timedelta(minutes=20) for item in prepared.selection.selections)
    job = {'job_id': 'j', 'combo_id': 'c', 'session_date': DAY, 'lease_token': 'lease',
           'input_hash': input_digest(prepared.manifest)}
    await svc.run_claimed(job)
    result = svc.jobs.complete.call_args.args[1]
    assert str(result.net_pnl) == '6.45' and result.trade_count == 3
    assert svc.engine.runs == 3 and set(svc.engine.thread_ids) != {threading.get_ident()}
    svc.jobs.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_incomplete_or_changed_plan_is_never_zero_and_never_runs():
    svc, row, archive = await service()
    archive['scans'] = archive['scans'][1:]
    svc.screeners.request.return_value = httpx.Response(200, json=archive)
    await svc.schedule_once()
    svc.jobs.enqueue.assert_not_awaited()  # Missing proof is excluded before queue admission.
    assert svc.engine.runs == 0
    archive['planHash'] = 'bad'
    with pytest.raises(ReportInputsUnavailable, match='PLAN_MISMATCH'):
        svc._selection(row, SESSION, archive)


@pytest.mark.asyncio
async def test_changed_input_supersedes_without_running_or_publishing_old_job():
    svc, row, _ = await service(selected=True)
    await svc.run_claimed({'job_id': 'j', 'combo_id': 'c', 'session_date': DAY,
                          'lease_token': 'lease', 'input_hash': 'older-manifest'})
    svc.jobs.enqueue.assert_awaited_once()
    svc.jobs.complete.assert_not_called()
    assert svc.engine.runs == 0


@pytest.mark.asyncio
async def test_market_close_and_grace_are_required_and_nonflat_contract_rejected():
    svc, row, _ = await service()
    svc.clock = lambda: CLOSE + timedelta(minutes=4, seconds=59)
    await svc.schedule_once()
    svc.jobs.enqueue.assert_not_called()
    with pytest.raises(ReportInputsUnavailable, match='SESSION_NOT_FINAL'):
        await svc.prepare_day(row, SESSION)
    assert not (await svc.capability(bundle(), {'flattenAtEnd': False})).available


@pytest.mark.asyncio
async def test_scan_hash_tampering_or_unproven_engine_output_fails_closed():
    svc, row, archive = await service(selected=True)
    archive['scans'][0]['rows'][0]['rank'] = 99
    with pytest.raises(ScanEvidenceError):
        svc._selection(row, SESSION, archive)
    prepared = await svc.prepare_day(row, SESSION)
    svc.engine.run_prepared = lambda *_args, **_kwargs: {'complete': True, 'engineDigest': 'other'}
    with pytest.raises(ReportInputsUnavailable, match='INSTANCE_INCOMPLETE'):
        svc._execute_prepared(prepared, threading.Event())


@pytest.mark.asyncio
async def test_completed_and_pending_days_skip_history_preparation_until_known_engine_revision():
    svc, row, _ = await service()
    for state in ('COMPLETE', 'RUNNING', 'WAITING_DATA', 'QUEUED'):
        svc.jobs.current_inputs.return_value = {DAY.isoformat(): {'state': state,
                                            'input_json': json.dumps({'engineDigest': 'engine', 'selectionPolicy': 'screener-observed-candidates.v2'})}}
        await svc.schedule_once()
    svc.screeners.request.assert_not_called()
    svc.jobs.enqueue.assert_not_called()
    svc.jobs.current_inputs.return_value = {DAY.isoformat(): {'state': 'COMPLETE', 'job_id': 'prior',
                                        'input_json': json.dumps({'engineDigest': 'old-engine'})}}
    await svc.schedule_once()
    svc.screeners.request.assert_awaited_once()
    svc.jobs.enqueue.assert_awaited_once()


@pytest.mark.asyncio
async def test_replan_only_enqueues_metadata_and_respects_session_finality():
    svc, row, _ = await service(selected=True)
    svc.jobs.enqueue.return_value = {'job_id': 'manual', 'state': 'QUEUED', 'reused': False}
    result = await svc.request_replan('c', DAY, expected_revision=2, request_id='11111111-1111-1111')
    assert result == {'jobId': 'manual', 'state': 'QUEUED', 'reused': False, 'comboId': 'c', 'sessionDate': DAY.isoformat()}
    assert svc.jobs.enqueue.call_args.kwargs['manual_request_id'] == '11111111-1111-1111'
    assert svc.jobs.enqueue.call_args.kwargs['manifest']['phase'] == 'REPLAN_REQUEST'
    svc.screeners.request.assert_not_called()
    assert svc.engine.runs == 0
    svc.jobs.enqueue.reset_mock()
    svc.clock = lambda: CLOSE
    with pytest.raises(ReportInputsUnavailable, match='SESSION_NOT_FINAL'):
        await svc.request_replan('c', DAY, expected_revision=2, request_id='22222222-2222-2222')
    svc.jobs.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_replan_retry_returns_original_request_before_capability_or_source_changes():
    svc, row, _ = await service()
    svc.jobs.request_result.return_value = {'job_id': 'original', 'state': 'SUPERSEDED', 'session_date': DAY}
    svc.engine = None
    result = await svc.request_replan('c', DAY, expected_revision=1, request_id='11111111-1111-1111')
    assert result['jobId'] == 'original' and result['reused']
    svc.repo.fetch_one.assert_not_called()
    svc.screeners.request.assert_not_called()
    svc.jobs.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_stop_signals_cooperative_runner_and_prevents_late_publication():
    svc, row, _ = await service(selected=True)
    prepared = await svc.prepare_day(row, SESSION)
    job = {'job_id': 'j', 'combo_id': 'c', 'session_date': DAY,
           'lease_token': 'lease', 'input_hash': input_digest(prepared.manifest)}
    entered = threading.Event()
    exited = threading.Event()

    def blocking_runner(instance, *, cancelled):
        entered.set()
        if not cancelled.wait(timeout=5):
            raise RuntimeError('stop did not signal the pure runner')
        exited.set()
        raise ReportInputsUnavailable('REPORT_CANCELLED')

    svc.engine.run_prepared = blocking_runner
    task = asyncio.create_task(svc.run_claimed(job))
    svc._tasks = [task]
    assert await asyncio.to_thread(entered.wait, 2)
    # A cooperative background runner must not block the event loop.
    await asyncio.wait_for(asyncio.sleep(0), timeout=0.1)
    await asyncio.wait_for(svc.stop(), timeout=1)
    assert await asyncio.to_thread(exited.wait, 1)
    assert svc._running == {} and svc._tasks == []
    svc.jobs.complete.assert_not_called()
    svc.jobs.fail.assert_not_called()

    # The same service instance can be restarted after its prior tasks settle.
    gate = asyncio.Event()
    svc._schedule_loop = AsyncMock(side_effect=gate.wait)
    svc._worker_loop = AsyncMock(side_effect=gate.wait)
    svc.start()
    assert len(svc._tasks) == 4 and not svc._stopping
    await asyncio.sleep(0)
    svc._schedule_loop.assert_awaited_once()
    assert svc._worker_loop.await_count == 2
    await asyncio.wait_for(svc.stop(), timeout=1)
    assert not svc._tasks


@pytest.mark.asyncio
async def test_candidate_instrument_evidence_uses_latest_causal_record_not_list_order():
    from ati_shared_sdk.common.screener_report_replay import CANDIDATE_ARCHIVE_VERSION
    svc, row, archive = await service()
    events = []
    for i in range(3):
        stamp = (OPEN+timedelta(minutes=i*5)).isoformat()
        event = dict(eventId=i,cycleId=str(i),cycleAt=stamp,availableAt=stamp,instrumentId='conid:1',symbol='A',rank=1,summaryVisible=True,status='WATCHING',fields={},contract={'conId':1})
        event['contentHash'] = payload_hash(event)
        events.append(event)
    good = {'source':'broker-contract-details','tickSize':0.01}
    archive = dict(archive,archiveVersion=CANDIDATE_ARCHIVE_VERSION,events=events,instrumentSpecs=[
        {'instrumentId':'conid:1','availableAt':(OPEN+timedelta(minutes=10)).isoformat(),'spec':good},
        {'instrumentId':'conid:1','availableAt':OPEN.isoformat(),'spec':{'tickSize':0.05}},
        {'instrumentId':'conid:1','availableAt':CLOSE.isoformat(),'spec':{'tickSize':0.10}},
        {'instrumentId':'conid:2','availableAt':OPEN.isoformat(),'spec':{'tickSize':999}},
    ])
    svc._read_archive = AsyncMock(return_value=archive)
    prepare = svc.engine.prepare_instance = AsyncMock(side_effect=svc.engine.prepare_instance)
    result = await svc.prepare_day(row,SESSION)
    assert len(result.instances)==1
    assert prepare.await_args.kwargs['instrument_spec'] == good



@pytest.mark.asyncio
async def test_changed_engine_is_terminal_before_acquiring_inputs_or_reusing_prior_capital():
    svc, row, _ = await service(selected=True)
    svc._portfolio_capital = AsyncMock()
    svc._read_archive = AsyncMock()
    await svc.run_claimed({'job_id':'old-engine-job','combo_id':'c','session_date':DAY,
        'lease_token':'lease','input_hash':'old-input',
        'input_json':json.dumps({'engineDigest':'obsolete-engine'})})
    svc.jobs.fail.assert_awaited_once()
    assert svc.jobs.fail.call_args.kwargs['reason'] == 'REPORT_ENGINE_CHANGED'
    assert svc.jobs.fail.call_args.kwargs['retryable'] is False
    svc._portfolio_capital.assert_not_awaited()
    svc._read_archive.assert_not_awaited()
    svc.jobs.enqueue.assert_not_awaited()
    svc.jobs.complete.assert_not_awaited()
    assert svc.engine.runs == 0
