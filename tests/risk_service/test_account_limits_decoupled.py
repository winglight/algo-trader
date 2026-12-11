"""Settings/authority contracts using a transactional in-memory SQL boundary.

These fast tests exercise production command/CAS code, not InnoDB semantics.
The companion opt-in MariaDB suite owns real row-lock verification.
"""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.exposure_repository import AccountScope, ExposureRepository


TARGET = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='test-account',
                         profile_id='current-profile', expected_generation=7)
NOW = datetime(2026, 10, 28, 11, tzinfo=timezone.utc)


class MemoryDB:
    def __init__(self):
        self.budgets, self.limits, self.receipts, self.events = {}, {}, {}, []
        self.checkpoints, self.openings, self.inventory = {}, {}, {}
        self.lock = asyncio.Lock()
        self.signals = []
        self._change_signals = SimpleNamespace(notify=lambda *args: self.signals.append(args))
        self.callbacks = []

    def after_commit(self, callback):
        self.callbacks.append(callback)

    @asynccontextmanager
    async def sessions(self):
        async with self.lock:
            before = deepcopy((self.budgets, self.limits, self.receipts, self.events))
            self.callbacks = []
            try:
                yield self
            except Exception:
                self.budgets, self.limits, self.receipts, self.events = before
                raise
            else:
                for callback in self.callbacks:
                    callback()

    async def execute(self, sql, p):
        sql = ' '.join(sql.split())
        row = None
        key = p.get('key')
        if sql.startswith('INSERT INTO account_exposure_budget'):
            self.budgets.setdefault(key, dict(account_key=key, profile_id=None, generation=0,
                options_enabled=False, global_halt=False, **{k:p[k] for k in ('broker','environment','account_id')}))
        elif sql.startswith('SELECT * FROM account_exposure_budget'):
            row = self.budgets.get(key)
        elif sql.startswith('SELECT * FROM account_exposure_limits'):
            row = self.limits.get(key)
        elif sql.startswith('SELECT * FROM risk_exposure_command'):
            row = self.receipts.get((key,p['command']))
        elif sql.startswith('INSERT INTO account_exposure_limits'):
            self.limits[key] = dict(account_key=key,max_open_risk_cash=D(p['risk']),bp_limit_cash=D(p['bp']),
                resource_version=p['version'],updated_by=p['actor'],updated_at=p['now'])
        elif sql.startswith('INSERT INTO risk_exposure_command'):
            self.receipts[key,p['command']] = dict(operation=p['operation'],request_hash=p['request_hash'],
                receipt=p['receipt'],receipt_hash=p['receipt_hash'])
        elif sql.startswith('INSERT INTO risk_exposure_outbox'):
            self.events.append(dict(p))
        elif 'FROM option_account_cursor c' in sql:
            row = self.checkpoints.get(key)
        elif 'FROM option_order_group g' in sql:
            openings = [opening | quantity for opening in self.openings.get(key, [])
                for quantity in ([leg for leg in self.inventory.get(key, []) if leg['group_id'] == opening['group_id']]
                                 or [{'leg_id': None, 'quantity': None}])]
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: openings))
        elif 'SUM(remaining_bp_cash)' in sql:
            row = dict(bp=D(2),risk=D(3))
        else:
            raise AssertionError(sql)
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: deepcopy(row)))


def request(**changes):
    return AccountLimitsUpdate(**(dict(context=TARGET,actor='verified-owner',command_id='save-1',
        expected_version=0,max_open_risk_cash='500',bp_limit_cash='1000') | changes))


def setup():
    db = MemoryDB()
    return db, ExposureRepository(db.sessions,clock=lambda:NOW)


def seed(db, **changes):
    scope = AccountScope(broker=TARGET.broker,environment=TARGET.environment,account_id=TARGET.account_id)
    db.budgets[scope.key] = dict(account_key=scope.key,**scope.model_dump(),profile_id=TARGET.profile_id,
        generation=TARGET.expected_generation,options_enabled=True,global_halt=True,
        admission_evidence='original-proof',admission_evidence_hash='original-hash',
        max_open_risk_cash=D(10),bp_limit_cash=D(20),open_risk_cash=D(4)) | changes
    return scope.key


