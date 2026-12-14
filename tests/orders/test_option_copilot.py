"""Actual confirmed-open intake/final boundary with declared native peers."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.confirmed_open import ConfirmedOptionOpen
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.orders.option_copilot import OptionCopilot
from src.orders.options_group_service import OptionGroupService
from tests.orders.test_options_groups_mariadb import inputs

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
 service.current_opening_funds=AsyncMock()
 service._confirmed_price=AsyncMock(return_value='fixture')
 service.copilot=N(before=AsyncMock(side_effect=OptionDomainError('COPILOT_ASSESSMENT_REVIEW','Declared opinion.')))
 await service.accept_confirmed_open(opening)
 service.current_opening_funds.assert_awaited_once_with(spec.execution_target, spec.risk_policy.account_snapshot_max_age_ms)
 repo.accept.assert_awaited_once()
 assert repo.accept.await_args.args[0] == opening.command(1)
 approval=N(spec=spec)
 service.dispatches=N(authorize_confirmed_open=AsyncMock(return_value=approval))
 assert await service.authorize_dispatch(opening.command(1)) is approval
 service.copilot.before.assert_not_awaited()
