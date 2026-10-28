"""No environment amount policy is needed for evidence-backed user settings.

All broker/account/writer inputs are synthetic fixtures; no external account is
accessed. The in-memory SQL adapter does not claim to test InnoDB row locks.
"""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import (BrokerAccountObservation, OrdersOwnershipEvidence,
    OptionAccountCapabilities, reconcile_account, account_readiness_reasons)
from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate, OrdersAdmissionEvidence, RunnerAdmissionFence
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.exposure_activation import AccountAdmissionActivation, AccountAdmissionPolicies
from src.risk_service.exposure_repository import ExposureRepository, AccountScope
from src.risk_service.exposure_service import ExposureService
from src.risk_service.account_settings_admission import require_flat_baseline, require_stock_baseline
from tests.risk_service.test_account_limits_decoupled import MemoryDB, TARGET, NOW, request


def snapshot(*, stock_positions=None, stocks_complete=True, stock_age=0, target=TARGET, now=NOW, options=False, sequence=1):
    observed = BrokerAccountObservation(execution_target=target,snapshot_id='broker-snapshot-'+str(sequence),as_of=utc_string(now),
        received_at=utc_string(now),currency='USD',equity_cash='10000',cash_available='9000',option_buying_power='8000',
        raw_broker_buying_power={'options_buying_power':'8000'},bp_semantics='OPTIONS_BUYING_POWER',source_checkpoint='broker-1',
        positions=[],unresolved_positions=[],open_order_refs=[],unowned_order_refs=[],lifecycle_events=[],
        positions_complete=True,orders_complete=True,executions_complete=True,lifecycle_complete=True,quality_reasons=[],
        stock_inventory=dict(source='NATIVE_TEST_FIXTURE',positions=stock_positions or [],complete=stocks_complete,
            reason_codes=[] if stocks_complete else ['NATIVE_INCOMPLETE'],as_of=utc_string(now-timedelta(seconds=stock_age)),
            received_at=utc_string(now),raw_ref='a'*64))
    owned=OrdersOwnershipEvidence(execution_target=target,checkpoint='orders-1',as_of=utc_string(now),complete=True,
        lots=[],allocated_lifecycle_refs=[],unresolved_order_refs=[])
    if options:
        from ati_shared_sdk.common.options.account_evidence import BrokerPositionEvidence, OwnedLotEvidence
        from ati_shared_sdk.common.options.models import CanonicalContract
        from ati_shared_sdk.common.options.contract import content_hash
        contract=dict(contract_id='opt_'+'0'*64,underlying='SPY',expiry='2026-11-20',right='C',strike='600',currency='USD',
            multiplier=100,exercise_style='AMERICAN',settlement='PHYSICAL',deliverable_id='STANDARD_100_SHARES')
        contract['contract_id']='opt_'+content_hash('CanonicalContract',contract)
        position=BrokerPositionEvidence(contract=CanonicalContract.model_validate(contract),broker_binding_id='binding',
            broker_position_ref='position',signed_contracts=1,cost_basis_cash='200',cost_basis_unit='CASH_TOTAL',
            average_premium_per_unit=None,deliverable_hash=digest('standard'),raw_cost_ref='raw-position',
            broker_as_of=utc_string(now),received_at=utc_string(now))
        observed=observed.model_copy(update=dict(positions=[position]))
        owned=owned.model_copy(update=dict(lots=[OwnedLotEvidence(lot_id='lot',basket_id='basket',round_id='round',
            contract_id=contract['contract_id'],signed_remaining_contracts=1,source_ref='admitted-order-fill')]))
    caps=OptionAccountCapabilities(execution_target=target,approval_status='ALLOWED',approval_level='3',
        permitted_structures=['LONG_CALL'],trading_entitlement='ALLOWED',data_entitlement='ALLOWED',lifecycle_support='SUPPORTED',
        bp_semantics='OPTIONS_BUYING_POWER',snapshot_at=utc_string(now),valid_until=utc_string(now+timedelta(seconds=60)),
        source_ref='permission-fixture',readiness_reasons=[])
    reconciled=reconcile_account(observed,owned)
    reasons=sorted(account_readiness_reasons(observed,owned,caps,now))
    return AccountEvidenceSnapshot(**(reconciled.model_dump(mode='json') | dict(capabilities=caps.model_dump(mode='json'),
        account_sequence=sequence,recorded_at=utc_string(now),blocking_reasons=reasons,complete=not reasons,
        checkpoint=digest(dict(evidence=reconciled.checkpoint,capabilities=caps.model_dump(mode='json'),account_sequence=sequence,blocking_reasons=reasons)))))


