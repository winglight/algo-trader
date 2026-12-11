"""Risk adapter semantics over validated protection envelopes; no broker or DB IO."""
import json
from pathlib import Path
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import pytest
from ati_shared_sdk.common.options.market import OptionMarketEvidence, OptionMarketQuery
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionExitPolicy, Quote
from ati_shared_sdk.common.options.protection import ProtectionDetails, ProtectionTighten
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.orders_control import WriterLease
from ati_shared_sdk.common.options.trail_mode import OptionTrailMode, ProtectionTrailToggle
from src.risk_service.options_protection import OptionProtectionRepository

FIXTURE=Path(__file__).parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json'

class Repository(OptionProtectionRepository):
    def __init__(self, value):self.value=value;self.saved=[]
    async def _read(self, session, identity, target):return self.value
    async def _command(self,target,command_id,operation,body,apply,**kw):return await apply(None)
    async def _save(self,session,details,operation,**kw):self.value=details;self.saved.append(operation);return details


def scenario():
    golden=json.loads(FIXTURE.read_text());spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    state={**golden['protection_at_prepare'],'status':'ARMED','effective_stop_value':str(Decimal(spec.exit_policy.initial_stop_value)+Decimal('.2'))}
    value=ProtectionDetails(session=state,spec=spec,reservation_id='reservation',health_reasons=[],active_close_intent_id=None,close_reason=None,requested_groups=None)
    return Repository(value),spec


def command(repo,spec,**updates):
    policy=spec.exit_policy.model_dump(mode='json');policy['take_profit_value']=str(Decimal(policy['take_profit_value'])+1)
    data=dict(context=spec.execution_target,command_id='revision',expected_version=repo.value.session.resource_version,new_stop_value=spec.exit_policy.initial_stop_value,reason='USER',exit_policy=OptionExitPolicy.model_validate(policy),price_revision=True)
    data.update(updates);return ProtectionTighten(**data)


@pytest.mark.asyncio
async def test_risk_adapter_applies_explicit_fixed_price_revision_without_cost_mutation():
    repo,spec=scenario();old=repo.value
    result=await repo.change(old.session.protection_session_id,command(repo,spec))
    assert result.spec==spec and result.session.actual_legs==old.session.actual_legs
    assert result.session.effective_stop_value==spec.exit_policy.initial_stop_value
    assert result.exit_policy_override.take_profit_value!=spec.exit_policy.take_profit_value
    assert repo.saved==['REVISE_PRICES']


@pytest.mark.asyncio
async def test_editing_protection_after_an_expired_exit_cannot_revive_the_exit():
    from src.risk_service.options_exit_session import ExitCalendar
    repo, spec = scenario()
    repo.value = repo._change(repo.value, active_close_intent_id='expired-exit', close_reason='USER',
        health_reasons=['EXIT_SESSION_EXPIRED'], session={'status': 'EXIT_REQUESTED',
            'actual_legs': [dict(leg_id=leg.leg_id, signed_contracts=leg.ratio) for leg in spec.legs]})
    result = await repo.change(repo.value.session.protection_session_id, command(repo, spec))
    assert result.exit_policy_override.take_profit_value != spec.exit_policy.take_profit_value
    assert result.active_close_intent_id == 'expired-exit'
    assert result.health_reasons == ['EXIT_SESSION_EXPIRED']
    with pytest.raises(OptionDomainError, match='EXIT_SESSION_EXPIRED'):
        await ExitCalendar(None).dispatch_wait(result, spec.legs,
            now=utc_datetime(spec.confirmation.confirmed_at))


@pytest.mark.asyncio
async def test_expired_exit_does_not_allow_editing_while_a_close_can_still_be_working():
    repo, spec = scenario()
    repo.value = repo._change(repo.value, active_close_intent_id='expired-exit', close_reason='USER',
        health_reasons=['EXIT_SESSION_EXPIRED'], session={'status': 'EXIT_WORKING',
            'active_close_group_id': 'old-close',
            'actual_legs': [dict(leg_id=leg.leg_id, signed_contracts=leg.ratio) for leg in spec.legs]})
    with pytest.raises(OptionDomainError, match='EXIT_AMENDMENT_UNAVAILABLE'):
        await repo.change(repo.value.session.protection_session_id, command(repo, spec))


