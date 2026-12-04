"""Risk adapter semantics over validated protection envelopes; no broker or DB IO."""
import asyncio
import json
from pathlib import Path
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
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
    with pytest.raises(OptionDomainError, match='TRAIL_QUOTE_UNAVAILABLE'):
        await repo.set_trail(identity, enable)
    repo.value = repo._change(frozen, active_close_intent_id='close-triggered',
                             session={'status': 'EXIT_REQUESTED'})
    with pytest.raises(OptionDomainError, match='TRAIL_HOLDING_UNAVAILABLE'):
        await repo.set_trail(identity, enable)
    assert repo.saved == ['TRAIL_MODE_CHANGED']


@pytest.mark.asyncio
@pytest.mark.parametrize('during_refresh', ['current', 'exit', 'crossed', 'revision_changed', 'ownership_unknown',
    'deadline', 'stream_recovered'])
async def test_enable_trail_refreshes_missing_quote_once_and_rechecks_protection(monkeypatch, during_refresh):
    repo, spec = scenario()
    now = utc_datetime(spec.entry_policy.valid_from)
    repo._now = AsyncMock(return_value=now)
    policy = spec.exit_policy.model_dump(mode='json')
    policy['rule'] = dict(mode='any', underlying_direction=None, underlying_stop=None, keep_take_profit=True,
        leg_prices=[dict(leg_id=leg.leg_id, entry='1', stop='0.6' if leg.ratio > 0 else '1.4',
                         take_profit='1.6' if leg.ratio > 0 else '0.4') for leg in spec.legs])
    repo.value = repo._change(repo.value, reservation_id=None, exit_policy_override=OptionExitPolicy.model_validate(policy),
        session={'actual_legs': [dict(leg_id=leg.leg_id, signed_contracts=leg.ratio) for leg in spec.legs]})
    before = repo.value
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

    def evaluate(details, market, *, now):
        if market is None:
            reasons = ['OWNERSHIP_REVIEW_REQUIRED'] if during_refresh == 'ownership_unknown' else ['MARKET_DATA_UNAVAILABLE']
            return SimpleNamespace(action='RECONCILE'), None, None, reasons
        assert market is quote
        return SimpleNamespace(action='CLOSE' if during_refresh == 'crossed' else 'HOLD'), '1', None, []

    async def refresh(scope):
        assert scope == before and repo.saved == []
        if during_refresh == 'exit':
            repo.value = repo._change(before, active_close_intent_id='triggered', session={'status':'EXIT_REQUESTED'})
        if during_refresh == 'revision_changed':
            repo.value = repo._change(before, trail_revision=1)
        if during_refresh in {'deadline', 'stream_recovered'}:
            if during_refresh == 'stream_recovered':
                repo.value = before.model_copy(update={'market_evidence':quote})
            await asyncio.Future()
        return quote

    monkeypatch.setattr('src.risk_service.options_protection.evaluate_protection', evaluate)
    monkeypatch.setattr('src.risk_service.options_protection.TRAIL_QUOTE_REFRESH_SECONDS', .015)
    read_market = AsyncMock(side_effect=refresh)
    request = ProtectionTrailToggle(context=spec.execution_target, command_id='refresh-trail', expected_revision=0, enabled=True)
    if during_refresh in {'current', 'stream_recovered'}:
        result = await repo.set_trail(before.session.protection_session_id, request, read_market=read_market)
        assert result.trail_mode.enabled and result.trail_revision == 1
        assert result.leg_stops == {spec.legs[0].leg_id: '0.6', spec.legs[1].leg_id: '1.4'}
        assert repo.saved == ['TRAIL_MODE_CHANGED']
    else:
        code = {'exit':'TRAIL_HOLDING_UNAVAILABLE', 'crossed':'TRAIL_LEVEL_CROSSED',
                'revision_changed':'TRAIL_REVISION_CHANGED', 'ownership_unknown':'TRAIL_QUOTE_UNAVAILABLE',
                'deadline':'TRAIL_QUOTE_UNAVAILABLE'}[during_refresh]
        with pytest.raises(OptionDomainError, match=code):
            await repo.set_trail(before.session.protection_session_id, request, read_market=read_market)
        assert repo.saved == []
    assert read_market.await_count == (0 if during_refresh == 'ownership_unknown' else 1)