class AdmissionDB(MemoryDB):
    def __init__(self):
        super().__init__()
        self.claim_count=0

    async def execute(self, sql, p):
        sql=' '.join(sql.split())
        if sql.startswith('SELECT COUNT(*) AS n'):
            return N(mappings=lambda:N(first=lambda:dict(n=self.claim_count)))
        if sql.startswith('SELECT profile_id,generation,options_enabled'):
            return N(mappings=lambda:N(first=lambda:deepcopy(self.budgets.get(p['key']))))
        if sql.startswith('UPDATE account_exposure_budget SET profile_id='):
            self.budgets[p['key']].update(profile_id=p['profile'],generation=p['generation'],
                open_risk_cash=D(p['baseline']),max_open_risk_cash=D(p['maximum']),bp_limit_cash=D(p['bp']),
                options_enabled=True,all_order_writers_admission_version=1,
                admission_evidence=p['proof'],admission_evidence_hash=p['hash'])
            return N()
        result=await super().execute(sql,p)
        if sql.startswith('INSERT INTO account_exposure_budget'):
            row=self.budgets[p['key']]
            for key,value in dict(revision=0,open_risk_cash=D(0),max_open_risk_cash=D(0),bp_limit_cash=D(0),
                complete=False,unresolved_orders=0,unallocated_positions=0,as_of=None,
                all_order_writers_admission_version=0).items():row.setdefault(key,value)
        return result


class Repository(ExposureRepository):
    """Only replace SQL snapshot persistence; run real admission guards."""
    async def refresh_account(self, account):
        async with self.sessions() as session:
            scope=AccountScope(**{name:getattr(account.observation.execution_target,name) for name in ('broker','environment','account_id')})
            row=session.budgets[scope.key]
            row.update(revision=row['revision']+1,complete=account.complete,unresolved_orders=0,unallocated_positions=0,
                as_of=NOW.replace(tzinfo=None),free_bp_cash=D(account.observation.option_buying_power),
                cash_available=D(account.observation.cash_available),account_checkpoint=account.checkpoint,
                broker_snapshot_id=account.observation.snapshot_id,account_evidence=canonical_bytes(account.model_dump(mode='json')).decode(),
                account_evidence_hash=digest(account.model_dump(mode='json')))


async def setup(*, account=None):
    db=AdmissionDB();repo=Repository(db.sessions,clock=lambda:NOW)
    await repo.update_account_limits(request())
    exposure=ExposureService(repo,account=N(snapshot=AsyncMock(return_value=account or snapshot())),certified_sources={})
    async def fence(target,enforce):
        return RunnerAdmissionFence(context=target,enforcement_version=1,generation_guard=True,required=True,
            checked_at=utc_string(NOW-timedelta(milliseconds=100) if enforce else NOW),valid_until=utc_string(NOW+timedelta(seconds=4)))
    orders=OrdersAdmissionEvidence(context=TARGET,all_order_writers_admission_version=1,generation_guard=True,
        cash_policy_hashes=[],checked_at=utc_string(NOW),valid_until=utc_string(NOW+timedelta(seconds=4)))
    activation=AccountAdmissionActivation(exposure,policies=AccountAdmissionPolicies(),
        orders=N(admission_readiness=AsyncMock(return_value=orders)),runner=N(admission_fence=AsyncMock(side_effect=fence)))
    return db,repo,activation


def command(id='activate-1'):
    return AccountAdmissionActivate(context=TARGET,command_id=id)