@pytest.mark.asyncio
@pytest.mark.parametrize('changed_owner', [True,False])
async def test_guardian_lease_only_fences_price_edit_when_writer_changes(monkeypatch, changed_owner):
    repo,spec=scenario()
    now=utc_datetime(spec.confirmation.confirmed_at)
    repo.value=repo._change(repo.value,session=dict(guardian_owner='first',guardian_epoch=2,
        lease_expires_at=utc_string(now+timedelta(seconds=30))))
    @asynccontextmanager
    async def sessions():yield None
    repo.sessions=sessions
    repo.exposure=SimpleNamespace(_lock=AsyncMock())
    repo._now=AsyncMock(return_value=now)
    monkeypatch.setattr('src.risk_service.options_protection.notify_committed',lambda *_:None)
    state=repo.value.session
    edit=command(repo,spec)
    expiry=utc_string(now+timedelta(seconds=60))
    lease=WriterLease(execution_target=spec.execution_target,protection_session_id=state.protection_session_id,
        guardian_instance_id='next' if changed_owner else 'first',guardian_epoch=3 if changed_owner else 2,
        expires_at=expiry,resource_version=3)
    renewal=await repo.record_lease(lease)
    assert renewal.session.lease_expires_at==expiry
    assert await repo.record_lease(lease) == renewal
    assert repo.saved == ['GUARDIAN_WRITER_CHANGED' if changed_owner else 'GUARDIAN_LEASE_OBSERVED']
    if changed_owner:
        assert renewal.session.resource_version>state.resource_version
        with pytest.raises(OptionDomainError,match='EXIT_AMENDMENT_UNAVAILABLE'):
            await repo.change(state.protection_session_id,edit)
    else:
        assert renewal.session.resource_version==state.resource_version
        result=await repo.change(state.protection_session_id,edit)
        assert result.session.resource_version>state.resource_version


@pytest.mark.asyncio
async def test_revision_requires_current_version_reconciled_holding_and_original_floor():
    for kind in ['stale','exit','floor','missing_policy']:
        repo,spec=scenario();kwargs={}
        if kind=='stale':kwargs['expected_version']=999
        if kind=='exit':repo.value=repo._change(repo.value,session={'status':'EXIT_REQUESTED'})
        if kind=='floor':
            wire=spec.exit_policy.model_dump(mode='json');wire['initial_stop_value']='-999';kwargs.update(exit_policy=OptionExitPolicy.model_validate(wire),new_stop_value='-999')
        if kind=='missing_policy':kwargs.update(exit_policy=None)
        with pytest.raises(OptionDomainError):await repo.change(repo.value.session.protection_session_id,command(repo,spec,**kwargs))
        assert not repo.saved


@pytest.mark.asyncio
async def test_legacy_tighten_still_refuses_to_restore_a_lower_fixed_stop():
    repo,spec=scenario()
    with pytest.raises(OptionDomainError,match='STOP_LOOSENING_FORBIDDEN'):
        await repo.change(repo.value.session.protection_session_id,command(repo,spec,price_revision=False))
    assert not repo.saved


@pytest.mark.asyncio
async def test_freeze_does_not_need_market_and_cannot_overwrite_a_pending_close():
    repo, spec = scenario()
    repo._now = AsyncMock(return_value=utc_datetime(spec.entry_policy.valid_from))
    policy = spec.exit_policy.model_dump(mode='json')
    legs = spec.legs
    policy['rule'] = dict(mode='any', underlying_direction=None, underlying_stop=None, keep_take_profit=True,
        leg_prices=[dict(leg_id=leg.leg_id, entry='1', stop='0.6' if leg.ratio > 0 else '1.4',
                         take_profit='1.6' if leg.ratio > 0 else '0.4') for leg in legs])
    stops = {legs[0].leg_id: '1.12', legs[1].leg_id: '0.92'}
    targets = {legs[0].leg_id: '1.9', legs[1].leg_id: '0.3'}
    repo.value = repo._change(repo.value, reservation_id=None, trail_revision=3,
        trail_mode=OptionTrailMode(enabled=True, distances={}, quote_times={}),
        leg_stops=stops, leg_targets=targets, trailing_active=True,
        exit_policy_override=OptionExitPolicy.model_validate(policy),
        session={'actual_legs': [dict(leg_id=leg.leg_id, signed_contracts=leg.ratio) for leg in legs]})
    identity = repo.value.session.protection_session_id
    request = ProtectionTrailToggle(context=spec.execution_target, command_id='freeze', expected_revision=3, enabled=False)
    frozen = await repo.set_trail(identity, request)
    assert not frozen.trail_mode.enabled and frozen.trail_revision == 4
    assert frozen.leg_stops == stops and frozen.leg_targets == targets
    assert frozen.account_evidence is None and frozen.market_evidence is None
    with pytest.raises(OptionDomainError, match='TRAIL_REVISION_CHANGED'):
        await repo.set_trail(identity, request)
    enable = request.model_copy(update={'command_id': 'enable', 'expected_revision': 4, 'enabled': True})
    repo.value = repo._change(frozen, active_close_intent_id='close-triggered',
                             session={'status':'EXIT_REQUESTED'})
    for kind in ['IMMEDIATE', 'AFTER_PROFIT_TARGET']:
        with pytest.raises(OptionDomainError, match='TRAIL_EXIT_IN_PROGRESS'):
            await repo.set_trail(identity, enable.model_copy(update={'kind':kind}))
    assert repo.value.trail_revision == 4
    repo.value = repo._change(repo.value, health_reasons=['EXIT_SESSION_EXPIRED'], trail_activation_pending=True)
    with pytest.raises(OptionDomainError, match='TRAIL_EXIT_DEADLINE_REACHED'):
        await repo.set_trail(identity, enable.model_copy(update={'kind':'AFTER_PROFIT_TARGET'}))
    disabled = await repo.set_trail(identity, request.model_copy(update={'expected_revision':4}))
    assert not disabled.trail_activation_pending and disabled.active_close_intent_id == 'close-triggered'


