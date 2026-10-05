"""One native frame is one atomic ownership update, including all legs."""

import asyncio

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from src.orders.options_inbox import OptionEventInbox
from src.orders.options_store import row
from tests.orders.test_options_groups_mariadb import close, closing, database, inputs, lots, prepare, record
from tests.orders.test_options_inbox_mariadb import apply, correlation, execution, staged, status

pytestmark = pytest.mark.integration


def batch(target, command, **overrides):
    facts = [dict(kind="LINK", correlation=correlation(target, command, native="parent", namespace="ALPACA_ORDER_UUID"), leg_id=None)]
    for index, leg in enumerate(command.order_group.legs):
        native = correlation(target, command, native="child-" + str(index), namespace="ALPACA_ORDER_UUID")
        facts.append(dict(kind="LEG_LINK", correlation=native, contract_id=leg.contract_id))
        facts.append(execution(target, command, index, correlation=native, contracts=2))
    facts.append(status(target, command, "FILLED"))
    return {**dict(kind="BATCH", facts=facts), **overrides}


def test_duplicate_combination_frames_commit_two_real_legs_and_links_once():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            receipts = [await staged(inbox, target, batch(target, command)) for _ in range(6)]
            results = await asyncio.gather(*(inbox.apply(target, identity) for identity in receipts))
            assert all(result["processing_state"] == "APPLIED" for result in results)
            assert len(await lots(sessions, target)) == 2
            state = await groups.details(target, command.order_group.order_group_id)
            assert state["order_group"]["status"] == "FILLED"
            async with sessions() as session:
                count = await row(session, "SELECT COUNT(*) AS n FROM option_fill_outbox WHERE account_key=:key", {"key": account_key(target)})
                assert count["n"] == 2
                count = await row(session, "SELECT COUNT(*) AS n FROM option_broker_order_link WHERE account_key=:key", {"key": account_key(target)})
                assert count["n"] == 3
    asyncio.run(scenario())


def test_child_terminal_status_is_retained_without_terminating_parent_or_creating_fill():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            native = correlation(target, command, native="child", namespace="ALPACA_ORDER_UUID")
            fact = dict(kind="BATCH", facts=[
                dict(kind="LEG_LINK", correlation=native, contract_id=command.order_group.legs[0].contract_id),
                dict(kind="LEG_STATUS", correlation=native, contract_id=command.order_group.legs[0].contract_id,
                     status="FILLED", effective_at="2026-10-05T14:00:00Z")])
            result = await apply(inbox, target, fact)
            assert result["processing_state"] == "APPLIED"
            assert result["result_ref"]["components"][-1]["native_status"] == "FILLED"
            assert (await groups.details(target, command.order_group.order_group_id))["order_group"]["status"] == "PENDING"
            assert await lots(sessions, target) == []
    asyncio.run(scenario())


def test_atomic_close_consumes_only_reserved_owned_lots_without_releasing_reconciliation_gate():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(groups, sessions, spec, opening)
            for index in range(2): await record(groups, fills, target, opening, index)
            command, permit = closing(opening, target)
            await close(groups, spec, command, permit)
            result = await apply(OptionEventInbox(sessions), target, batch(target, command))
            assert result["processing_state"] == "APPLIED"
            owned = await lots(sessions, target)
            assert len(owned) == 2 and all(lot["signed_remaining_contracts"] == lot["reserved_close_contracts"] == 0 for lot in owned)
            state = await groups.details(target, command.order_group.order_group_id)
            assert state["order_group"]["status"] == "FILLED" and state["active_close_key"] is not None
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["pending", "conflict", "database"])
def test_later_component_failure_rolls_back_earlier_fill_and_link(failure, monkeypatch):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            fact = batch(target, command)
            if failure == "pending":
                fact["facts"][4]["correlation"] = correlation(native="missing", namespace="native")
            if failure == "conflict": fact["facts"][4]["side"] = "BUY"
            original = inbox.fills.record_fill_in_transaction
            if failure == "database":
                async def fail(session, *args, **kwargs):
                    if kwargs["fill"].leg_id == command.order_group.legs[1].leg_id: raise RuntimeError("fixture second leg storage failure")
                    return await original(session, *args, **kwargs)
                monkeypatch.setattr(inbox.fills, "record_fill_in_transaction", fail)
            identity = await staged(inbox, target, fact)
            if failure == "database":
                with pytest.raises(RuntimeError): await inbox.apply(target, identity)
                monkeypatch.setattr(inbox.fills, "record_fill_in_transaction", original)
            else:
                result = await inbox.apply(target, identity)
                assert result["processing_state"] == ("PENDING" if failure == "pending" else "QUARANTINED")
            assert await lots(sessions, target) == []
            async with sessions() as session:
                for table in ("option_fill_outbox", "option_broker_order_link", "option_order_effect_owner"):
                    assert (await row(session, f"SELECT COUNT(*) AS n FROM {table} WHERE account_key=:key", {"key": account_key(target)}))["n"] == 0
            if failure == "database": assert (await inbox.apply(target, identity))["processing_state"] == "APPLIED"
    asyncio.run(scenario())