@pytest.mark.asyncio
async def test_first_activation_uses_saved_amounts_and_real_flat_proof_without_env_policy():
    db,repo,activation=await setup()
    result=await activation.activate(command())
    assert result.policy_id=='account-user-settings' and result.policy_revision==1
    budget=next(iter(db.budgets.values()));proof=strict_json_loads(budget['admission_evidence'])
    assert proof['policy']['source_kind']=='ACCOUNT_USER_SETTINGS'
    assert proof['policy']['baseline_source']=='INDEPENDENT_FLAT_ACCOUNT'
    assert budget['open_risk_cash']==0 and budget['max_open_risk_cash']==500 and budget['bp_limit_cash']==1000
    assert 'cash_estimator_certification' not in proof['policy'] and 'paper_phase' not in proof['policy']
    assert activation.orders.admission_readiness.await_count==2 and activation.runner.admission_fence.await_count==2
    assert activation.exposure.account.snapshot.await_count==1
    assert await activation.activate(command())==result
    assert activation.exposure.account.snapshot.await_count==1  # immutable receipt, no remote reactivation
    state=await activation.readiness(TARGET)
    assert state.reason_codes==[] and state.policy_expires_at is None


@pytest.mark.asyncio
async def test_setting_change_is_current_capacity_not_reactivation_or_phase_change():
    db,repo,activation=await setup()
    await activation.ensure_current(TARGET)
    before=deepcopy(next(iter(db.budgets.values())))
    await repo.update_account_limits(request(command_id='save-2',expected_version=1,max_open_risk_cash='700',bp_limit_cash='2000'))
    await activation.ensure_current(TARGET)
    assert activation.exposure.account.snapshot.await_count==1
    assert next(iter(db.budgets.values()))==before
    async with repo.sessions() as session:
        budget=await repo._lock(session,next(iter(db.budgets)))
        repo._ready(budget,repo._now())
        repo._capacity(budget,dict(bp=D(0),cash=D(0),risk=D(0)),D(1500),D(0),D(600))


def stock():
    return dict(instrument_id='ALPACA:test-qqq',symbol='QQQ',signed_quantity='100',currency='USD',raw_ref='b'*64,
        broker_as_of=utc_string(NOW),received_at=utc_string(NOW))


@pytest.mark.asyncio
@pytest.mark.parametrize('input,code',[
    (dict(stock_positions=[stock()]),'BASELINE_RISK_EVIDENCE_UNAVAILABLE'),
    (dict(stocks_complete=False),'BASELINE_RISK_EVIDENCE_UNAVAILABLE'),
    (dict(stock_age=6),'BASELINE_RISK_EVIDENCE_STALE'),
])
async def test_existing_stock_inventory_is_not_zero_risk_or_second_amount_policy(input,code):
    db,repo,activation=await setup(account=snapshot(**input))
    with pytest.raises(OptionDomainError) as error:await activation.activate(command())
    assert error.value.code==code
    assert not next(iter(db.budgets.values()))['options_enabled']
    assert (await repo.account_limits(TARGET)).max_open_risk_cash=='500'


@pytest.mark.asyncio
@pytest.mark.parametrize('issue,code',[
    ('halt','ACCOUNT_RECOVERY_REQUIRED'),('recovery','ACCOUNT_RECOVERY_REQUIRED'),
    ('claims','ACTIVE_EXPOSURE_REQUIRES_ADMISSION'),('settings_race','VERSION_CONFLICT'),
    ('old_generation','EXECUTION_TARGET_CHANGED'),('wrong_context','EXECUTION_TARGET_CHANGED'),
])
async def test_settings_do_not_bypass_runtime_authority_or_concurrent_edits(issue,code):
    db,repo,activation=await setup()
    budget=next(iter(db.budgets.values()))
    if issue=='halt':budget['global_halt']=True
    elif issue=='recovery':budget['option_recovery_required']=True
    elif issue=='claims':db.claim_count=1
    elif issue=='old_generation':budget['generation']=TARGET.expected_generation+1
    elif issue=='wrong_context':activation.exposure.account.snapshot.return_value=snapshot(target=TARGET.model_copy(update={'account_id':'other'}))
    elif issue=='settings_race':
        async def changed(*args,**kwargs):
            await repo.update_account_limits(request(command_id='racing-save',expected_version=1,max_open_risk_cash='123'))
            return snapshot()
        activation.exposure.account.snapshot.side_effect=changed
    with pytest.raises(OptionDomainError) as error:await activation.activate(command())
    assert error.value.code==code
    assert not next(iter(db.budgets.values()))['options_enabled']


@pytest.mark.asyncio
async def test_later_unknown_stock_holding_cannot_hide_behind_flat_activation_baseline():
    db,repo,activation=await setup()
    await activation.activate(command())
    await repo.refresh_account(snapshot(stock_positions=[stock()]))
    state=await activation.readiness(TARGET)
    assert state.reason_codes==['BASELINE_RISK_EVIDENCE_UNAVAILABLE']


