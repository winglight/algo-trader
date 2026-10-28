"""Optional real transaction check; never falls back to a service database."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate, OrdersAdmissionEvidence, RunnerAdmissionFence
from ati_shared_sdk.common.options.canonical import strict_json_loads, utc_string
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.exposure_activation import AccountAdmissionActivation, AccountAdmissionPolicies
from src.risk_service.exposure_service import ExposureService
from tests.risk_service.test_exposure_repository_mariadb import database
from tests.risk_service.test_settings_backed_admission import snapshot

pytestmark=pytest.mark.integration


def test_user_settings_activate_flat_account_without_env_policy_and_keep_permanent_receipt():
    async def scenario():
        async with database() as (repo,scope,clock,sessions):
            target=ExecutionTarget(**scope.model_dump(),profile_id='profile',expected_generation=7)
            async with sessions() as session:
                await session.execute('UPDATE account_exposure_budget SET options_enabled=FALSE WHERE account_key=:key',{'key':scope.key})
            saved=await repo.update_account_limits(AccountLimitsUpdate(context=target,command_id='settings-first',
                actor='synthetic-owner',expected_version=0,max_open_risk_cash='500',bp_limit_cash='1000'))
            exposure=ExposureService(repo,account=N(snapshot=AsyncMock(return_value=snapshot(target=target,now=clock[0]))),certified_sources={})
            async def fence(context,enforce):
                return RunnerAdmissionFence(context=context,enforcement_version=1,generation_guard=True,required=True,
                    checked_at=utc_string(clock[0]-timedelta(milliseconds=100) if enforce else clock[0]),
                    valid_until=utc_string(clock[0]+timedelta(seconds=4)))
            orders=OrdersAdmissionEvidence(context=target,all_order_writers_admission_version=1,generation_guard=True,
                cash_policy_hashes=[],checked_at=utc_string(clock[0]),valid_until=utc_string(clock[0]+timedelta(seconds=4)))
            activation=AccountAdmissionActivation(exposure,policies=AccountAdmissionPolicies(),
                orders=N(admission_readiness=AsyncMock(return_value=orders)),runner=N(admission_fence=AsyncMock(side_effect=fence)))
            command=AccountAdmissionActivate(context=target,command_id='settings-activate')
            first=await activation.activate(command)
            assert first.policy_id=='account-user-settings' and first.policy_revision==saved.resource_version
            assert await activation.activate(command)==first
            assert exposure.account.snapshot.await_count==1
            async with sessions() as session:
                budget=await repo._lock(session,scope.key)
                repo._ready(budget,repo._now())
                proof=strict_json_loads(budget['admission_evidence'])
                assert proof['policy']['baseline_source']=='INDEPENDENT_FLAT_ACCOUNT'
                assert budget['open_risk_cash']==0 and budget['max_open_risk_cash']==500
    asyncio.run(scenario())
