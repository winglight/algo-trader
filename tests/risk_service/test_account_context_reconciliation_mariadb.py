"""PAPER policy renewal preserves history and rejects active exposure."""
import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import account_readiness_reasons, reconcile_account
from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate, OrdersAdmissionEvidence, RunnerAdmissionFence
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.exposure_activation import AccountAdmissionActivation, AccountAdmissionPolicies
from src.risk_service.exposure_service import ExposureService
from tests.account.test_options_repository_mariadb import evidence
from tests.risk_service.test_exposure_repository_mariadb import database, request as reserve_request

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('mode',['renew','phase','phase_with_claim'])
def test_expired_flat_paper_policy_renews_atomically_without_rewriting_history(mode):
    async def scenario():
        async with database() as (repo,scope,clock,sessions):
            target=ExecutionTarget(**scope.model_dump(),profile_id='profile',expected_generation=7)
            sequence=[0]
            async def snapshot(context,refresh=True):
                observed,owned,caps=evidence(context,clock[0])
                wire=observed.model_dump(mode='json');wire.update(positions=[],stock_inventory=dict(source='NATIVE_TEST_FIXTURE',
                    positions=[],complete=True,reason_codes=[],as_of=utc_string(clock[0]),received_at=utc_string(clock[0]),raw_ref='a'*64))
                observed=type(observed).model_validate(wire)
                owned=type(owned).model_validate({**owned.model_dump(mode='json'),'lots':[]})
                reconciled=reconcile_account(observed,owned);sequence[0]+=1
                reasons=sorted(account_readiness_reasons(observed,owned,caps,clock[0]))
                return AccountEvidenceSnapshot(**{**reconciled.model_dump(mode='json'),'capabilities':caps.model_dump(mode='json'),
                    'recorded_at':utc_string(clock[0]),'account_sequence':sequence[0],'blocking_reasons':reasons,'complete':not reasons,
                    'checkpoint':digest(dict(evidence=reconciled.checkpoint,capabilities=caps.model_dump(mode='json'),
                        account_sequence=sequence[0],blocking_reasons=reasons))})
            async def fence(context,enforce):
                return RunnerAdmissionFence(context=context,enforcement_version=1,generation_guard=True,required=True,
                    checked_at=utc_string(clock[0]-timedelta(milliseconds=100) if enforce else clock[0]),valid_until=utc_string(clock[0]+timedelta(seconds=4)))
            async def orders(context):
                return OrdersAdmissionEvidence(context=context,all_order_writers_admission_version=1,generation_guard=True,
                    cash_policy_hashes=[],checked_at=utc_string(clock[0]),valid_until=utc_string(clock[0]+timedelta(seconds=4)))
            policy=dict(account=scope.model_dump(),policy_id='previous-day',revision=1,source_ref='synthetic-approved-policy',
                baseline_open_risk_cash='0',max_open_risk_cash='100',bp_limit_cash='100',
                as_of=utc_string(clock[0]-timedelta(seconds=1)),expires_at=utc_string(clock[0]+timedelta(seconds=1) if mode=='renew' else clock[0]+timedelta(hours=1)))
            account=N(snapshot=AsyncMock(side_effect=snapshot));exposure=ExposureService(repo,account=account,certified_sources={})
            activation=AccountAdmissionActivation(exposure,policies=AccountAdmissionPolicies(json.dumps([policy])),
                orders=N(admission_readiness=AsyncMock(side_effect=orders)),runner=N(admission_fence=AsyncMock(side_effect=fence)))
            async with sessions() as session:
                await session.execute('UPDATE account_exposure_budget SET options_enabled=FALSE WHERE account_key=:key',{'key':scope.key})
            first=await activation.activate(AccountAdmissionActivate(context=target,command_id='old-policy-activation'))
            clock[0]+=timedelta(seconds=2)
            revised={**policy,'policy_id':'new-approved-day','as_of':utc_string(clock[0]),
                'expires_at':utc_string(clock[0]+timedelta(hours=1)),'max_open_risk_cash':'80' if mode=='renew' else '80000'}
            if mode!='renew':revised['paper_phase']='S19_CASH_SECURED_PUT'
            activation.policies=AccountAdmissionPolicies(json.dumps([revised] if mode=='renew' else [policy,revised]));exposure.admission_policies=activation.policies;repo.admission_policies=activation.policies
            command=AccountAdmissionActivate(context=target,command_id='new-approved-flat-renewal',paper_phase=None if mode=='renew' else 'S19_CASH_SECURED_PUT')
            if mode=='phase_with_claim':
                await repo.refresh_account(await snapshot(target))
                async with sessions() as session:current=await repo._lock(session,scope.key)
                await repo.reserve(reserve_request(scope,required_bp_cash='10',incremental_risk_cash='10',snapshot_id=current['broker_snapshot_id'],account_checkpoint=current['account_checkpoint']))
                with pytest.raises(OptionDomainError,match='ACCOUNT_RECOVERY_REQUIRED'):
                    await activation.activate(command)
                return
            renewed=await activation.activate(command)
            assert renewed.policy_id=='new-approved-day' and renewed.evidence_hash!=first.evidence_hash
            reads=account.snapshot.await_count
            assert await activation.activate(command)==renewed and account.snapshot.await_count==reads
            async with sessions() as session:
                current=await repo._lock(session,scope.key)
            assert Decimal(str(current['max_open_risk_cash']))==Decimal(revised['max_open_risk_cash']) and current['options_enabled'] and not current['global_halt']
            old=await repo.command_receipt(scope,'old-policy-activation','ACTIVATE',dict(context=target.model_dump(mode='json'),command_id='old-policy-activation'))
            assert old['evidence_hash']==first.evidence_hash
            if mode=='phase':
                restored=await activation.activate(AccountAdmissionActivate(context=target,command_id='restore-ordinary-phase'))
                assert restored.policy_id==policy['policy_id']
                async with sessions() as session:current=await repo._lock(session,scope.key)
                assert Decimal(str(current['max_open_risk_cash']))==Decimal('100')
    asyncio.run(scenario())
