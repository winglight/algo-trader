"""Price protection for held contracts beside an existing partial USER close."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.market import OptionMarketEvidence
from ati_shared_sdk.common.options.models import ExecutionTarget, OptionExitPolicy, ProtectionSession
from ati_shared_sdk.common.options.protection import ProtectionDetails, ProtectionOrdersQuery
from src.orders.options_ownership_evidence import OptionOwnershipRepository
from src.risk_service.options_protection import ACCOUNT_UNOBSERVED, OptionProtectionRepository, quote_rule_eligible
from tests.orders.test_options_groups_mariadb import close, closing, database as orders_db, inputs, prepare, record
from tests.risk_service.test_exposure_repository_mariadb import database as risk_db
from tests.risk_service.test_options_runtime_events import runtime
from tests.risk_service.test_options_trigger_authority import scenario


def market_book(spec, long_bid):
    _, _, sample = scenario()
    wire = sample.model_dump(mode='json', exclude={'snapshot_hash'})
    wire['query'].update(context=spec.execution_target.model_dump(mode='json'),
        legs=[leg.model_dump(mode='json') for leg in spec.legs], bindings=[b.model_dump(mode='json') for b in spec.bindings])
    wire['quotes'][0].update(bid=long_bid, ask='2.1')
    wire['quotes'][1].update(bid='0.49', ask='0.5')
    return OptionMarketEvidence(**wire, snapshot_hash=digest(wire))


@pytest.mark.asyncio
async def test_partial_quote_ratchets_once_and_upgrades_original_intent_while_same_native_group_is_pending():
    async with risk_db() as (exposure, scope, _, sessions):
        target = ExecutionTarget(**scope.model_dump(), profile_id='profile', expected_generation=7)
        repo = OptionProtectionRepository(exposure)
        sql = (Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
        block = sql.split('-- ATI_OPTIONS_V9_PROTECTION_BEGIN')[1].split('-- ATI_OPTIONS_V9_PROTECTION_END')[0]
        async with sessions() as session:
            for statement in block.split(';'):
                if statement.strip():
                    await session.execute(statement)
        async with orders_db(target) as (groups, fills, order_sessions, _):
            spec, opening = inputs(target)
            await prepare(groups, order_sessions, spec, opening)
            for leg in (0, 1):
                await record(groups, fills, target, opening, leg_index=leg)
            closing_one, permit = closing(opening, target, quantity=1)
            await close(groups, spec, closing_one, permit)
            group = closing_one.order_group
            q = ProtectionOrdersQuery(context=target, basket_id=group.basket_id, round_id=group.round_id,
                protection_session_id=group.protection_session_id, plan_hash=group.plan_hash)
            orders = OptionOwnershipRepository(order_sessions)
            proof = await orders.snapshot(target, observed_runner_head=0, protection_query=q)
            now = datetime.now(timezone.utc)
            policy = spec.exit_policy.model_dump(mode='json')
            prices = [dict(leg_id=leg.leg_id, entry='1.8' if leg.ratio>0 else '1.2',
                stop='1.4' if leg.ratio>0 else '1.6', take_profit='3' if leg.ratio>0 else '0.6') for leg in spec.legs]
            policy.update(due_at=utc_string(now+timedelta(hours=1)), trailing_enabled=True, trailing_activation_profit='0',
                trailing_distance='0.2', rule=dict(mode='trailLeg', leg_prices=prices, keep_take_profit=False,
                    underlying_direction=None, underlying_stop=None))
            state = ProtectionSession(protection_session_id=q.protection_session_id, round_id=q.round_id, plan_hash=q.plan_hash,
                execution_target=target, status='EXIT_WORKING', actual_legs=[dict(leg_id=l.leg_id,
                    signed_contracts=l.signed_remaining_contracts) for l in proof.lots], effective_stop_value=policy['initial_stop_value'],
                highwater_value=None, guardian_owner='guardian', guardian_epoch=1, lease_expires_at=utc_string(now+timedelta(seconds=60)),
                active_close_group_id=group.order_group_id, orders_checkpoint=proof.checkpoint, account_checkpoint='account', resource_version=1)
            initial = ProtectionDetails(session=state, spec=spec, reservation_id=None, health_reasons=[], close_reason='USER',
                requested_groups=1, active_close_intent_id=group.intent_id, orders_evidence=proof,
                exit_policy_override=OptionExitPolicy.model_validate(policy))
            async with sessions() as session:
                await repo._save(session, initial, 'PROTECTION_TRACKING_STARTED', create=True)
            try:
                assert quote_rule_eligible(initial)
                for blocked in ('RECOVERING','FLAT_PENDING_RECONCILE','RESIDUAL_EXPOSURE'):
                    assert not quote_rule_eligible(initial.model_copy(update={'session':state.model_copy(update={'status':blocked})}))
                assert not quote_rule_eligible(initial.model_copy(update={'requested_groups':None}))
                assert not quote_rule_eligible(initial.model_copy(update={'requested_groups':2}))
                assert not quote_rule_eligible(initial.model_copy(update={'session':state.model_copy(update={'actual_legs':[]})}))
                selected = initial.model_copy(update={'managed_leg_exits':True, 'selected_leg_ids':[spec.legs[1].leg_id]})
                assert quote_rule_eligible(selected)
                assert not quote_rule_eligible(selected.model_copy(update={'selected_leg_ids':[spec.legs[0].leg_id]}))
                unknown = proof.groups[-1].model_copy(update={'order_group':group.model_copy(update={'status':'SUBMISSION_UNKNOWN'})})
                assert not quote_rule_eligible(initial.model_copy(update={'orders_evidence':proof.model_copy(update={'groups':[unknown]})}))
                actor = runtime()
                actor.details[q.protection_session_id] = initial
                actor.has_quotes = Mock(return_value=True)
                actor.enqueue = Mock()
                quote = market_book(spec, '2')
                async def evaluate(details, **options):
                    return await repo.evaluate(q.protection_session_id, target, owner='guardian', epoch=1,
                        market=quote, **options)
                actor.guardian.evaluate = AsyncMock(side_effect=evaluate)
                async def tick():
                    actor.quote_changed(q.protection_session_id)
                    await actor.price_tasks[q.protection_session_id]
                    return await repo.get(q.protection_session_id, target)
                try:
                    raised = await tick()
                    assert raised.leg_stops.get(spec.legs[0].leg_id) == '1.8', (raised.last_evaluation, actor.guardian.repository.input_failure.await_args)
                    assert raised.requested_groups == 1
                    assert (await tick()).session.resource_version == raised.session.resource_version
                    actor.enqueue.assert_not_called()
                    quote = market_book(spec, '1.56')
                    breached = await tick()
                    assert breached.last_evaluation.reason == 'STOP'
                    assert breached.active_close_intent_id == group.intent_id and breached.requested_groups is None
                    assert breached.session.active_close_group_id == group.order_group_id and breached.close_authorization is None
                    actor.enqueue.assert_called_once_with(q.protection_session_id, observe=True)
                    assert not quote_rule_eligible(breached)
                    delayed = await evaluate(initial, armed_only=True, observation_only=True)
                    assert delayed.session.resource_version == breached.session.resource_version
                    for leg in (0,1):
                        await record(groups, fills, target, closing_one, leg_index=leg, quantity=1)
                    remaining = await orders.snapshot(target, observed_runner_head=0, protection_query=q)
                    assert len(remaining.groups) == 2 and all(abs(l.signed_remaining_contracts)==1 for l in remaining.lots)
                    updated = await repo.record_inputs(remaining, ACCOUNT_UNOBSERVED, owner='guardian', epoch=1)
                    assert updated.active_close_intent_id == group.intent_id and updated.requested_groups is None
                    assert all(abs(l.signed_contracts)==1 for l in updated.session.actual_legs)
                finally:
                    await actor.close()
            finally:
                async with sessions() as session:
                    await session.execute('DELETE FROM option_protection_session WHERE session_id=:id', {'id':q.protection_session_id})
