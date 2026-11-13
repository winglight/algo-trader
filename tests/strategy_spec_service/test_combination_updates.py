from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.strategy_spec_service.combination_updates import calculate_with_snapshot, publish_combination_snapshot


@pytest.mark.asyncio
async def test_one_calculation_returns_committed_snapshot_without_client_refetch():
    snapshot = {'comboId': 'c', 'revision': 13, 'days': [{'date': '2026-10-30'}]}
    refresh = SimpleNamespace(request_calculation=AsyncMock(return_value={'requestId': 'r', 'jobs': ['j']}))
    reports = SimpleNamespace(get=AsyncMock(return_value=snapshot))
    result = await calculate_with_snapshot(refresh, reports, 'c', expected_revision=12, request_id='r')
    refresh.request_calculation.assert_awaited_once_with('c', expected_revision=12, request_id='r')
    reports.get.assert_awaited_once_with('c')
    assert result == {'requestId': 'r', 'jobs': ['j'], 'combination': snapshot}


@pytest.mark.asyncio
@pytest.mark.parametrize('committed', [False, True])
async def test_read_calculation_receipt_is_lightweight_and_keeps_unknown_outcomes(monkeypatch, committed):
    from fastapi import FastAPI
    import httpx
    from src.strategy_spec_service import reports_api
    receipt = {'comboId': 'c', 'eligibleDays': 1, 'jobs': [], 'skipped': []} if committed else None
    app = FastAPI()
    app.state.strategy_spec_repository = SimpleNamespace(fetch_one=AsyncMock(return_value={'combo_id': 'c'}))
    app.state.combination_refresh_service = SimpleNamespace(jobs=SimpleNamespace(calculation_result=AsyncMock(return_value=receipt)))
    app.include_router(reports_api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/spec/reports/v2/combinations/c/calculations/b0f8e949-d1bb-4574-b9c2-fbb522f4f49f')
    assert response.status_code == 200
    assert response.json()['state'] == ('COMMITTED' if committed else 'UNKNOWN')
    assert response.json()['result'] == receipt
    assert 'combination' not in response.json()  # No bundle decoding, metrics or full-history snapshot.


@pytest.mark.asyncio
async def test_committed_day_event_pushes_revisioned_snapshot_not_only_invalidation():
    snapshot = {'comboId': 'c', 'revision': 14, 'days': [{'date': '2026-10-30', 'state': 'COMPLETE'}]}
    reports = SimpleNamespace(get=AsyncMock(return_value=snapshot))
    publish = AsyncMock()
    await publish_combination_snapshot(reports, publish, 'c', 'combination')
    reports.get.assert_awaited_once_with('c')
    publish.assert_awaited_once_with('c', 'combination', combination=snapshot)


@pytest.mark.asyncio
async def test_conflict_does_not_publish_or_fetch_a_success_snapshot():
    refresh = SimpleNamespace(request_calculation=AsyncMock(side_effect=ValueError('OPERATION_CONFLICT')))
    reports = SimpleNamespace(get=AsyncMock())
    with pytest.raises(ValueError, match='OPERATION_CONFLICT'):
        await calculate_with_snapshot(refresh, reports, 'c', expected_revision=1, request_id='r')
    reports.get.assert_not_awaited()

@pytest.mark.asyncio
async def test_calculate_http_returns_snapshot_in_single_business_response(monkeypatch):
    from fastapi import FastAPI
    import httpx
    from src.strategy_spec_service import reports_api
    snapshot = {'comboId': 'c', 'revision': 2, 'days': []}
    refresh = SimpleNamespace(request_calculation=AsyncMock(return_value={'requestId': 'request-1234567890'}))
    reports = SimpleNamespace(get=AsyncMock(return_value=snapshot))
    monkeypatch.setattr(reports_api, 'combinations', lambda request: reports)
    app = FastAPI()
    app.state.combination_refresh_service = refresh
    app.include_router(reports_api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/spec/reports/v2/combinations/c/calculate',
            json={'expectedRevision': 1, 'requestId': 'request-1234567890'})
    assert response.status_code == 202
    assert response.json()['combination'] == snapshot
    refresh.request_calculation.assert_awaited_once()
    reports.get.assert_awaited_once_with('c')
