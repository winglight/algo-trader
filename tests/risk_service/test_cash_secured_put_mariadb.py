"""Real shared-account transactions; never connects to a broker."""
import asyncio
from datetime import timedelta

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exposure import AccountExposureClaim
from ati_shared_sdk.common.options.models import ExecutionTarget
from tests.risk_service.test_exposure_repository_mariadb import database, request, snapshot

pytestmark = pytest.mark.integration


def funded_request(scope, now, identity):
    target=ExecutionTarget(**scope.model_dump(),profile_id='profile',expected_generation=7)
    claim=AccountExposureClaim(execution_target=target,owner_domain='OPTIONS',owner_id=identity,command_id=identity,
        opening_or_reducing='OPENING',required_cash='60002',required_buying_power='59802',incremental_max_loss_cash='59802',
        contract_deltas=[dict(instrument_id='opt_'+'1'*64,asset_class='US_OPTION',signed_quantity='-1')],
        cash_collateral='60000',estimation_source='option-entry-bounds-v1',estimation_as_of=utc_string(now),
        broker_snapshot_id='funded',expires_at=utc_string(now+timedelta(seconds=30)))
    return request(scope,command=identity,owner_id=identity,required_bp_cash=claim.required_buying_power,
        required_cash=claim.required_cash,incremental_risk_cash=claim.incremental_max_loss_cash,
        estimation_source=claim.estimation_source,source_claim=claim,snapshot_id='funded')


def test_only_one_concurrent_csp_can_use_cash_and_reflection_does_not_unlock_it():
    async def scenario():
        async with database() as (repo,scope,now,_):
            await repo.install_snapshot(snapshot(scope,now[0],snapshot_id='funded',free_bp_cash='200000',
                cash_available='100000',max_open_risk_cash='200000',bp_limit_cash='200000'))
            attempts=[funded_request(scope,now[0],identity) for identity in ['round-a','round-b']]
            # The installed broker snapshot ID stays explicit even when the
            # account budget projection receives a new local identity.
            results=await asyncio.gather(*(repo.reserve(value) for value in attempts),return_exceptions=True)
            held=[value for value in results if isinstance(value,dict)]
            errors=[value for value in results if isinstance(value,Exception)]
            assert len(held)==len(errors)==1 and 'ACCOUNT_CASH_EXCEEDED' in str(errors[0])
            winner=held[0]
            committed=await repo.claim(scope,winner['reservation_id'],expected_version=winner['resource_version'],order_id='csp-group',
                order_payload_hash='a'*64,profile_id='profile',generation=7,protection_ready=True)
            reflected=await repo.mark_reflected(scope,committed['reservation_id'],expected_version=committed['resource_version'],
                account_checkpoint='checkpoint-1',evidence_ref=digest('broker-reflected'))
            assert reflected['remaining_cash']=='60000' and reflected['remaining_bp_cash']=='0'
            assert (await repo.get(scope,reflected['reservation_id']))['source_claim']['cash_collateral']=='60000'
            later=funded_request(scope,now[0],'round-c')
            with pytest.raises(OptionDomainError,match='ACCOUNT_CASH_EXCEEDED'):await repo.reserve(later)
            with pytest.raises(OptionDomainError,match='EXPOSURE_UNRESOLVED'):
                await repo.release(scope,reflected['reservation_id'],expected_version=reflected['resource_version'])
            # Only trusted Orders terminal/flat evidence can free the collateral.
            released=await repo.release(scope,reflected['reservation_id'],expected_version=reflected['resource_version'],
                confirmed_no_exposure=True,orders_evidence_ref=digest('option-and-delivery-flat'))
            assert released['remaining_cash']=='0'
            assert (await repo.reserve(later))['held_cash']=='60002'
    asyncio.run(scenario())
