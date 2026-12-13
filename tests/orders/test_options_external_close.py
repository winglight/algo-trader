"""Use the observed IBKR callback shape and an isolated Orders ledger."""

import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.broker_journal import JournalPage
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_inbox import OptionEventInbox
from tests.orders.test_options_groups_mariadb import close, closing, database, inputs, lots, prepare, record
from tests.orders.test_options_inbox_mariadb import apply, correlation, execution, status


async def receive_external(inbox, target, command, index, *, delivery):
    fact = execution(target, command, index, broker_execution_id=f'synthetic.{index}.fill.01',
                     correlation=correlation(native=f'{100 + index}:{200 + index}', namespace='IBKR_PERM_ID'),
                     side='SELL' if command.order_group.legs[index].side == 'BUY' else 'BUY',
                     contracts=2, price='1.5', effective_at='2026-10-05T15:00:00Z')
    native = dict(permId=100 + index, acctNumber='fixture-native-account', clientId=0, orderId=0,
                  execId=fact['broker_execution_id'], orderRef='', modelCode='', pendingPriceRevision=False,
                  side='SLD' if fact['side'] == 'SELL' else 'BOT', shares='2.0', price='1.5', time=fact['effective_at'])
    receipt = await inbox.receive(target, source='IB_OPTION_CALLBACK', raw_payload=canonical_bytes(dict(
        kind='execDetails', request_id=-delivery-1, native_account_ref=native['acctNumber'], parent=None,
        execution=native, contract=dict(secType='OPT', conId=200 + index))))
    identity = receipt['receipt_id']
    await inbox.stage(target, identity, dict(kind='BATCH', facts=[fact]))
    result = await inbox.apply(target, identity)
    assert result['reason'] == 'BROKER_CORRELATION_PENDING'
    return identity, fact


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize('position_known', [False, True])
async def test_unattributed_external_fills_preserve_unknown_ownership_and_reservations(position_known):
    target = ExecutionTarget(account_id='external-close-fixture', broker='IBKR', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    async with database(target) as (orders, fills, sessions, target):
        spec, opening = inputs(target)
        await prepare(orders, sessions, spec, opening)
        inbox = OptionEventInbox(sessions)
        for index in range(2):
            await record(orders, fills, target, opening, index)
        await apply(inbox, target, status(target, opening, 'FILLED'))
        previous, permit = closing(opening, target)
        await close(orders, spec, previous, permit)
        native = correlation(target, previous, native='synthetic-cancelled', namespace='IBKR_PERM_ID')
        await apply(inbox, target, dict(kind='LINK', correlation=native, leg_id=None))
        await apply(inbox, target, dict(status(target, previous, 'CANCELED'), correlation=native))
        opening_lots = await lots(sessions, target)
        assert [lot['reserved_close_contracts'] for lot in opening_lots] == [2, 2]
        receipts = []
        for delivery in range(2):
            for index in range(2):
                identity, _ = await receive_external(inbox, target, opening, index, delivery=delivery)
                receipts.append(identity)
        observed_lots = [N(**lot) for lot in opening_lots]
        observation = N(execution_target=target, positions_complete=position_known, orders_complete=True,
                        unresolved_positions=[], open_order_refs=[], unowned_order_refs=[], positions=[],
                        lifecycle_events=[], as_of='2026-10-05T15:00:01Z', snapshot_id='snapshot')
        account = AsyncMock()
        account.snapshot.return_value = N(observation=observation, ownership=N(lots=observed_lots),
            unallocated_lifecycle=[], checkpoint='fixture-proof', require_fresh=lambda _now: None)
        page = JournalPage(context=target, after_sequence=0, head_sequence=0, next_sequence=0, has_more=False, events=[])
        broker = N(option_journal_events=AsyncMock(return_value=page))
        worker = OptionJournalCollector(sessions, broker, guard=None)
        worker.account = account
        await asyncio.gather(worker.catch_up(target), worker.catch_up(target))
        account.snapshot.assert_not_awaited()
        assert len(await inbox.pending(target)) == len(receipts)
        after = await lots(sessions, target)
        assert [lot['reserved_close_contracts'] for lot in after] == [2, 2]
        assert all(lot['signed_remaining_contracts'] != 0 for lot in after)
