"""Synthetic native callbacks through real lots, protection, dispatch and ledger.

Only the explicit isolated MariaDB fixture is used. No native connection, order,
fee policy or what-if is called; reported commissions are broker callback facts.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options_events import OptionNativeFee, OptionNativeInterpretation, OptionNativeLeg
from ati_shared_sdk.common.broker.options_events import native_event_facts
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.close_authorization import build_close_authorization
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketEvidence, OptionMarketQuery
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import Quote, ExecutionTarget
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchReceipt
from ati_shared_sdk.common.options.order_events import client_order_reference
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery, evaluate_protection
from ati_shared_sdk.common.options.round_cashflows import project_round_cashflows
from src.orders.options_group_service import OptionGroupService
from src.orders.options_inbox import OptionEventInbox
from tests.broker_sdk.test_options_contract import capability
from tests.orders.test_options_groups_mariadb import database, inputs, prepare, rehash, execution
from tests.orders.test_options_ownership_mariadb import make_service

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize('reason,long_close,long_fill,gross', [
    ('STOP','1.4','1.4','-180'),('TAKE_PROFIT','2.5','2.5','40'),
    ('STOP','1','1.01','-258')])
async def test_native_fills_trigger_one_close_and_late_broker_fees_complete_net_pnl(reason,long_close,long_fill,gross):
    target=ExecutionTarget(account_id='test-'+str(uuid4()),broker='IBKR',environment='PAPER',profile_id='fixture',expected_generation=1)
    async with database(target_override=target) as (groups, fills, sessions, target):
        # The common fixture supplies the actual two-leg round/lot identities.
        spec,opening=inputs(target,suffix=reason.lower())
        now=datetime.now(timezone.utc)
        spec=spec.model_copy(update={'exit_policy':spec.exit_policy.model_copy(update={
            'due_at':utc_string(now+timedelta(hours=1)), 'initial_stop_value':'0.5',
            'take_profit_value':'1.5','trailing_enabled':False,'trailing_distance':None,
            'trailing_activation_profit':None,'rule':None,
            **({'max_exit_slippage':'0'} if long_close=='1' else {})})})
        wire=opening.model_dump(mode='json')
        wire['order_group']['plan_hash']=content_hash('OptionExecutionSpec',spec.model_dump(mode='json'))
        opening=rehash(wire)
        await prepare(groups,sessions,spec,opening,adapter_id='ibkr_paper')
        actual_fills=[]

        async def native_fill(command,index,price):
            details=await groups.details(target,command.order_group.order_group_id)
            leg=command.order_group.legs[index]
            order_id=next(p['order_id'] for p in details['leg_progress'] if p['leg_id']==leg.leg_id)
            fill=execution(command,index).model_copy(update={'price':price,'effective_at':utc_string(now)})
            kwargs=dict(order_id=order_id,fill=fill,raw_ref='synthetic-execDetails-'+fill.fill_id)
            await fills.record_fill(target,**kwargs)
            await fills.record_fill(target,**kwargs)  # Repeated callback is not another fill.
            actual_fills.append((command,leg,fill))

        await native_fill(opening,0,'2')
        await native_fill(opening,1,'0.7')
        ownership=make_service(sessions,target)
        group=opening.order_group
        query=ProtectionOrdersQuery(context=target,protection_session_id=group.protection_session_id,
            basket_id=group.basket_id,round_id=group.round_id,plan_hash=group.plan_hash)
        observed=await ownership.protection_snapshot(query)
        assert observed.ownership.complete and sorted(l.signed_remaining_contracts for l in observed.lots)==[-2,2]
        now=datetime.now(timezone.utc)
        quotes=[]
        for leg in spec.legs:
            data=dict.fromkeys(Quote.model_fields)
            data.update(contract_id=leg.contract.contract_id,bid=long_close if leg.ratio>0 else '0.9',
                ask=str(Decimal(long_close)+Decimal('0.1')) if leg.ratio>0 else '1',bid_size=10,ask_size=10,
                as_of=utc_string(now),received_at=utc_string(now),provider='IBKR',feed='OPRA',quality='EXECUTABLE',
                reference_pricing_allowed=False)
            quotes.append(Quote.model_validate(data))
        market_query=OptionMarketQuery(context=target,legs=spec.legs,bindings=spec.bindings,purpose='PROTECTION',
            max_age_ms=3000,max_leg_skew_ms=1000)
        market_wire=dict(query=market_query.model_dump(mode='json'),snapshot_id='synthetic-current-bbo',feed='OPRA',
            quotes=[q.model_dump(mode='json') for q in quotes],missing_contract_ids=[],observed_at=utc_string(now),
            expires_at=utc_string(now+timedelta(seconds=3)),capability_revision='synthetic-native',
            capability_status='PAPER_CERTIFIED',executable=True,quality_reasons=[],
            execution_shape=dataclass_to_payload(capability(market_scope(target),'PAPER_CERTIFIED').shapes[0]))
        market=OptionMarketEvidence(snapshot_hash=digest(market_wire),**market_wire)
        state=N(actual_legs=[N(leg_id=l.leg_id,signed_contracts=l.ratio*spec.groups) for l in spec.legs],
            effective_stop_value='0.5',highwater_value=None,execution_target=target,active_close_group_id=None,
            round_id=group.round_id,plan_hash=group.plan_hash,protection_session_id=group.protection_session_id,
            guardian_epoch=1,guardian_owner='guardian',lease_expires_at=utc_string(now+timedelta(minutes=1)))
        details=N(spec=spec,session=state,orders_evidence=observed,
            account_evidence=N(complete=True,require_fresh=Mock(),ownership=observed.ownership),health_reasons=[],
            close_reason=None,trailing_active=False,leg_stops={},leg_targets={},underlying_stop=None,
            exit_policy_override=None,effective_due_at=None,requested_groups=None,
            active_close_intent_id='synthetic-'+reason,residual_exit=False,recovery=None,replacement_receipt=None,
            market_evidence=market)
        decision,_,_,reasons=evaluate_protection(details,market,now=now)
        assert decision.action=='CLOSE' and decision.reason==reason and not reasons
        authority=build_close_authorization(details,now=now,group_id=target.account_id+'-close',
            command_id='synthetic-close',permit_id='synthetic-owned-close')
        closing=authority.command
        if long_close=='1':
            assert closing.order_group.signed_limit=='-0.01'  # Passive one-tick credit, never an added debit.
        assert closing.order_group.action=='CLOSE' and all(l.position_intent.endswith('_TO_CLOSE') for l in closing.order_group.legs)
        receipt=await groups.accept(closing,spec,adapter_id='ibkr_paper',issuer='risk',
            guardian_instance_id='guardian',close_permit=authority.permit)
        assert await groups.accept(closing,spec,adapter_id='ibkr_paper',issuer='risk',
            guardian_instance_id='guardian',close_permit=authority.permit)==receipt

        async def send(command,*,recover=False):
            assert command==closing and not recover
            return OptionDispatchReceipt(command_hash=command.payload_hash,native=dict(command_id=command.order_group.command_id,
                client_order_id=client_order_reference(target,command.order_group.order_group_id),parent_order_ref='synthetic-native-close',
                status='ACKNOWLEDGED',requested_groups=2,filled_groups=0,remaining_groups=2,residual_exposure=False,
                observed_at=utc_string(now),legs=[dict(leg_id=l.leg_id,canonical_id=l.contract_id,
                    broker_order_ref='synthetic-native-close',filled_contracts=0,remaining_contracts=2) for l in command.order_group.legs]))
        native=N(submit_option_group=AsyncMock(side_effect=send),
            preview_option_order=AsyncMock(side_effect=AssertionError('No pre-entry hypothetical CLOSE what-if')))
        service=OptionGroupService(groups,guard=N(guard=AsyncMock()),risk=None,runner=native)
        await service.dispatch(closing)
        await native_fill(closing,0,long_fill)  # Actual synthetic callback can improve from the quoted boundary.
        await native_fill(closing,1,'1')
        with pytest.raises(OptionDomainError,match='DISPATCH_NOT_PENDING'):await service.dispatch(closing)
        native.submit_option_group.assert_awaited_once()
        native.preview_option_order.assert_not_awaited()
        before=project_round_cashflows(await ownership.research_snapshot(query))
        assert before.quantities_agree and before.delivery_flat and not any(before.quantities.values())
        assert before.entry_cashflow+before.exit_cashflow==Decimal(gross)
        assert before.fees_cash is None and before.net_cashflow is None and len(before.missing_fee_fill_ids)==4

        inbox=OptionEventInbox(sessions)
        for command,leg,fill in actual_fills:
            report=dict(execId=fill.broker_execution_id,commission='1.3',currency='USD')
            raw=canonical_bytes(dict(source='commissionReportEvent',commissionReport=report,synthetic=True))
            parent='synthetic-native-'+command.order_group.action.lower()
            interpreted=OptionNativeInterpretation(market_scope(target),parent,
                client_order_reference(target,command.order_group.order_group_id),'synthetic-session',None,fill.effective_at,
                (OptionNativeLeg(parent,leg.contract_id,leg.side,100),),(),
                fees=(OptionNativeFee(parent,report['execId'],report['commission'],report['currency'],fill.effective_at),))
            for _ in range(2):
                retained=await inbox.receive(target,source='IBKR_COMMISSION_REPORT',raw_payload=raw,native_event_id=report['execId'])
                await inbox.stage(target,retained['receipt_id'],native_event_facts(interpreted))
                assert (await inbox.apply(target,retained['receipt_id']))['processing_state']=='APPLIED'
        after=project_round_cashflows(await ownership.research_snapshot(query))
        assert after.fill_count==4 and after.total_traded_contracts==8 and not any(after.quantities.values())
        assert after.quantities_agree and after.delivery_flat and after.fees_cash==Decimal('5.2')
        assert after.net_cashflow==Decimal(gross)-Decimal('5.2') and not after.fees_final
        native.submit_option_group.assert_awaited_once()
