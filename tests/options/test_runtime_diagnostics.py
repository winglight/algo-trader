import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.options_service.controls import LocalControlRepository
from src.options_service.runtime_diagnostics import exception_evidence, record_runtime_error
from tests.options.test_worker_concurrency import service


def raised_error():
    try:
        try:
            raise ValueError('Authorization: Bearer fixture-secret; account=DU-private')
        except ValueError as cause:
            raise RuntimeError('https://user:password@broker.invalid/?api_key=secret') from cause
    except RuntimeError as error:
        return error


def test_traceback_retains_actual_locations_and_chain_without_sensitive_exception_text():
    evidence = exception_evidence(raised_error())
    encoded = json.dumps(evidence)
    assert evidence['type'] == 'RuntimeError'
    assert 'raised_error' in evidence['stack_trace']
    assert 'Caused by:' in evidence['stack_trace'] and 'ValueError' in evidence['stack_trace']
    for sensitive in ('fixture-secret', 'DU-private', 'password', 'api_key', 'broker.invalid'):
        assert sensitive not in encoded
    assert evidence['capture_policy'] == 'CALL_LOCATIONS_ONLY'


def diagnostic_repository(saved=None, error=None):
    session = N(execute=AsyncMock())
    if error is not None:
        session.execute.side_effect = error
    else:
        session.execute.return_value = N(mappings=lambda: N(first=lambda: saved))
    @asynccontextmanager
    async def sessions():
        yield session
    return N(sessions=sessions, events=N(append=AsyncMock())), session


@pytest.mark.asyncio
async def test_runtime_diagnostic_resolves_owner_and_never_copies_execution_credentials():
    repository, session = diagnostic_repository(dict(subject='owner', basket_id='basket', resource_version=3))
    assert await record_runtime_error(repository, raised_error(), 'performance_source', round_id='round')
    call = repository.events.append.call_args.kwargs
    assert call['subject'] == 'owner' and call['aggregate_type'] == 'ExecutionRound'
    assert call['aggregate_id'] == 'round' and call['target'] is None
    assert call['payload']['basket_id'] == 'basket' and call['payload']['round_id'] == 'round'
    assert call['event_type'] == 'runtime.error'
    assert 'fixture-secret' not in json.dumps(call)
    assert 'option_local_round' in session.execute.call_args.args[0]


@pytest.mark.asyncio
async def test_missing_or_other_owner_never_receives_retained_runtime_error():
    for saved, subject in ((None, 'owner'), (dict(subject='other', basket_id='b', resource_version=1), 'owner')):
        repository, _ = diagnostic_repository(saved)
        assert not await record_runtime_error(repository, raised_error(), 'performance_source', subject=subject, round_id='round')
        repository.events.append.assert_not_awaited()
    repository, _ = diagnostic_repository()
    assert not await record_runtime_error(repository, raised_error(), 'unknown_global_worker')
    repository.events.append.assert_not_awaited()


@pytest.mark.asyncio
async def test_diagnostic_failure_is_best_effort_but_cancellation_propagates():
    repository, _ = diagnostic_repository(error=RuntimeError('database unavailable'))
    assert not await record_runtime_error(repository, raised_error(), 'performance_source', round_id='round')
    repository, _ = diagnostic_repository(error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await record_runtime_error(repository, raised_error(), 'performance_source', round_id='round')


@pytest.mark.asyncio
async def test_round_recovery_retains_exception_without_inventing_terminal_state():
    actor = service()
    actor.repository.pending.return_value = ['round']
    current = dict(round_id='round', basket_id='basket', state='ARMED', reasons=['RETAINED_REASON'], resource_version=2,
        local_observation=dict(last_successful_at='2026-10-23T12:00:00Z'))
    actor.repository.round = AsyncMock(return_value=deepcopy(current))
    actor.repository.transition = AsyncMock(return_value=True)
    actor.advance = AsyncMock(side_effect=raised_error())
    actor.reconcile = AsyncMock()
    await actor.run_once(include_exchange=False)
    identity, expected, changed = actor.repository.transition.call_args.args
    assert identity == 'round' and expected == changed['state'] == 'ARMED'
    assert changed['reasons'] == ['RETAINED_REASON']
    assert changed['local_observation']['last_successful_at'] == current['local_observation']['last_successful_at']
    assert changed['local_observation']['exception']['type'] == 'RuntimeError'
    assert 'fixture-secret' not in json.dumps(changed)


@pytest.mark.asyncio
async def test_control_failure_event_contains_immutable_stack_and_success_omits_it():
    session = N(execute=AsyncMock(return_value=N(rowcount=1)))
    @asynccontextmanager
    async def sessions():
        yield session
    rounds = N(sessions=sessions, events=N(basket=AsyncMock()))
    controls = LocalControlRepository(rounds)
    current = dict(control_id='control', round_id='round', basket_id='basket', phase='PENDING', resource_version=1,
        backend=dict(request=dict(command_id='command')), reasons=['LOCAL_CONTROL_UNAVAILABLE'], exception=exception_evidence(raised_error()))
    assert await controls.save(current)
    retained = rounds.events.basket.call_args.args[4]
    assert retained['exception']['type'] == 'RuntimeError'
    current.update(phase='SUCCEEDED', reasons=[])
    assert await controls.save(current)
    assert 'exception' not in rounds.events.basket.call_args.args[4]


@pytest.mark.asyncio
async def test_control_recovery_records_actual_failure_and_keeps_retry_phase():
    actor = service()
    actor.controls.pending.return_value = ['control']
    current = dict(control_id='control', round_id='round', phase='PENDING', reasons=[])
    actor.controls.get = AsyncMock(return_value=current)
    actor.controls.save = AsyncMock(return_value=True)
    actor.process_control = AsyncMock(side_effect=raised_error())
    await actor.run_once(include_exchange=False)
    saved = actor.controls.save.call_args.args[0]
    assert saved['phase'] == 'PENDING'
    assert saved['exception']['type'] == 'RuntimeError'
    assert 'raised_error' in saved['exception']['stack_trace']
