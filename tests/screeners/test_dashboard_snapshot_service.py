from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.screeners.dashboard_snapshot import DashboardSnapshotPublisher
from src.screeners.service import ScreenersService
from src.screeners.runtime_coordinator import RuntimeControlResult, RuntimeCoordinator


def service_fixture():
    service = object.__new__(ScreenersService)
    service.definition = AsyncMock(return_value={
        'definition': {'id': 'test-a', 'name': 'Test', 'revision': 2, 'runtime': {'timezone': 'America/New_York'}},
        'status': 'ACTIVE', 'enabled': True, 'updated_at': datetime(2026, 11, 1, tzinfo=timezone.utc),
    })
    service.runtime_state = AsyncMock(return_value={
        'state': 'RUNNING', 'session_date': date(2026, 10, 30),
        'updated_at': datetime(2026, 11, 1, tzinfo=timezone.utc),
    })
    service.runtime_candidates = AsyncMock(return_value={
        'items': [
            {'symbol_key': 'test-1', 'symbol': 'AAA', 'cycle_id': 'latest', 'rank': 1, 'fields': {'price': Decimal('12.34')}, 'discovery': {'contract': {'symbol': 'AAA'}}},
            {'symbol_key': 'test-2', 'symbol': 'BBB', 'cycle_id': 'latest', 'rank': 2, 'fields': {}, 'error': {'code': 'pending'}},
            {'symbol_key': 'test-3', 'symbol': 'OLD', 'cycle_id': 'older', 'fields': {}},
        ], 'total': 120, 'offset': 0, 'limit': 100, 'hasMore': True,
        'timezone': 'America/New_York', 'sessionDate': '2026-10-30',
    })
    return service


@pytest.mark.asyncio
async def test_actual_service_loader_keeps_canonical_candidate_projection_without_broker_enrichment():
    service = service_fixture()
    publisher = DashboardSnapshotPublisher(service._dashboard_snapshot_item, None)
    envelope = await publisher.snapshot('test-a')
    assert envelope['complete'] is True
    payload = envelope['payload']
    service.runtime_candidates.assert_awaited_once_with(
        'test-a', lifecycle='CANDIDATE', session_date=None, cycle_id=None,
        offset=0, limit=100, enrich_display=False, definition_record=service.definition.return_value,
    )
    assert [row['symbol'] for row in payload['recentCandidates']['items']] == ['AAA', 'BBB']
    assert payload['recentCandidates']['items'][0]['discovery']['contract']['symbol'] == 'AAA'
    assert payload['recentCandidates']['items'][1]['error']['code'] == 'pending'
    assert payload['recentCandidates']['hasMore'] is True
    assert payload['recentCandidates']['total'] == 120
    assert payload['definition']['revision'] == payload['candidateDefinition']['revision'] == 2
    assert payload['definition']['enabled'] is True
    assert payload['runtime']['session_date'] == '2026-10-30'
    assert payload['runtime']['updated_at'] == '2026-11-01T00:00:00+00:00'
    assert payload['recentCandidates']['items'][0]['fields']['price'] == 12.34
    json.dumps(envelope, allow_nan=False)


@pytest.mark.asyncio
async def test_draft_without_runtime_still_pushes_definition_and_saved_candidates():
    service = service_fixture()
    service.runtime_state.side_effect = KeyError('screener_runtime_not_found')
    result = await service._dashboard_snapshot_item('test-a')
    assert result['runtime'] is None
    assert result['definition']['id'] == 'test-a'
    assert len(result['recentCandidates']['items']) == 2


