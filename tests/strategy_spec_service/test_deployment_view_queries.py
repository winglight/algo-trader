"""Visible-section queries must not return unrelated tables or execution files."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.strategy_spec_service import api
from src.strategy_spec_service.schemas import StrategySpecPerformanceDetailResponse, StrategySpecRuntimeLogGroupsResponse

class Projection:
    def model_dump(self, **kwargs):
        return {"deploymentId": 7, "versionId": 3, "status": "running"}

def app_for(service):
    app = FastAPI()
    app.state.strategy_spec_service = service
    app.include_router(api.router)
    return app

@pytest.fixture
def service(monkeypatch):
    service = SimpleNamespace(
        get_deployment=AsyncMock(return_value=Projection()),
        get_deployment_configuration_view=AsyncMock(return_value={"deployment": {"deploymentId": 7}, "bundle": {"manifest": {}}, "riskEESummary": {}}),
        get_runtime_log_groups=AsyncMock(return_value=StrategySpecRuntimeLogGroupsResponse(subscription=[], processing=[], signal=[], risk=[], order=[])),
        get_deployment_performance=AsyncMock(return_value=StrategySpecPerformanceDetailResponse(scope="deployment", deploymentId=7)),
    )
    monkeypatch.setattr(api, "_get_service", lambda _: service)
    return service

def test_configuration_never_reads_performance_or_logs(service):
    response = TestClient(app_for(service)).get('/spec/deployments/7/view?section=configuration')
    assert response.status_code == 200
    assert set(response.json()) == {"deployment", "bundle", "riskEESummary"}
    service.get_deployment_performance.assert_not_awaited()
    service.get_runtime_log_groups.assert_not_awaited()

def test_events_never_read_performance_or_configuration(service):
    response = TestClient(app_for(service)).get('/spec/deployments/7/view?section=events')
    assert response.status_code == 200
    assert set(response.json()) == {"deployment", "runtimeLogGroups"}
    service.get_deployment_performance.assert_not_awaited()
    service.get_deployment_configuration_view.assert_not_awaited()
    assert service.get_runtime_log_groups.await_args.kwargs['compact_payload'] is True

def test_performance_omits_order_and_position_tables(service):
    response = TestClient(app_for(service)).get('/spec/deployments/7/view?section=performance')
    assert response.status_code == 200
    data = response.json()['performance']
    assert 'byDay' in data
    assert 'recentOrders' not in data
    assert 'positionGroups' not in data
    service.get_runtime_log_groups.assert_not_awaited()

def test_overview_requests_only_one_recent_order(service):
    response = TestClient(app_for(service)).get('/spec/deployments/7/view?section=overview')
    assert response.status_code == 200
    assert 'byDay' not in response.json()['performance']
    assert service.get_deployment_performance.await_args.kwargs['orders_page_size'] == 1
    service.get_deployment_configuration_view.assert_not_awaited()

def test_missing_deployment_is_not_an_empty_success(service):
    service.get_deployment.return_value = None
    response = TestClient(app_for(service)).get('/spec/deployments/7/view?section=events')
    assert response.status_code == 404