@pytest.mark.asyncio
@pytest.mark.parametrize('signal', ['no_market','current','crossed'])
async def test_trail_settings_apply_without_source_io_then_use_guardian_quotes(monkeypatch, signal):
    from src.risk_service.options_protection import ExitState
    repo, spec = scenario()
    now = utc_datetime(spec.entry_policy.valid_from)
    repo._now = AsyncMock(return_value=now)
    repo._writer = AsyncMock()
    repo.exposure = SimpleNamespace(_lock=AsyncMock(return_value={'global_halt':False}))

    @asynccontextmanager
    async def sessions():
        yield None

    repo.sessions = sessions
    monkeypatch.setattr('src.risk_service.options_protection.notify_committed', lambda *_:None)
    policy = spec.exit_policy.model_dump(mode='json')
    policy['rule'] = dict(mode='any', underlying_direction=None, underlying_stop=None, keep_take_profit=True,
        leg_prices=[dict(leg_id=leg.leg_id, entry='1', stop='0.6' if leg.ratio > 0 else '1.4',
                         take_profit='1.6' if leg.ratio > 0 else '0.4') for leg in spec.legs])
    repo.value = repo._change(repo.value, reservation_id=None,
        exit_policy_override=OptionExitPolicy.model_validate(policy),
        session={'status':'RECOVERING','actual_legs':[
            dict(leg_id=leg.leg_id,signed_contracts=leg.ratio) for leg in spec.legs]})
    query = OptionMarketQuery(context=spec.execution_target, legs=spec.legs, bindings=spec.bindings,
        purpose='PROTECTION', max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms)
    quotes = [Quote.model_validate({**dict.fromkeys(Quote.model_fields),
        'contract_id':leg.contract.contract_id,'bid':'1','ask':'1.02','as_of':utc_string(now),
        'bid_size':10,'ask_size':10,'received_at':utc_string(now),'provider':spec.execution_target.broker,
        'feed':'INDICATIVE','quality':'RESEARCH_ONLY','reference_pricing_allowed':True}).model_dump(mode='json')
        for leg in spec.legs]
    snapshot = dict(query=query.model_dump(mode='json'), snapshot_id='trail-fixture', feed='INDICATIVE', quotes=quotes,
        missing_contract_ids=[], observed_at=utc_string(now), expires_at=utc_string(now+timedelta(milliseconds=100)),
        capability_revision='fixture', capability_status='IMPLEMENTED', executable=True, quality_reasons=[])
    quote = OptionMarketEvidence(**snapshot, snapshot_hash=digest(snapshot))
    state = ExitState(Decimal(repo.value.session.effective_stop_value))

    def evaluate(details, market, **kwargs):
        if market is None:
            return SimpleNamespace(action='RECONCILE',reason='MARKET_DATA_UNAVAILABLE',state=state), None, None, ['MARKET_DATA_UNAVAILABLE']
        return SimpleNamespace(action='CLOSE' if signal=='crossed' else 'HOLD',
            reason='STOP' if signal=='crossed' else None,state=state), '1', None, []

    evaluator = Mock(side_effect=evaluate)
    monkeypatch.setattr('src.risk_service.options_protection.evaluate_protection', evaluator)
    request = ProtectionTrailToggle(context=spec.execution_target, command_id='enable-trail', expected_revision=0, enabled=True)
    identity = repo.value.session.protection_session_id
    requested = await repo.set_trail(identity, request)
    evaluator.assert_not_called()
    assert requested.trail_activation_pending and requested.trail_mode is None
    result = await repo.evaluate(identity,spec.execution_target,owner='guardian',epoch=2,
                                 market=None if signal=='no_market' else quote)
    assert result.trail_revision == 1
    if signal == 'current':
        assert result.trail_mode.enabled and not result.trail_activation_pending
        assert result.leg_stops == {spec.legs[0].leg_id: '0.6', spec.legs[1].leg_id: '1.4'}
    else:
        assert result.trail_mode is None and result.trail_activation_pending
        assert (result.close_reason == 'STOP') == (signal == 'crossed')
