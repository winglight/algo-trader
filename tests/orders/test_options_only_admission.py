from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.admission_readiness import admission_readiness
from src.orders.exposure_dispatch import LegacyExposureAdmission
from src.orders.exposure_planner import CashExposurePlanner
from src.orders.exposure_providers import ConfiguredCashPolicies, RunnerCashInstruments, configured_cash_policy_json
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
    assert guard.guard.await_count == 2
    with pytest.raises(OptionDomainError, match='No cash policy covers'):
        await policies.resolve(SimpleNamespace(adapter_id='ibkr_paper'), SimpleNamespace(account='paper', sec_type='STK', symbol='SPY'))
