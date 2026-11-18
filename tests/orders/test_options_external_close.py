"""Use the observed IBKR callback shape and an isolated Orders ledger."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from ati_shared_sdk.common.options.round_cashflows import project_round_cashflows
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_inbox import OptionEventInbox
from src.orders.options_ownership_evidence import OptionOwnershipRepository
from src.orders.options_terminal import OptionTerminalService
from tests.orders.test_options_groups_mariadb import close, closing, database, inputs, lots, prepare, record
from tests.orders.test_options_inbox_mariadb import apply, correlation, execution, status


async def receive_external(inbox, target, command, index, *, download, booked=False):
    fact = execution(target, command, index, broker_execution_id=f'synthetic.{index}.fill.01',
                     correlation=correlation(native=f'{100 + index}:{200 + index}', namespace='IBKR_PERM_ID'),
                     side='SELL' if command.order_group.legs[index].side == 'BUY' else 'BUY',
                     contracts=2, price='1.5', effective_at='2026-10-05T15:00:00Z')
    native = dict(permId=100 + index, acctNumber='fixture-native-account', clientId=0, orderId=0,
                  execId=fact['broker_execution_id'], orderRef='', modelCode='', pendingPriceRevision=False,
                  side='SLD' if fact['side'] == 'SELL' else 'BOT', shares='2.0', price='1.5', time=fact['effective_at'])
    receipt = await inbox.receive(target, source='IB_OPTION_CALLBACK', raw_payload=canonical_bytes(dict(
        kind='execDetails', request_id=download, native_account_ref=native['acctNumber'], parent=None,
        execution=native, contract=dict(secType='OPT', conId=200 + index))))
    identity = receipt['receipt_id']
    await inbox.stage(target, identity, dict(kind='BATCH', facts=[fact]))
    result = await inbox.apply(target, identity)
    if booked:
        assert result['processing_state'] == 'APPLIED'
        assert result['result_ref']['components'][0]['external_close_receipt_id'] != identity
    else:
        assert result['reason'] == 'BROKER_CORRELATION_PENDING'
    return identity, fact


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize('position_known, via_terminal', [(False, False), (True, False), (True, True)])
async def test_external_pair_replays_four_downloads_as_two_financial_exits_and_releases_terminal_reservations(position_known, via_terminal):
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
        for download in range(2):
            for index in range(2):
                identity, _ = await receive_external(inbox, target, opening, index, download=download)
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
        group = opening.order_group
        query = ProtectionOrdersQuery(context=target, protection_session_id=group.protection_session_id,
                                      basket_id=group.basket_id, round_id=group.round_id, plan_hash=group.plan_hash)
        repository = OptionOwnershipRepository(sessions)
        if via_terminal:
            await worker.collect(target, project=False)
            async def protection_snapshot(query):
                return await repository.snapshot(query.context, observed_runner_head=0, protection_query=query)
            ownership = N(repository=repository, protection_snapshot=protection_snapshot, _observed_head=AsyncMock(return_value=0))
            terminal = OptionTerminalService(ownership, account=account)
            current, _ = await terminal._capture(query)
            assert current.ownership.complete
            assert account.snapshot.await_count == 2
            assert all(call.kwargs == {'refresh': True} for call in account.snapshot.await_args_list)
        else:
            await worker.catch_up(target)
            account.snapshot.assert_awaited_once_with(target, refresh=False)
        if not position_known:
            assert len(await inbox.pending(target)) == 4
            assert [lot['reserved_close_contracts'] for lot in await lots(sessions, target)] == [2, 2]
            return
        assert not await inbox.pending(target)
        after = await lots(sessions, target)
        assert [(lot['signed_remaining_contracts'], lot['reserved_close_contracts']) for lot in after] == [(0, 0), (0, 0)]
        research = await repository.snapshot(target, observed_runner_head=0, protection_query=query, research=True)
        assert research.protection.ownership.complete
        assert len(research.external_closes) == 2
        assert project_round_cashflows(research).quantities_agree
        assert project_round_cashflows(research).fill_count == 4
        assert project_round_cashflows(research).fees_cash is None
        await receive_external(inbox, target, opening, 1, download=3, booked=True)
        with pytest.raises(OptionDomainError, match='FILL_IDENTITY_CONFLICT'):
            await record(orders, fills, target, previous, 1, native='synthetic.1.fill.01')
        await asyncio.gather(worker.catch_up(target), worker.catch_up(target))
        for identity in receipts:
            assert (await inbox.get(target, identity))['processing_state'] == 'APPLIED'
        assert [lot['closed_contracts'] for lot in await lots(sessions, target)] == [2, 2]