@pytest.mark.asyncio
async def test_dashboard_candidate_read_never_waits_for_broker_manifest(monkeypatch):
    from src.screeners import service as module

    service = service_fixture()
    del service.runtime_candidates
    service.runtime_coordinator = None
    service.repository = SimpleNamespace(
        get_definition=service.definition,
        runtime_candidates=AsyncMock(return_value={'items': [{'symbol_key': 'saved', 'cycle_id': 'latest'}]}),
    )
    service.broker_runner_client = SimpleNamespace(manifest=AsyncMock())
    monkeypatch.setattr(module.ScreenerDefinition, 'model_validate', lambda value: SimpleNamespace(
        runtime=SimpleNamespace(timezone=value['runtime']['timezone']),
    ))
    result = await service._dashboard_snapshot_item('test-a')
    assert result['recentCandidates']['items'][0]['symbol_key'] == 'saved'
    service.definition.assert_awaited_once_with('test-a')
    service.broker_runner_client.manifest.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_definition_is_not_published_as_an_empty_or_other_screener():
    service = service_fixture()
    service.definition.side_effect = KeyError('screener_definition_not_found')
    with pytest.raises(KeyError, match='screener_definition_not_found'):
        await service._dashboard_snapshot_item('test-a')
    service.runtime_candidates.assert_not_awaited()


@pytest.mark.asyncio
async def test_actual_runtime_route_returns_same_versioned_json_and_preserves_domain_error():
    import httpx
    from fastapi import FastAPI
    from src.screeners.routes.runtime import router

    service = service_fixture()
    service.dashboard_snapshots = DashboardSnapshotPublisher(service._dashboard_snapshot_item, None)
    app = FastAPI()
    app.state.screeners_service = service
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/screeners/definitions/test-a/runtime/dashboard')
        assert response.status_code == 200
        assert response.headers['server-timing'].startswith('screener_dashboard;dur=')
        assert response.json()['schemaVersion'] == 'screener.dashboard-snapshot.v1'
        assert response.json()['payload']['runtime']['session_date'] == '2026-10-30'
        service.definition.side_effect = KeyError('screener_definition_not_found')
        missing = await client.get('/screeners/definitions/missing/runtime/dashboard')
        assert missing.status_code == 404
        assert missing.json()['detail']['code'] == 'screener_definition_not_found'


@pytest.mark.asyncio
@pytest.mark.parametrize('command,state', [('pause', 'PAUSED'), ('resume', 'RUNNING'), ('stop', 'STOPPED')])
async def test_control_notifies_even_when_no_live_worker_publishes_summary(command, state):
    service = service_fixture()
    method = AsyncMock(return_value=RuntimeControlResult(
        screenerId='test-a', state=state, enabled=state != 'STOPPED',
        eventChannel='screeners:runtime:test-a:events',
    ))
    service.runtime_coordinator = SimpleNamespace(**{command: method})
    service.dashboard_snapshots = SimpleNamespace(notify=Mock())
    result = await getattr(service, f'{command}_runtime')('test-a')
    assert result['state'] == state
    method.assert_awaited_once_with('test-a')
    service.dashboard_snapshots.notify.assert_called_once_with('test-a')


@pytest.mark.asyncio
async def test_failed_control_does_not_push_an_uncommitted_state():
    service = service_fixture()
    service.runtime_coordinator = SimpleNamespace(stop=AsyncMock(side_effect=RuntimeError('fixture_conflict')))
    service.dashboard_snapshots = SimpleNamespace(notify=Mock())
    with pytest.raises(RuntimeError, match='fixture_conflict'):
        await service.stop_runtime('test-a')
    service.dashboard_snapshots.notify.assert_not_called()


@pytest.mark.asyncio
async def test_failed_startup_recovery_notifies_without_a_live_worker():
    coordinator = object.__new__(RuntimeCoordinator)
    coordinator.repository = SimpleNamespace(
        recoverable_runtimes=AsyncMock(return_value=[{'screener_id': 'test-a', 'state': 'RUNNING'}]),
        transition_runtime=AsyncMock(),
    )
    coordinator.dashboard_snapshots = SimpleNamespace(notify=Mock())
    result = await coordinator.recover(definition_loader=AsyncMock(side_effect=RuntimeError('fixture_invalid_plan')))
    assert result == {'recovered': 0, 'failed': 1}
    assert coordinator.repository.transition_runtime.call_args.kwargs['state'] == 'ERROR'
    coordinator.dashboard_snapshots.notify.assert_called_once_with('test-a')
