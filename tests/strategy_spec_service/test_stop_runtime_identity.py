from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from src.risk_service.routes.evaluation import unregister_spec_runtime
from src.risk_service.spec_runtime import SpecRiskRuntimeRegistry, SpecRuntimeRecord
from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
async def test_stop_unregisters_original_deployment_without_compiling_old_strategy():
    repository = N(record_event=AsyncMock())
    risk = N(unregister_spec_runtime=AsyncMock())
    service = StrategySpecService(repository=repository)
    service._risk_client = risk
    service._effective_spec_for_deployment = Mock(side_effect=ValueError('old strategy cannot compile'))
    await service._unregister_risk_spec_runtime(
        deployment=dict(deployment_id=25, package_id=21, version_id=56, package_key='strategy'),
        bundle=N(normalized_spec=N(metadata=N(workflow_id='workflow'))))
    risk.unregister_spec_runtime.assert_awaited_once_with(
        dict(workflowId='workflow', strategyId='strategy', deploymentId=25))
    service._effective_spec_for_deployment.assert_not_called()


@pytest.mark.asyncio
async def test_native_unregister_is_scoped_to_deployment_workflow_and_strategy_and_replay_safe():
    registry = SpecRiskRuntimeRegistry()
    for workflow, strategy, deployment, hash_ in [('w','s',25,'original'), ('w','s',21,'other'),
            ('different','s',25,'other-workflow'), ('w','different',25,'other-strategy')]:
        # Keep preexisting records to exercise the unregister filter independently of register replacement.
        record = SpecRuntimeRecord(workflow, strategy, hash_, metadata={'deploymentId':deployment})
        registry._records[record.key] = record
    service = N(request_session_review=Mock())
    request = N(app=N(state=N(spec_runtime_registry=registry, risk_service=service)))
    payload = dict(workflowId='w', strategyId='s', deploymentId=25)
    assert (await unregister_spec_runtime(payload, request))['unregistered'] is True
    assert {record.spec_hash for record in registry.records()} == {'other','other-workflow','other-strategy'}
    assert (await unregister_spec_runtime(payload, request))['unregistered'] is False
    service.request_session_review.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('deployment_id', [0, -1, True, '25', None])
async def test_native_unregister_rejects_invalid_deployment_identity(deployment_id):
    registry = SpecRiskRuntimeRegistry()
    request = N(app=N(state=N(spec_runtime_registry=registry)))
    with pytest.raises(HTTPException) as exc:
        await unregister_spec_runtime(dict(workflowId='w',strategyId='s',deploymentId=deployment_id), request)
    assert exc.value.status_code == 400