@pytest.mark.asyncio
async def test_missing_budget_read_is_empty_without_mutation_and_first_save_is_dormant():
    db, repo = setup()
    empty = await repo.account_limits(TARGET)
    assert not empty.configured and not empty.budget_available
    assert empty.max_open_risk_cash is empty.bp_limit_cash is None
    assert not db.budgets and not db.limits and not db.receipts
    saved = await repo.update_account_limits(request())
    assert saved.configured and saved.resource_version == 1
    assert (saved.max_open_risk_cash,saved.bp_limit_cash)==('500','1000')
    assert not saved.budget_available and saved.open_risk_cash is None
    budget = next(iter(db.budgets.values()))
    assert not budget['options_enabled'] and budget['generation']==0 and budget['profile_id'] is None
    assert len(db.events)==len(db.receipts)==1
    assert db.signals==[('risk.options.budget',next(iter(db.budgets)))]


@pytest.mark.asyncio
async def test_old_generation_and_policy_ceiling_do_not_block_or_clip_settings():
    db, repo = setup()
    key = seed(db,generation=2)
    before = deepcopy(db.budgets[key])
    saved = await repo.update_account_limits(request())
    assert (saved.max_open_risk_cash,saved.bp_limit_cash)==('500','1000')
    assert saved.server_max_open_risk_cash is saved.server_bp_limit_cash is None
    assert not saved.budget_available and saved.claimed_bp_cash is None
    assert db.budgets[key]==before  # no halt, generation, proof or certification mutation
    assert await repo.account_limits(TARGET)==saved


@pytest.mark.asyncio
async def test_current_account_checkpoint_is_independent_of_old_admission_and_missing_settings():
    db, repo = setup()
    key = seed(db, generation=2)
    db.checkpoints[key] = dict(profile_id=TARGET.profile_id, generation=TARGET.expected_generation, complete=True)
    empty=await repo.account_limits(TARGET)
    assert empty.budget_available and not empty.configured
    assert empty.max_open_risk_cash is empty.bp_limit_cash is None
    assert empty.open_risk_cash=='0' and empty.claimed_bp_cash=='2'
    saved=await repo.update_account_limits(request(max_open_risk_cash='0',bp_limit_cash='0'))
    assert saved.max_open_risk_cash==saved.bp_limit_cash=='0'


@pytest.mark.asyncio
async def test_cas_idempotency_and_conflicting_retry_are_preserved():
    db, repo=setup()
    first=await repo.update_account_limits(request())
    assert await repo.update_account_limits(request())==first
    with pytest.raises(OptionDomainError) as error:
        await repo.update_account_limits(request(bp_limit_cash='1200'))
    assert error.value.code=='IDEMPOTENCY_CONFLICT'
    with pytest.raises(OptionDomainError) as error:
        await repo.update_account_limits(request(command_id='stale-save'))
    assert error.value.code=='VERSION_CONFLICT'
    second=await repo.update_account_limits(request(command_id='save-2',expected_version=1,bp_limit_cash='1200'))
    assert second.resource_version==2 and second.bp_limit_cash=='1200'
    assert await repo.update_account_limits(request())==first
    assert len(db.events)==len(db.receipts)==2


@pytest.mark.asyncio
async def test_two_first_saves_do_not_both_win_and_other_account_stays_unconfigured():
    db, repo=setup()
    results=await asyncio.gather(repo.update_account_limits(request()),
        repo.update_account_limits(request(command_id='save-other')),return_exceptions=True)
    assert sum(isinstance(r,OptionDomainError) and r.code=='VERSION_CONFLICT' for r in results)==1
    other=TARGET.model_copy(update=dict(account_id='another-account'))
    assert not (await repo.account_limits(other)).configured
    assert len(db.limits)==1


def budget(**changes):
    return dict(max_open_risk_cash=D(10),bp_limit_cash=D(20),open_risk_cash=D(2),
        free_bp_cash=D(5000),cash_available=D(6000),
        _limits=dict(max_open_risk_cash=D(500),bp_limit_cash=D(1000))) | changes


def capacity(b, bp='300',cash='300',risk='300'):
    ExposureRepository._capacity(b,dict(bp=D(0),cash=D(0),risk=D(0)),D(bp),D(cash),D(risk))


