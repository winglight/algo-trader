"""Risk recovery reads persisted authority, not an unrelated runtime projection.

These local cases demonstrate the coupling defect, not the unretained historical
server exception behind BUG357's two sync_failed responses.
"""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.strategy_spec_service.api import router
from src.strategy_spec_service.service import StrategySpecService
from src.strategy_spec_service.schemas import StrategySpecDeploymentSummary
from tests.strategy_spec_service.test_runtime_risk_gate import (
    _ResumeRepository, _bundle_with_exit_engine, _deployment_row,
)


def setup_service(rows):
    repository = _ResumeRepository(rows)
    repository.get_version_bundle = AsyncMock(return_value=_bundle_with_exit_engine())
    repository.update_deployment_runtime = AsyncMock(return_value=None)
    risk = SimpleNamespace(register_spec_runtime=AsyncMock())
    service = StrategySpecService(repository=repository, risk_client=risk)
    app = FastAPI()
    app.state.strategy_spec_service = service
    app.include_router(router)
    return service, repository, risk, app


@pytest.mark.asyncio
@pytest.mark.parametrize('display_count', [1, 'obsolete-display-value'])
async def test_replay_recovers_from_persisted_authority_without_projection_writes(display_count):
    row = _deployment_row(
        subscription_bindings=[{'subscriptionId': 'MNQ|bar_1m', 'symbol': 'MNQ',
                                'stream': 'bars', 'timeframe': '1m'}],
        runtime_state={'subscriptionBindingCount': display_count},
    )
    StrategySpecDeploymentSummary.model_validate(row)
    before = deepcopy(row)
    service, repository, risk, app = setup_service([row])
    # The genuine registration path is executable without rebuilding the old
    # display state. Keep the payload as a parity oracle for the HTTP replay.
    await service._register_risk_spec_runtime(
        deployment=row, bundle=await repository.get_version_bundle(7), record_event=False)
    expected = risk.register_spec_runtime.await_args.args[0]
    risk.register_spec_runtime.reset_mock()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/internal/runtime/risk-spec/reload')
    assert response.status_code == 200, response.text
    assert response.json() == {'synced': True}
    actual = risk.register_spec_runtime.await_args.args[0]
    actual.pop('activatedAt')
    expected.pop('activatedAt')
    assert actual == expected
    assert row == before
    repository.update_deployment_runtime.assert_not_awaited()
    assert repository.events == []


@pytest.mark.asyncio
async def test_registration_failure_remains_503_and_does_not_stop_other_deployments():
    rows = [_deployment_row(deployment_id=1), _deployment_row(deployment_id=2),
            _deployment_row(deployment_id=3, status='stopped')]
    service, repository, risk, app = setup_service(rows)
    risk.register_spec_runtime.side_effect = [RuntimeError('registration unavailable'), None]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/internal/runtime/risk-spec/reload')
    assert response.status_code == 503
    assert response.json()['detail'] == 'risk_spec_runtime_sync_failed'
    assert [call.args[0]['metadata']['deploymentId'] for call in risk.register_spec_runtime.await_args_list] == [1, 2]
    repository.update_deployment_runtime.assert_not_awaited()


@pytest.mark.asyncio
async def test_replay_propagates_cancellation():
    service, _, risk, _ = setup_service([_deployment_row()])
    risk.register_spec_runtime.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await service.synchronize_running_risk_spec_runtime()
