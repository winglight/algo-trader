from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.admission_readiness import admission_readiness
from src.orders.exposure_dispatch import LegacyExposureAdmission
from src.orders.exposure_planner import CashExposurePlanner
from src.orders.exposure_providers import ConfiguredCashPolicies, RunnerCashInstruments, configured_cash_policy_json, build_cash_admission
from src.orders.options_group_service import OptionGroupService


@pytest.mark.asyncio
@pytest.mark.parametrize('env', [
    {'ORDERS_OPTIONS_DISPATCH_ENABLED': 'true'},
    {'ORDERS_OPTIONS_DISPATCH_ENABLED': 'true', 'ORDERS_CASH_ADMISSION_POLICIES': '[]'},
])
async def test_options_only_writers_do_not_require_unrelated_stock_fee_policies(env):
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper', profile_id='ibkr_paper', expected_generation=1)
    runner = SimpleNamespace(current_option_context=AsyncMock(return_value=target))
    guard = SimpleNamespace(guard=AsyncMock())
    repository = SimpleNamespace(sessions=lambda: None)
    policies = ConfiguredCashPolicies(configured_cash_policy_json(env), runner)
    planner = CashExposurePlanner(repository, policies=policies, instruments=RunnerCashInstruments(runner), account=object())
    admission = LegacyExposureAdmission(repository, planner=planner, risk=object(), guard=guard)
    groups = OptionGroupService(repository, guard=guard, risk=object(), runner=runner)
    state = SimpleNamespace(order_service=SimpleNamespace(_exposure_admission=admission, _guarded_runner_client=runner),
        option_group_service=groups, exposure_dispatch_repository=repository)
    proof = await admission_readiness(state, target)
    assert proof.context == target and proof.cash_policy_hashes == []
    assert guard.guard.await_count == 1
    with pytest.raises(OptionDomainError, match='No cash policy covers'):
        await policies.resolve(SimpleNamespace(adapter_id='ibkr_paper'), SimpleNamespace(account='paper', sec_type='STK', symbol='SPY'))


@pytest.mark.asyncio
@pytest.mark.parametrize('retained', [False, True])
async def test_configured_stock_admission_routes_futures_close_to_native_guard(retained):
    repository = SimpleNamespace(has_order=AsyncMock(return_value=retained))
    runner = SimpleNamespace(current_option_context=AsyncMock())
    admission = build_cash_admission(repository, policies_json='[]', runner=runner,
        guard=object(), account=object(), risk=object())
    send = AsyncMock(return_value='native accepted')
    submission = SimpleNamespace(sec_type='FUT', reduce_only=True, position_effect='CLOSE')
    if retained:
        with pytest.raises(OptionDomainError, match='EXPOSURE_DISPATCH_UNRESOLVED'):
            await admission.dispatch(SimpleNamespace(id=458), submission, send)
        send.assert_not_awaited()
    else:
        assert await admission.dispatch(SimpleNamespace(id=458), submission, send) == 'native accepted'
        send.assert_awaited_once_with()
    runner.current_option_context.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('effect,reduce_only', [('OPEN', False), ('CLOSE', False), ('REVERSE', True)])
async def test_ordinary_future_flags_are_owned_by_normal_risk_not_option_cash_admission(effect, reduce_only):
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper', profile_id='ibkr_paper', expected_generation=1)
    runner = SimpleNamespace(current_option_context=AsyncMock(return_value=target))
    admission = build_cash_admission(SimpleNamespace(has_order=AsyncMock(return_value=False)), policies_json='[]', runner=runner,
        guard=object(), account=object(), risk=object())
    send = AsyncMock()
    await admission.dispatch(SimpleNamespace(id=458), SimpleNamespace(account=None, symbol='MNQ', sec_type='FUT',
        reduce_only=reduce_only, position_effect=effect), send)
    send.assert_awaited_once_with()
    runner.current_option_context.assert_not_awaited()


@pytest.mark.asyncio
async def test_option_readiness_is_independent_of_absent_ordinary_writers_and_cash_fees():
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='paper',profile_id='ibkr_paper',expected_generation=1)
    guard=SimpleNamespace(guard=AsyncMock())
    groups=OptionGroupService(SimpleNamespace(sessions=None),guard=guard,risk=object(),runner=object())
    proof=await admission_readiness(SimpleNamespace(option_group_service=groups),target)
    assert proof.cash_policy_hashes==[] and proof.context==target
    guard.guard.assert_awaited_once_with(target)
