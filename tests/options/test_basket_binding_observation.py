"""A persisted basket remains readable when optional current binding is unknown."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.analysis_context import current_analysis_target
from src.options_service.service import LocalOptionsService


def fixture():
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='retained-account',
        profile_id='alpaca_paper', expected_generation=23)
    retained = dict(basket_id='basket', resource_version=3, status='READY',
        execution_target=target.model_dump(mode='json'),
        plan=dict(plan_id='retained-plan', version=2,
            spec=dict(protocol='option-plan/1.0', groups=1)))
    repository = N(read=AsyncMock(side_effect=lambda *_: deepcopy(retained)), sessions=None)
    guard = N(current=AsyncMock(return_value=target), guard=AsyncMock())
    service = LocalOptionsService(repository, risk=None, orders=None, guard=guard)
    return service, retained, target


def assert_unknown(result, retained, reason):
    assert all(result[key] == value for key, value in retained.items())
    assert result['current_binding_unavailable'] is True
    assert result['analysis_execution_target'] is None
    assert result['execution_context_changed'] is None
    assert result['execution_connection_changed'] is None
    assert result['analysis_context_error']['code'] == 'CURRENT_BINDING_UNAVAILABLE'
    assert result['analysis_context_error']['reason_code'] == reason


def test_hung_binding_is_cancelled_and_durable_plan_returns(monkeypatch):
    async def run():
        service, retained, _ = fixture()
        cancelled = asyncio.Event()
        async def stalled():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        service.guard.current.side_effect = stalled
        monkeypatch.setattr('src.options_service.service._BASKET_BINDING_LOOKUP_TIMEOUT_SECONDS', .02)
        result = await asyncio.wait_for(service.read('basket', 'owner'), .5)
        assert_unknown(result, retained, 'CURRENT_BINDING_LOOKUP_TIMEOUT')
        assert cancelled.is_set()
        service.guard.guard.assert_not_awaited()
    asyncio.run(run())


def test_current_binding_rejection_is_visible_without_changing_runner_resolution():
    async def run():
        service, retained, _ = fixture()
        service.guard.current.side_effect = OptionDomainError(
            'EXECUTION_TARGET_CHANGED', 'Binding changed.')
        result = await service.read('basket', 'owner')
        assert_unknown(result, retained, 'EXECUTION_TARGET_CHANGED')
        # Execution still calls the original mandatory helper and fails closed.
        with pytest.raises(OptionDomainError) as error:
            await current_analysis_target(service)
        assert error.value.code == 'EXECUTION_TARGET_CHANGED'
    asyncio.run(run())


def test_unexpected_optional_lookup_failure_has_safe_explicit_reason(caplog):
    async def run():
        service, retained, _ = fixture()
        private_detail = 'private-native-url-and-account-value'
        service.guard.current.side_effect = RuntimeError(private_detail)
        result = await service.read('basket', 'owner')
        assert_unknown(result, retained, 'CURRENT_BINDING_LOOKUP_FAILED')
        assert private_detail not in json.dumps(result)
        assert private_detail not in caplog.text
        assert 'RuntimeError' in caplog.text
    asyncio.run(run())


def test_repository_failure_is_not_hidden_by_optional_binding_fallback():
    async def run():
        service, _, _ = fixture()
        service.repository.read.side_effect = RuntimeError('durable storage unavailable')
        with pytest.raises(RuntimeError, match='durable storage unavailable'):
            await service.read('basket', 'owner')
        service.guard.current.assert_not_awaited()
    asyncio.run(run())


def test_caller_cancellation_is_not_reported_as_binding_failure():
    async def run():
        service, _, _ = fixture()
        started = asyncio.Event()
        async def stalled():
            started.set()
            await asyncio.Event().wait()
        service.guard.current.side_effect = stalled
        task = asyncio.create_task(service.read('basket', 'owner'))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())


def test_success_reports_verified_binding_and_preserves_frozen_plan():
    async def run():
        service, retained, target = fixture()
        service.guard.current.return_value = target.model_copy(update={'expected_generation': 24})
        result = await service.read('basket', 'owner')
        assert result['current_binding_unavailable'] is False
        assert result['analysis_execution_target']['expected_generation'] == 24
        assert result['execution_context_changed'] is False
        assert result['execution_connection_changed'] is False
        assert result['plan'] == retained['plan']
        assert result['execution_target'] == retained['execution_target']
    asyncio.run(run())


@pytest.mark.asyncio
async def test_analysis_does_not_add_a_second_execution_connection_gate():
    service, _, target = fixture()
    service.guard.guard.side_effect = AssertionError('Only Runner owns connection validation')
    assert await current_analysis_target(service) == target
    service.guard.guard.assert_not_awaited()