def test_current_user_limits_not_legacy_ceiling_control_subsequent_admission():
    capacity(budget())
    with pytest.raises(OptionDomainError) as error:
        capacity(budget(_limits=dict(max_open_risk_cash=D(200),bp_limit_cash=D(1000))))
    assert error.value.code=='ACCOUNT_RISK_EXCEEDED'
    with pytest.raises(OptionDomainError) as error:
        capacity(budget(_limits=dict(max_open_risk_cash=D(500),bp_limit_cash=D(200))))
    assert error.value.code=='ACCOUNT_BP_EXCEEDED'


@pytest.mark.parametrize('changes,code',[
    ({'free_bp_cash':D(200)},'ACCOUNT_BP_EXCEEDED'),
    ({'cash_available':D(200)},'ACCOUNT_CASH_EXCEEDED'),
    ({'_limits':None},'ACCOUNT_BP_EXCEEDED'),
])
def test_broker_funds_and_unconfigured_legacy_compatibility_still_apply(changes,code):
    with pytest.raises(OptionDomainError) as error:
        capacity(budget(**changes))
    assert error.value.code==code


def renewal_fixture(configured):
    from datetime import timedelta
    from ati_shared_sdk.common.options.canonical import utc_string
    from src.risk_service.exposure_activation import AccountAdmissionPolicy
    scope=AccountScope(broker=TARGET.broker,environment=TARGET.environment,account_id=TARGET.account_id)
    policy=AccountAdmissionPolicy(account=scope,policy_id='renewed',revision=1,source_ref='verified-source',
        baseline_open_risk_cash='0',max_open_risk_cash='500',bp_limit_cash='1000',
        as_of=utc_string(NOW-timedelta(seconds=1)),expires_at=utc_string(NOW+timedelta(hours=1)))
    old=dict(account=scope.model_dump(mode='json'),expires_at=utc_string(NOW-timedelta(seconds=1)))
    current=budget(open_risk_cash=D(0),_limits=dict(max_open_risk_cash=D(500),bp_limit_cash=D(1000)) if configured else None)
    account=SimpleNamespace(observation=SimpleNamespace(execution_target=TARGET,positions=[],unresolved_positions=[],
        open_order_refs=[],stock_inventory=SimpleNamespace(complete=True,positions=[])))
    return current,old,policy,account


def test_configured_renewal_ignores_obsolete_policy_ceilings_but_unconfigured_does_not():
    from src.risk_service.exposure_activation import AccountAdmissionActivation
    AccountAdmissionActivation._flat_paper_renewal(*renewal_fixture(True),NOW)
    with pytest.raises(OptionDomainError) as error:
        AccountAdmissionActivation._flat_paper_renewal(*renewal_fixture(False),NOW)
    assert error.value.code=='ADMISSION_POLICY_CONFLICT'


@pytest.mark.parametrize('mutation',['not_expired','wrong_account','certification','live','baseline','positions','unresolved','orders'])
def test_user_configuration_does_not_bypass_nonmonetary_renewal_proofs(mutation):
    from datetime import timedelta
    from ati_shared_sdk.common.options.canonical import utc_string
    from src.risk_service.exposure_activation import AccountAdmissionActivation
    current,old,policy,account=renewal_fixture(True)
    observation=account.observation
    if mutation=='not_expired':old['expires_at']=utc_string(NOW+timedelta(seconds=1))
    elif mutation=='wrong_account':old['account']={**old['account'],'account_id':'another-account'}
    elif mutation=='certification':old['cash_estimator_certification']='PAPER_CERTIFIED'
    elif mutation=='live':observation.execution_target=TARGET.model_copy(update=dict(environment='LIVE'))
    elif mutation=='baseline':current['open_risk_cash']=D(1)
    elif mutation=='positions':observation.positions=['position']
    elif mutation=='unresolved':observation.unresolved_positions=['position']
    elif mutation=='orders':observation.open_order_refs=['order']
    elif mutation=='stocks':observation.stock_inventory.positions=['stock']
    elif mutation=='incomplete_stocks':observation.stock_inventory.complete=False
    with pytest.raises(OptionDomainError) as error:
        AccountAdmissionActivation._flat_paper_renewal(current,old,policy,account,NOW)
    assert error.value.code=='ADMISSION_POLICY_CONFLICT'