@pytest.mark.asyncio
async def test_zero_user_limits_are_valid_admission_settings_not_replaced_by_defaults():
    db,repo,activation=await setup()
    await repo.update_account_limits(request(command_id='zero',expected_version=1,max_open_risk_cash='0',bp_limit_cash='0'))
    result=await activation.activate(command())
    assert result.policy_revision==2
    budget=next(iter(db.budgets.values()))
    assert budget['max_open_risk_cash']==budget['bp_limit_cash']==0


def test_settings_do_not_certify_cash_estimator_when_account_policy_is_absent():
    exposure=ExposureService(N(clock=lambda:NOW),account=None,certified_sources={})
    exposure.admission_policies=AccountAdmissionPolicies()
    claim=N(owner_domain='MANUAL',opening_or_reducing='OPENING',estimation_source='cash-limit-v1',
        execution_target=TARGET,contract_deltas=[N(asset_class='US_EQUITY')])
    with pytest.raises(OptionDomainError) as error:exposure.certify(claim)
    assert error.value.code=='EXPOSURE_ESTIMATE_UNAVAILABLE'


@pytest.mark.parametrize('field',['positions','unresolved_positions','open_order_refs','unowned_order_refs','ownership_lots'])
def test_flat_baseline_requires_all_position_order_and_ownership_sources_empty(field):
    account=snapshot()
    if field=='ownership_lots':
        account=account.model_copy(update=dict(ownership=account.ownership.model_copy(update=dict(lots=[N(signed_remaining_contracts=1)]))))
    else:
        account=account.model_copy(update=dict(observation=account.observation.model_copy(update={field:[N(broker_as_of=utc_string(NOW),signed_contracts=1)]})))
    with pytest.raises(OptionDomainError) as error:require_flat_baseline(account,NOW)
    assert error.value.code=='BASELINE_RISK_EVIDENCE_UNAVAILABLE'


@pytest.mark.asyncio
@pytest.mark.parametrize('issue',['hash','settings_source','original_runner_context','original_account_context','missing_settings','rolled_back_settings'])
async def test_settings_source_label_alone_is_never_runtime_authority(issue):
    db,repo,activation=await setup()
    await activation.activate(command())
    key=next(iter(db.budgets));budget=db.budgets[key]
    proof=strict_json_loads(budget['admission_evidence'])
    if issue=='hash':budget['admission_evidence_hash']='0'*64
    elif issue=='settings_source':proof['policy']['source_ref']='untrusted-settings-reference'
    elif issue=='original_runner_context':proof['runner']['context']['profile_id']='different-profile'
    elif issue=='original_account_context':proof['account']['observation']['execution_target']['account_id']='other-account'
    elif issue=='missing_settings':db.limits.pop(key)
    elif issue=='rolled_back_settings':db.limits[key]['resource_version']=0
    if issue not in {'hash','missing_settings','rolled_back_settings'}:
        budget['admission_evidence']=canonical_bytes(proof).decode();budget['admission_evidence_hash']=digest(proof)
    async with repo.sessions() as session:
        with pytest.raises((OptionDomainError,ValueError)):
            repo._ready(await repo._lock(session,key),repo._now())


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled',[True,False])
async def test_settings_activation_does_not_clear_existing_explicit_phase(enabled):
    db,repo,activation=await setup()
    await activation.activate(command())
    budget=next(iter(db.budgets.values()))
    proof=strict_json_loads(budget['admission_evidence'])
    # Represent an independently selected special phase; it must not be
    # overwritten merely because an account has user monetary settings.
    proof['policy']['paper_phase']='S19_CASH_SECURED_PUT'
    budget['options_enabled']=enabled
    budget.update(admission_evidence=canonical_bytes(proof).decode(),admission_evidence_hash=digest(proof))
    with pytest.raises(OptionDomainError) as error:await activation.activate(command('new-command'))
    assert error.value.code=='ADMISSION_POLICY_CONFLICT'
    assert strict_json_loads(budget['admission_evidence'])['policy']['paper_phase']=='S19_CASH_SECURED_PUT'


