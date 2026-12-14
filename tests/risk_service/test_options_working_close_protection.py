from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketEvidence
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.protection import ProtectionDetails, ProtectionOrdersEvidence
from src.risk_service.options_guardian import OptionGuardian
from src.risk_service.options_protection import OptionProtectionRepository
from tests.broker_sdk.test_options_contract import capability
from tests.orders.test_options_groups_mariadb import closing, inputs
from tests.risk_service.test_options_runtime_events import runtime
from tests.risk_service.test_options_trigger_authority import scenario


@pytest.fixture
def working_exit():
    now, sample, book = scenario()
    target = sample.spec.execution_target
    order_policy = sample.spec.order_policy.model_copy(update={'max_attempts': 3})
    spec = sample.spec.model_copy(update={'order_policy': order_policy})
    _, opening = inputs(target)
    close, _ = closing(opening, target)
    group = close.order_group.model_copy(update={'status': 'ACKNOWLEDGED'})
    lots = [dict(lot_id=leg.leg_id, leg_id=leg.leg_id, contract_id=leg.contract.contract_id,
        signed_remaining_contracts=leg.ratio * group.groups, reserved_close_contracts=group.groups)
        for leg in sample.spec.legs]
    order_wire = dict(
        query=dict(context=target.model_dump(mode='json'), basket_id=group.basket_id, round_id=group.round_id,
            plan_hash=group.plan_hash, protection_session_id=group.protection_session_id),
        ownership=dict(execution_target=target.model_dump(mode='json'), as_of=utc_string(now), checkpoint='ownership',
            complete=True, allocated_lifecycle_refs=[], unresolved_order_refs=[], owned_order_refs=[],
            lots=[dict(lot_id=lot['lot_id'], contract_id=lot['contract_id'], basket_id=group.basket_id,
                round_id=group.round_id, signed_remaining_contracts=lot['signed_remaining_contracts'],
                source_ref='open-fill') for lot in lots]),
        financial_sequence=1, raw_sequence=1, lots=lots,
        groups=[dict(order_group=group.model_dump(mode='json'), resource_version=2,
            active_close=True, dispatch_attempted=True, progress_reasons=[])])
    orders = ProtectionOrdersEvidence(**order_wire, checkpoint=digest(order_wire))
    protected = ProtectionDetails(spec=spec, reservation_id=None, health_reasons=[], orders_evidence=orders,
        active_close_intent_id=group.intent_id, close_reason='USER', requested_groups=None,
        session=dict(protection_session_id=group.protection_session_id, round_id=group.round_id, plan_hash=group.plan_hash,
            execution_target=target, guardian_owner='guardian', guardian_epoch=1, status='EXIT_WORKING',
            active_close_group_id=group.order_group_id, actual_legs=[dict(leg_id=lot['leg_id'],
                signed_contracts=lot['signed_remaining_contracts']) for lot in lots], orders_checkpoint=orders.checkpoint,
            account_checkpoint='account', resource_version=1, lease_expires_at=utc_string(now + timedelta(seconds=30)),
            effective_stop_value=sample.spec.exit_policy.initial_stop_value, highwater_value=None))
    book_wire = book.model_dump(mode='json', exclude={'snapshot_hash'})
    book_wire['execution_shape'] = dataclass_to_payload(capability(market_scope(target), 'PAPER_CERTIFIED').shapes[0])
    book = OptionMarketEvidence(**book_wire, snapshot_hash=digest(book_wire))
    return now, protected, book


