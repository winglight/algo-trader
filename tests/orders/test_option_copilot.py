"""Actual confirmed-open intake/final boundary with declared native peers."""
import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock
import pytest
from ati_shared_sdk.common.options.confirmed_open import ConfirmedOptionOpen
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.orders.option_copilot import OptionCopilot
from src.orders.options_group_service import OptionGroupService
from src.orders.options_lease_service import RunnerOptionContextGuard
from tests.orders.test_options_groups_mariadb import inputs


@pytest.mark.asyncio
async def test_confirmed_open_guard_timeout_cannot_admit_or_dispatch(monkeypatch):
    from src.orders import options_lease_service

    monkeypatch.setattr(options_lease_service, 'CONTEXT_GUARD_TIMEOUT_SECONDS', .02)
    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    spec, _ = inputs(target)
    wire = spec.model_dump(mode='json')
    wire['entry_policy'].update(mode='MANUAL_START', trigger='IMMEDIATE_WHEN_ELIGIBLE')
    wire['confirmation']['manual_override_reason'] = 'USER_FIXED_PER_LEG_LIMIT_PRICES'
    opening = ConfirmedOptionOpen(order_id='guard-timeout', spec=type(spec).model_validate(wire))
    entered = asyncio.Event()
    canceled = asyncio.Event()

    async def stalled():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            canceled.set()

    runner = N(current_option_context=AsyncMock(side_effect=stalled), option_capabilities=AsyncMock(),
               submit_option_group=AsyncMock())
    receipt = object()
    repo = N(sessions=None, accepted=AsyncMock(return_value=None), accept=AsyncMock(return_value=receipt),
             leases=N(claim=AsyncMock(return_value=N(guardian_epoch=1, guardian_instance_id='orders-confirmed-open'))))
    service = OptionGroupService(repo, guard=RunnerOptionContextGuard(runner), risk=None, runner=runner)
    background = N(add_task=Mock())
    with pytest.raises(OptionDomainError, match='BROKER_OPTIONS_TRANSPORT_UNAVAILABLE') as failure:
        await service.accept_confirmed_open(opening, background=background)
    assert entered.is_set() and canceled.is_set()
    assert failure.value.status == 503
    assert failure.value.response('fixture')['error']['retryable'] is False
    runner.current_option_context.assert_awaited_once()
    runner.option_capabilities.assert_not_awaited()
    runner.submit_option_group.assert_not_awaited()
    repo.accept.assert_not_awaited()
    background.add_task.assert_not_called()

    repo.accepted.return_value = receipt
    assert await service.accept_confirmed_open(opening, background=background) is receipt
    assert repo.leases.claim.await_args_list[0] == repo.leases.claim.await_args_list[1]
    runner.current_option_context.assert_awaited_once()
    background.add_task.assert_not_called()


@pytest.mark.asyncio
async def test_confirmed_option_open_uses_orders_without_a_copilot_gate():
 target=ExecutionTarget(account_id='fixture',broker='ALPACA',environment='PAPER',profile_id='fixture',expected_generation=1)
 assert OptionCopilot(None,None,None).gate is None
 spec,_=inputs(target)
 wire=spec.model_dump(mode='json');wire['entry_policy'].update(mode='MANUAL_START',trigger='IMMEDIATE_WHEN_ELIGIBLE');wire['confirmation']['manual_override_reason']='USER_FIXED_PER_LEG_LIMIT_PRICES'
 spec=type(spec).model_validate(wire)
 opening=ConfirmedOptionOpen(order_id='fixture-copilot-option',spec=spec)
 repo=N(sessions=None,accepted=AsyncMock(return_value=None),accept=AsyncMock(),leases=N(claim=AsyncMock(return_value=N(guardian_epoch=1,guardian_instance_id='fixture'))))
 service=OptionGroupService(repo,guard=N(guard=AsyncMock()),risk=None)
 service._confirmed_price=AsyncMock(return_value='fixture')
 service.copilot=N(before=AsyncMock(side_effect=OptionDomainError('COPILOT_ASSESSMENT_REVIEW','Declared opinion.')))
 await service.accept_confirmed_open(opening)
 repo.accept.assert_awaited_once()
 assert repo.accept.await_args.args[0] == opening.command(1)
 approval=N(spec=spec)
 service.dispatches=N(authorize_confirmed_open=AsyncMock(return_value=approval))
 assert await service.authorize_dispatch(opening.command(1)) is approval
 service.copilot.before.assert_not_awaited()