@pytest.mark.asyncio
async def test_original_successful_command_cannot_be_repurposed_for_another_context():
    db,repo,activation=await setup()
    await activation.activate(command())
    changed=command().model_copy(update=dict(context=TARGET.model_copy(update={'expected_generation':8})))
    with pytest.raises(OptionDomainError) as error:await activation.activate(changed)
    assert error.value.code=='IDEMPOTENCY_CONFLICT'
    assert activation.exposure.account.snapshot.await_count==1


@pytest.mark.asyncio
async def test_saving_user_amounts_preserves_valid_nonflat_legacy_baseline_and_explicit_activation():
    import json
    from src.risk_service.exposure_activation import AccountAdmissionPolicy
    db,repo,activation=await setup(account=snapshot(stock_positions=[stock()]))
    scope=activation.exposure.scope(TARGET)
    legacy=AccountAdmissionPolicy(account=scope,policy_id='existing-independent-proof',revision=1,
        source_ref='synthetic-authorized-existing-exposure',baseline_open_risk_cash='100',
        max_open_risk_cash='200',bp_limit_cash='300',as_of=utc_string(NOW-timedelta(minutes=1)),
        expires_at=utc_string(NOW+timedelta(hours=1)))
    policies=AccountAdmissionPolicies(json.dumps([legacy.model_dump(mode='json')]))
    activation.policies=activation.exposure.admission_policies=repo.admission_policies=policies
    budget=next(iter(db.budgets.values()))
    proof=dict(policy=legacy.model_dump(mode='json'))
    budget.update(options_enabled=True,profile_id=TARGET.profile_id,generation=TARGET.expected_generation,
        open_risk_cash=D(100),max_open_risk_cash=D(200),bp_limit_cash=D(300),all_order_writers_admission_version=1,
        admission_evidence=canonical_bytes(proof).decode(),admission_evidence_hash=digest(proof))
    await repo.refresh_account(snapshot(stock_positions=[stock()]))
    before=deepcopy(budget)
    await activation.ensure_current(TARGET)
    assert activation.exposure.account.snapshot.await_count==0
    assert budget==before
    # An explicit retry/activation also retains this valid independent baseline,
    # rather than requiring the user's holdings to be emptied after a save.
    result=await activation.activate(command())
    assert result.policy_id==legacy.policy_id and budget['open_risk_cash']==100
    assert activation.exposure.account.snapshot.await_count==1
    async with repo.sessions() as session:
        current=await repo._lock(session,scope.key)
        repo._ready(current,repo._now())
        repo._capacity(current,dict(bp=D(0),cash=D(0),risk=D(0)),D(500),D(0),D(300))


def test_complete_zero_quantity_stock_rows_are_not_nonflat_exposure():
    account=snapshot(stock_positions=[stock() | {'signed_quantity':'0'}])
    require_flat_baseline(account,NOW)


@pytest.mark.asyncio
async def test_refreshing_current_settings_admission_preserves_original_baseline_and_active_claims():
    db,repo,activation=await setup()
    first=await activation.activate(command())
    budget=next(iter(db.budgets.values()));original=budget['admission_evidence']
    db.claim_count=1
    activation.exposure.account.snapshot.return_value=snapshot(options=True,sequence=2)
    refreshed=await activation.activate(command('refresh-current'))
    assert refreshed.evidence_hash==first.evidence_hash and budget['admission_evidence']==original
    assert budget['open_risk_cash']==0 and db.claim_count==1
    assert (await activation.readiness(TARGET)).reason_codes==[]
    assert await activation.activate(command('refresh-current'))==refreshed
    assert activation.exposure.account.snapshot.await_count==2


@pytest.mark.asyncio
@pytest.mark.parametrize('operation',['ensure','activate','readiness'])
async def test_missing_user_settings_reports_the_user_configuration_not_hidden_env_policy(operation):
    db,repo,activation=await setup()
    db.limits.clear()
    if operation=='readiness':
        reasons=(await activation.readiness(TARGET)).reason_codes
        assert 'ACCOUNT_RISK_SETTINGS_REQUIRED' in reasons and 'ADMISSION_POLICY_UNAVAILABLE' not in reasons
    else:
        with pytest.raises(OptionDomainError) as error:
            await (activation.ensure_current(TARGET) if operation=='ensure' else activation.activate(command()))
        assert error.value.code=='ACCOUNT_RISK_SETTINGS_REQUIRED'
    assert activation.exposure.account.snapshot.await_count==0