@pytest.mark.asyncio
async def test_stop_breach_behind_a_working_manual_close_wakes_the_same_intent(working_exit):
    now, details, market = working_exit
    state = details.session

    @asynccontextmanager
    async def sessions():
        yield None

    repo = OptionProtectionRepository(SimpleNamespace(sessions=sessions, _lock=AsyncMock(return_value={'global_halt': False})))
    repo._read = AsyncMock(return_value=details)
    repo._now = AsyncMock(return_value=now)
    repo._save = AsyncMock(side_effect=lambda _, result, kind: result)
    actor = runtime()
    actor.details[state.protection_session_id] = details
    actor.has_quotes = Mock(return_value=True)
    actor.enqueue = Mock()

    async def evaluate(_, **kwargs):
        return await repo.evaluate(state.protection_session_id, state.execution_target,
            owner='guardian', epoch=1, market=market, **kwargs)

    actor.guardian.evaluate = AsyncMock(side_effect=evaluate)
    try:
        actor.quote_changed(state.protection_session_id)
        await actor.price_tasks[state.protection_session_id]
        updated = actor.details[state.protection_session_id]
        assert updated.close_reason == 'STOP'
        assert updated.active_close_intent_id == details.active_close_intent_id
        assert updated.session.active_close_group_id == details.session.active_close_group_id
        assert repo._save.await_args.args[-1] == 'PROTECTION_EXIT_TRIGGERED'
        actor.enqueue.assert_called_once_with(state.protection_session_id, observe=True)
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_late_peak_cannot_change_protection_after_gap_and_restart(working_exit):
    now, details, market = working_exit
    armed = details.session.model_copy(update={'status': 'ARMED', 'active_close_group_id': None})
    policy = details.spec.exit_policy.model_copy(update={'take_profit_value': None})
    details = details.model_copy(update={'session': armed, 'active_close_intent_id': None, 'close_reason': None,
                                         'exit_policy_override': policy})

    def book(quoted_at, bid):
        wire = market.model_dump(mode='json', exclude={'snapshot_hash'})
        for quote in wire['quotes']:
            quote['as_of'] = utc_string(quoted_at)
            quote['received_at'] = utc_string(now + timedelta(milliseconds=300))
        wire['observed_at'] = utc_string(now + timedelta(milliseconds=300))
        long_leg = next(leg for leg in details.spec.legs if leg.ratio > 0)
        long_quote = next(quote for quote in wire['quotes'] if quote['contract_id'] == long_leg.contract.contract_id)
        long_quote['bid'] = long_quote['ask'] = bid
        return OptionMarketEvidence(**wire, snapshot_hash=digest(wire))

    @asynccontextmanager
    async def sessions():
        yield None

    repo = OptionProtectionRepository(SimpleNamespace(sessions=sessions, _lock=AsyncMock(return_value={'global_halt': False})))
    repo._read = AsyncMock(return_value=details)
    repo._now = AsyncMock(return_value=now + timedelta(milliseconds=400))
    repo._save = AsyncMock(side_effect=lambda _, result, kind: result)

    async def observe(snapshot):
        return await repo.evaluate(armed.protection_session_id, armed.execution_target, owner='guardian', epoch=1, market=snapshot)

    current = await observe(book(now, '3'))
    assert current.last_evaluation.action == 'HOLD'
    assert current.session.highwater_value is not None
    assert current.priced_quote_times == {quote.contract_id: quote.as_of for quote in market.quotes}
    # A legacy session has a valued snapshot and no explicit watermark yet.
    repo._read.return_value = current.model_copy(update={'priced_quote_times': {}})
    gap = await observe(None)
    assert gap.market_evidence is None and gap.priced_quote_times == current.priced_quote_times
    repo._read.return_value = ProtectionDetails.model_validate_json(gap.model_dump_json())
    late_peak = await observe(book(now - timedelta(milliseconds=100), '8'))
    assert late_peak.last_evaluation.liquidation_value is None
    assert 'TRAIL_QUOTE_OUT_OF_ORDER' in late_peak.health_reasons
    assert late_peak.session.highwater_value == current.session.highwater_value
    assert late_peak.active_close_intent_id is None
    repo._read.return_value = late_peak
    resumed = await observe(book(now + timedelta(milliseconds=200), '4'))
    assert 'TRAIL_QUOTE_OUT_OF_ORDER' not in resumed.health_reasons
    assert resumed.last_evaluation.liquidation_value == resumed.session.highwater_value == '2.9'


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', [
    'STOP', 'TIME', 'USER', 'EXPIRED', 'STALE_BOOK', 'OLDER_BOOK', 'ON_PRICE', 'MAX_ATTEMPTS', 'ZERO_BID',
])
async def test_only_replaces_a_stale_working_close_after_its_terminal_receipt(working_exit, mode):
    now, details, market = working_exit
    prior = details.orders_evidence.groups[0]

    def with_group(**updates):
        observed = prior.model_copy(update={'order_group': prior.order_group.model_copy(update=updates)})
        return details.model_copy(update={'orders_evidence': details.orders_evidence.model_copy(update={'groups': [observed]})})

    details = details.model_copy(update={'close_reason': mode if mode in {'STOP', 'TIME', 'USER'} else 'TIME'})
    if mode == 'ON_PRICE':
        details = with_group(signed_limit='-0.9')
    if mode == 'MAX_ATTEMPTS':
        policy = details.spec.order_policy.model_copy(update={'max_attempts': 1})
        details = details.model_copy(update={'spec': details.spec.model_copy(update={'order_policy': policy})})
    if mode == 'STALE_BOOK':
        market = market.model_copy(update={'expires_at': utc_string(now)})
    if mode == 'OLDER_BOOK':
        details = details.model_copy(update={'priced_quote_times': {
            market.quotes[0].contract_id: utc_string(now + timedelta(milliseconds=1))}})

    orders = SimpleNamespace(cancel_group=AsyncMock(), submit_group=AsyncMock())
    repo = SimpleNamespace(get=AsyncMock(return_value=details), input_failure=AsyncMock())
    guardian = OptionGuardian(repo, orders=orders, instance_id='guardian')
    guardian.enforce_expiry_deadline = AsyncMock(side_effect=lambda details, **_: details)
    guardian.protection_quote = AsyncMock(return_value=market)
    guardian.require_exit_window = AsyncMock(side_effect=OptionDomainError('EXIT_SESSION_EXPIRED', 'Closed')
        if mode == 'EXPIRED' else None)
    guardian.replace_close = AsyncMock()
    if mode == 'ZERO_BID':
        book = market.model_dump(mode='json', exclude={'snapshot_hash'})
        sell_contract = next(leg.contract.contract_id for leg in details.spec.legs if leg.ratio > 0)
        sell_quote = next(quote for quote in book['quotes'] if quote['contract_id'] == sell_contract)
        sell_quote.update(bid='0', bid_size=0)
        guardian.protection_quote.return_value = OptionMarketEvidence(**book, snapshot_hash=digest(book))
        await guardian.advance(details, observe=False)
        orders.cancel_group.assert_not_awaited()
        orders.submit_group.assert_not_awaited()
        guardian.replace_close.assert_not_awaited()
        guardian.protection_quote.return_value = market

    await guardian.advance(details, observe=False)
    orders.submit_group.assert_not_awaited()
    guardian.replace_close.assert_not_awaited()
    if mode not in {'STOP', 'TIME', 'ZERO_BID'}:
        orders.cancel_group.assert_not_awaited()
        return

    orders.cancel_group.assert_awaited_once()
    group_id, cancellation = orders.cancel_group.await_args.args
    assert group_id == prior.order_group.order_group_id
    assert cancellation.expected_version == prior.resource_version
    repo.get.return_value = pending = with_group(status='CANCEL_PENDING')
    await guardian.advance(pending, observe=False)
    guardian.replace_close.assert_not_awaited()
    repo.get.return_value = canceled = with_group(status='CANCELED')
    await guardian.advance(canceled, observe=False)
    guardian.replace_close.assert_awaited_once_with(canceled)
