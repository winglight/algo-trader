"""Atomic option group intake and exact owned quantities in real MariaDB.

The checked-in contract fixture is synthetic. Financial events use a declared
native source only to exercise persistence; no broker is called or certified.
"""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ClosePermit, ExecutionTarget, FeeRevision, Fill, OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim
from ati_shared_sdk.common.options.ownership import owned_lot_id
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.orders.options_fills import OptionFillRepository
from src.orders.options_groups import OptionOrderGroupRepository
from src.orders.options_leases import OptionWriterLeaseRepository
from src.orders.options_ownership import payload, rows
from src.orders.options_store import row
from src.orders.models import OrderRecord, OrderSource
from ati_shared_sdk.common.change_workers import notifying_sessions
from src.orders.options_group_service import OptionGroupService

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads((Path(__file__).parent / "fixtures/options-journal.json").read_text())
pytestmark = pytest.mark.integration


@asynccontextmanager
async def database(target_override=None, *, keep_account=False):
    url = os.getenv("ATI_OPTIONS_TEST_DB_URL")
    if not url:
        pytest.skip("Explicit isolated MariaDB test URL required")
    assert urlparse(url).path.lstrip("/").startswith("ati_options_test")
    engine = create_async_engine(DatabaseSettings(url))
    sessions = engine.session_factory()
    target = target_override or ExecutionTarget(account_id="test-" + str(uuid4()), broker="ALPACA", environment="PAPER", profile_id="fixture", expected_generation=1)
    sql = (ROOT / "data/algo_trader.sql").read_text()
    installed = False
    try:
        async with sessions() as session:
            for table in ("orders", "order_fills"):
                await session.execute(re.search(r"CREATE TABLE IF NOT EXISTS " + table + r" \([\s\S]*?\n\);", sql).group())
            await session.execute(re.search(r'CREATE TABLE IF NOT EXISTS order_delivery_close \([\s\S]*?\n\) ENGINE=[^;]+;',sql).group())
            for suffix in ("ORDERS_FILLS", "WRITER_LEASES", "ORDER_GROUPS", "ORDER_INBOX", "EXECUTION_ALIASES",
                           "ORDERS_CONSUMER", "OPTION_DISPATCH", "ACCOUNT", "EXPOSURE"):
                block = sql.split(f"-- ATI_OPTIONS_V9_{suffix}_BEGIN", 1)[1].split(f"-- ATI_OPTIONS_V9_{suffix}_END", 1)[0]
                block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
                for statement in block.split(";"):
                    if statement.strip(): await session.execute(statement)
        installed = True
        async with sessions() as session:
            scope = dict(key=account_key(target), broker=target.broker, environment=target.environment,
                         account=target.account_id, profile=target.profile_id, generation=target.expected_generation)
            await session.execute("""INSERT INTO account_exposure_budget (account_key,broker,environment,account_id)
                VALUES (:key,:broker,:environment,:account) ON DUPLICATE KEY UPDATE account_key=account_key""", scope)
            await session.execute("""INSERT INTO account_exposure_limits
                (account_key,max_open_risk_cash,bp_limit_cash,resource_version,updated_by,updated_at)
                VALUES (:key,100000000,100000000,1,'fixture',UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE account_key=account_key""", scope)
            await session.execute("""INSERT INTO option_account_cursor
                (account_key,broker,environment,account_id,profile_id,generation,account_sequence)
                VALUES (:key,:broker,:environment,:account,:profile,:generation,1)
                ON DUPLICATE KEY UPDATE account_key=account_key""", scope)
            await session.execute("""INSERT INTO option_account_snapshot
                (account_key,snapshot_id,account_sequence,request_hash,profile_id,generation,as_of,checkpoint,
                 equity_cash,cash_available,option_buying_power,payload,created_at)
                VALUES (:key,'fixture',1,:key,:profile,:generation,UTC_TIMESTAMP(6),:key,
                        100000000,100000000,100000000,:payload,UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE account_key=account_key""", {**scope, "payload": '{"complete":true}'})
        yield OptionOrderGroupRepository(sessions), OptionFillRepository(sessions), sessions, target
    finally:
        try:
            if installed:
                async with sessions() as session:
                    params = {"key": account_key(target)}
                    await session.execute('DELETE FROM order_delivery_close WHERE account_key=:key',params)
                    await session.execute("DELETE FROM option_order_replacement WHERE previous_group_id IN (SELECT group_id FROM option_order_group WHERE account_key=:key)", params)
                    for table in ("option_account_fee_review", "option_account_fee_receipt", "option_account_fee_cursor", "option_lifecycle_allocation", "option_external_close_execution", "option_allocation_reconciliation", "option_protection_recovery", "option_reprice_request", "option_close_reconciliation", "option_cancel_command", "option_terminal_reconciliation", "option_broker_feed_event", "option_broker_feed_cursor"):
                        await session.execute(f"DELETE FROM {table} WHERE account_key=:key", params)
                    await session.execute("DELETE FROM option_order_status_fact WHERE group_id IN (SELECT group_id FROM option_order_group WHERE account_key=:key)", params)
                    for table in ("option_execution_alias_source", "option_execution_alias", "option_broker_order_link", "option_order_effect_owner", "option_order_client_ref", "option_order_raw_inbox", "option_order_outbox"):
                        await session.execute(f"DELETE FROM {table} WHERE account_key=:key", params)
                    await session.execute("DELETE FROM option_close_allocation WHERE group_id IN (SELECT group_id FROM option_order_group WHERE account_key=:key)", params)
                    await session.execute("DELETE FROM option_owned_lot WHERE account_key=:key", params)
                    await session.execute("DELETE FROM option_order_leg WHERE group_id IN (SELECT group_id FROM option_order_group WHERE account_key=:key)", params)
                    await session.execute("DELETE FROM option_order_group WHERE account_key=:key", params)
                    for table in ("option_fill_outbox", "option_fee_component_source", "option_fee_revision", "option_execution_identity"):
                        await session.execute(f"DELETE FROM {table} WHERE account_key=:key", params)
                    await session.execute("DELETE FROM order_fills WHERE order_id IN (SELECT id FROM orders WHERE execution_target_id=:key)", params)
                    await session.execute("DELETE FROM orders WHERE execution_target_id=:key", params)
                    for table in ("option_emergency_event", "option_emergency_exit", "option_writer_command", "option_writer_outbox", "option_writer_lease", "option_order_account"):
                        if table == 'option_order_account' and keep_account:
                            continue
                        await session.execute(f"DELETE FROM {table} WHERE account_key=:key", params)
                    if not keep_account:
                        for table in ("option_account_lifecycle", "option_account_snapshot", "option_account_cursor",
                                      "account_exposure_limits", "account_exposure_budget"):
                            await session.execute(f"DELETE FROM {table} WHERE account_key=:key", params)
        finally:
            await engine.dispose()


def inputs(target, suffix="main"):
    spec = deepcopy(FIXTURE["spec"])
    spec["execution_target"] = target.model_dump(mode="json")
    spec["basket_id"] = target.account_id + suffix
    for binding in spec["bindings"]:
        binding.update(profile_id=target.profile_id, generation=target.expected_generation, broker=target.broker, environment=target.environment)
    spec = OptionExecutionSpec.model_validate(spec)
    command = deepcopy(FIXTURE["commands"][0])
    command["bindings"] = spec.model_dump(mode="json")["bindings"]
    command["order_group"].update(order_group_id=target.account_id + "-open-" + suffix,
        command_id="open-" + suffix, intent_id="intent-" + suffix, basket_id=spec.basket_id,
        round_id=target.account_id + "-round-" + suffix, protection_session_id=target.account_id + "-session-" + suffix,
        execution_target=target.model_dump(mode="json"), plan_hash=content_hash("OptionExecutionSpec", spec.model_dump(mode="json")), guardian_epoch=1)
    command["expires_at"] = utc_string(datetime.now(timezone.utc) + timedelta(minutes=2))
    return spec, rehash(command)


def rehash(value):
    value = deepcopy(value)
    value["payload_hash"] = content_hash("OptionOrderGroupCommand", value)
    return OptionOrderGroupCommand.model_validate(value)


def confirmed_open(command):
    value = command.model_dump(mode="json")
    value["order_group"]["reservation_id"] = None
    return rehash(value)


async def prepare(repo, sessions, spec, command, *, adapter_id="alpaca_paper", confirmed=False):
    await OptionWriterLeaseRepository(sessions).claim(command.order_group.protection_session_id,
        WriterLeaseClaim(context=spec.execution_target, guardian_instance_id="guardian", command_id="lease-" + command.order_group.command_id))
    return await repo.accept(command, spec, adapter_id=adapter_id, issuer="options", guardian_instance_id="guardian",
        confirmed_open=confirmed)


def execution(command, leg_index=0, *, fill_id=None, native=None, revision=1, quantity=2, bust=False):
    group = command.order_group
    leg = group.legs[leg_index]
    identity = fill_id or group.action.lower() + "-" + leg.leg_id
    return Fill(fill_id=identity, broker_execution_id=native or "fixture-" + identity, revision=revision,
        order_group_id=group.order_group_id, leg_id=leg.leg_id, contract_id=leg.contract_id, side=leg.side,
        contracts=quantity, price="1.123456789012", multiplier=100, effective_at="2026-10-05T14:00:00Z", source=group.execution_target.broker, is_bust=bust)


async def record(repo, fills, target, command, leg_index=0, **kwargs):
    details = await repo.details(target, command.order_group.order_group_id)
    leg_id = command.order_group.legs[leg_index].leg_id
    order_id = next(leg["order_id"] for leg in details["leg_progress"] if leg["leg_id"] == leg_id)
    return await fills.record_fill(target, order_id=order_id, fill=execution(command, leg_index, **kwargs), raw_ref="raw-fixture")


async def lots(sessions, target):
    async with sessions() as session:
        return await rows(session, "SELECT * FROM option_owned_lot WHERE account_key=:key ORDER BY leg_id,lot_id", {"key": account_key(target)})


def closing(opening, target, *, quantity=2, suffix="close", epoch=1, allocations=None):
    command = opening.model_dump(mode="json")
    command["order_group"].update(order_group_id=target.account_id + "-" + suffix, command_id=suffix, intent_id="intent-" + suffix,
        action="CLOSE", groups=quantity, reservation_id=None, close_permit_id="permit-" + suffix, signed_limit="-1.7", guardian_epoch=epoch)
    for leg in command["order_group"]["legs"]:
        leg["side"] = "SELL" if leg["side"] == "BUY" else "BUY"
        leg["position_intent"] = leg["side"] + "_TO_CLOSE"
    command["closing_lot_allocations"] = allocations or [{"lot_id": owned_lot_id(target, "open-" + leg["leg_id"]),
        "leg_id": leg["leg_id"], "contracts": quantity} for leg in command["order_group"]["legs"]]
    command = rehash(command)
    return command, permit(command)


def permit(command):
    group = command.order_group
    return ClosePermit(permit_id=group.close_permit_id, protection_session_id=group.protection_session_id,
        round_id=group.round_id, order_group_id=group.order_group_id, guardian_epoch=group.guardian_epoch,
        execution_target=group.execution_target, closing_lot_allocations=command.closing_lot_allocations,
        payload_hash=command.payload_hash, expires_at=utc_string(datetime.now(timezone.utc) + timedelta(seconds=9)))


async def close(repo, spec, command, evidence, owner="guardian"):
    return await repo.accept(command, spec, adapter_id="alpaca_paper", issuer="risk", guardian_instance_id=owner, close_permit=evidence)


@pytest.mark.asyncio
async def test_dispatch_routing_reads_committed_group_while_financial_writer_holds_account():
    from src.orders.options_store import lock_account

    async with database() as (repo, fills, sessions, target):
        spec, opening = inputs(target)
        await prepare(repo, sessions, spec, opening)
        for index in range(len(opening.order_group.legs)):
            await record(repo, fills, target, opening, index)
        command, proof = closing(opening, target)
        receipt = await close(repo, spec, command, proof)
        async with sessions() as session:
            await lock_account(session, target)
            assert await asyncio.wait_for(repo.accepted(command), timeout=1) == receipt
            state = await asyncio.wait_for(repo.dispatch_state(command), timeout=1)
            assert (state['status'], state['admission_phase'], state['writer_owner']) == ('PENDING', 'PENDING', 'guardian')
            with pytest.raises(OptionDomainError, match='DISPATCH_COMMAND_MISMATCH'):
                await repo.dispatch_state(command.model_copy(update={'payload_hash': '0' * 64}))


@pytest.mark.asyncio
async def test_research_snapshot_includes_original_group_clock_only_when_requested():
    from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
    from src.orders.options_ownership_evidence import OptionOwnershipRepository

    async with database() as (repo, _, sessions, target):
        spec, opening = inputs(target)
        await prepare(repo, sessions, spec, opening)
        group = opening.order_group
        query = ProtectionOrdersQuery(context=target, protection_session_id=group.protection_session_id,
            basket_id=group.basket_id, round_id=group.round_id, plan_hash=group.plan_hash)
        evidence = OptionOwnershipRepository(sessions)
        for requested in (False, True):
            result = await evidence.snapshot(target, observed_runner_head=0, protection_query=query,
                                             research=True, include_group_history=requested)
            assert [item.group_id for item in result.group_history] == ([group.order_group_id] if requested else [])


@pytest.mark.asyncio
async def test_research_snapshot_reads_only_the_requested_round_with_account_safety_intact():
    from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
    from src.orders.options_inbox import OptionEventInbox
    from src.orders.options_order_performance import enrich_option_orders
    from src.orders.options_ownership_evidence import OptionOwnershipRepository
    from src.orders.repository import OrderRepository
    from tests.orders.test_options_inbox_mariadb import staged, status

    async with database() as (repo, fills, sessions, target):
        spec, requested = inputs(target)
        other_spec, other = inputs(target, suffix='other')
        await prepare(repo, sessions, spec, requested)
        await prepare(repo, sessions, other_spec, other)
        for command in (requested, other):
            for leg in (0, 1):
                await record(repo, fills, target, command, leg_index=leg, fill_id=f'{command.order_group.intent_id}-{leg}')
        group = requested.order_group
        query = ProtectionOrdersQuery(context=target,protection_session_id=group.protection_session_id,
            basket_id=group.basket_id,round_id=group.round_id,plan_hash=group.plan_hash)
        async with sessions() as session:
            await session.execute('UPDATE option_order_group SET payload_hash=:different WHERE group_id=:other',
                dict(different='0'*64,other=other.order_group.order_group_id))
        repository = OptionOwnershipRepository(sessions)
        result = await repository.snapshot(target,observed_runner_head=0,protection_query=query,research=True)
        assert {fill.order_group_id for fill in result.fills} == {group.order_group_id}
        assert len(result.protection.ownership.lots) == 2
        assert result.protection.ownership.complete
        local = await repo.details(target,group.order_group_id)
        order_id = local['leg_progress'][0]['order_id']
        order = SimpleNamespace(id=order_id,asset_class='US_OPTION',sec_type='OPT',adapter_id='alpaca_paper',
                                account=target.account_id)
        payloads = [{}]
        await enrich_option_orders(OrderRepository(sessions),[order],payloads)
        assert payloads[0]['fill_price'] == 1.123456789012

        inbox = OptionEventInbox(sessions)
        unrelated = await staged(inbox,target,status(target,other,'ACKNOWLEDGED'))
        receipt = await staged(inbox,target,dict(kind='BATCH',facts=[status(target,requested,'ACKNOWLEDGED')]))
        pending = await repository.snapshot(target,observed_runner_head=0,protection_query=query,research=True)
        assert receipt in pending.protection.ownership.unresolved_order_refs
        assert unrelated not in pending.protection.ownership.unresolved_order_refs
        with pytest.raises(OptionDomainError,match='GROUP_AUTHORITY_CONFLICT'):
            await repository.snapshot(target,observed_runner_head=0)


@pytest.mark.asyncio
async def test_research_read_view_allows_writer_renewal_fills_and_close_dispatch(monkeypatch):
    from ati_shared_sdk.common.options.canonical import digest, utc_datetime
    from ati_shared_sdk.common.options.orders_control import WriterLeaseRenew
    from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
    from sqlalchemy.exc import DBAPIError
    from src.orders.options_dispatch import OptionGroupDispatchRepository
    from src.orders import options_ownership_evidence as evidence

    async with database() as (repo, fills, sessions, target):
        spec, opening = inputs(target)
        await prepare(repo, sessions, spec, opening)
        group = opening.order_group
        query = ProtectionOrdersQuery(context=target, protection_session_id=group.protection_session_id,
            basket_id=group.basket_id, round_id=group.round_id, plan_hash=group.plan_hash)
        # Exercise a pooled connection with a weaker deployment default and
        # ensure the reporting transaction doesn't change its next borrower.
        engine = create_async_engine(DatabaseSettings(os.environ["ATI_OPTIONS_TEST_DB_URL"], pool_size=1, max_overflow=0))
        readers = engine.session_factory()
        try:
            async with readers() as session:
                await session.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
            research = evidence.OptionOwnershipRepository(readers)
            view_open, resume = asyncio.Event(), asyncio.Event()
            read_view = evidence._research_read_view

            async def pause_after_read_view(session, target):
                observed = await read_view(session, target)
                with pytest.raises(DBAPIError) as read_only:
                    await session.execute("UPDATE option_order_account SET account_key=account_key WHERE 1=0")
                assert read_only.value.orig.args[0] == 1792  # ER_CANT_EXECUTE_IN_READ_ONLY_TRANSACTION
                view_open.set()
                await resume.wait()
                return observed

            monkeypatch.setattr(evidence, '_research_read_view', pause_after_read_view)
            history = asyncio.create_task(research.snapshot(target, observed_runner_head=0,
                protection_query=query, research=True, include_group_history=True))
            try:
                await asyncio.wait_for(view_open.wait(), 3)
                lease = await asyncio.wait_for(OptionWriterLeaseRepository(sessions).renew(group.protection_session_id,
                    WriterLeaseRenew(context=target, guardian_instance_id="guardian", command_id="renew-during-history",
                                     guardian_epoch=1)), 2)
                assert lease.resource_version == 2
                for leg in (0, 1):
                    await asyncio.wait_for(record(repo, fills, target, opening, leg_index=leg), 2)
                closing_group, proof = closing(opening, target)
                await asyncio.wait_for(close(repo, spec, closing_group, proof), 2)
                dispatch = OptionGroupDispatchRepository(sessions)
                assert await asyncio.wait_for(dispatch.begin(closing_group, "guardian"), 2)
            finally:
                resume.set()
                previous = await history
            current = await research.snapshot(target, observed_runner_head=0, protection_query=query, research=True)
            assert previous.protection.financial_sequence < current.protection.financial_sequence
            assert previous.fills == previous.protection.lots == previous.protection.ownership.lots == []
            assert len(current.fills) == len(current.protection.lots) == len(current.protection.ownership.lots) == 2
            assert len(previous.group_history) == 1
            assert [(entry.order_group.action, entry.order_group.status) for entry in previous.protection.groups] == [("OPEN", "PENDING")]
            sent = next(entry for entry in current.protection.groups if entry.order_group.action == "CLOSE")
            assert sent.order_group.status == "SENDING" and sent.dispatch_attempted
            for snapshot in (previous, current):
                proof = snapshot.protection
                ownership = proof.ownership.model_dump(mode="json", exclude={"checkpoint"})
                ownership["quality_reasons"] = proof.ownership.quality_reasons
                assert proof.ownership.checkpoint == digest(dict(evidence=ownership, financial_sequence=proof.financial_sequence,
                    raw_sequence=proof.raw_sequence, consumed_sequence=0, runner_head=0))
            async with readers() as session:
                db = await row(session, "SELECT @@SESSION.tx_isolation AS iso, updated_at FROM option_order_account WHERE account_key=:key",
                               {"key": account_key(target)})
                assert db["iso"] == "READ-COMMITTED"
                assert utc_datetime(previous.protection.ownership.as_of) < db["updated_at"].replace(tzinfo=timezone.utc)
                assert utc_datetime(current.protection.ownership.as_of) >= db["updated_at"].replace(tzinfo=timezone.utc)
                await session.execute("UPDATE option_order_account SET account_key=account_key WHERE account_key=:key",
                                      {"key": account_key(target)})
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_first_research_read_leaves_account_uninitialized_and_rejects_mismatched_identity():
    from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
    from src.orders.options_ownership_evidence import OptionOwnershipRepository
    from src.orders.options_store import lock_account

    async with database() as (_, _, sessions, target):
        _, opening = inputs(target)
        group = opening.order_group
        query = ProtectionOrdersQuery(context=target, protection_session_id=group.protection_session_id,
            basket_id=group.basket_id, round_id=group.round_id, plan_hash=group.plan_hash)
        repository = OptionOwnershipRepository(sessions)
        kwargs = dict(observed_runner_head=0, protection_query=query, research=True, include_group_history=True)
        first = await repository.snapshot(target, **kwargs)
        assert first.protection.financial_sequence == first.protection.raw_sequence == 0
        assert first.protection.ownership.complete and not first.protection.groups and not first.group_history
        params = {"key": account_key(target)}
        async with sessions() as session:
            assert await row(session, "SELECT * FROM option_order_account WHERE account_key=:key", params) is None
            await lock_account(session, target)
            await session.execute("UPDATE option_order_account SET account_id='other-account' WHERE account_key=:key", params)
        with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
            await repository.snapshot(target, **kwargs)
        async with sessions() as session:
            await session.execute("UPDATE option_order_account SET account_id=:id WHERE account_key=:key",
                                  dict(params, id=target.account_id))
        initialized = await repository.snapshot(target, **kwargs)
        assert initialized.protection.financial_sequence == initialized.protection.raw_sequence == 0
        assert initialized.protection.ownership.complete and not initialized.protection.groups


def test_eight_duplicate_commands_create_one_pending_group_exact_leg_orders_and_saga_event():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, command = inputs(target)
            first = await prepare(repo, sessions, spec, command)
            receipts = await asyncio.gather(*(repo.accept(command, spec, adapter_id="alpaca_paper", issuer="options", guardian_instance_id="guardian") for _ in range(8)))
            assert all(receipt == first for receipt in receipts)
            state = await OptionOrderGroupRepository(sessions).details(target, command.order_group.order_group_id)
            assert state["order_group"]["status"] == "PENDING" and state["admission_phase"] == "PENDING"
            assert len(state["leg_progress"]) == 2 and all(leg["filled_contracts"] == 0 for leg in state["leg_progress"])
            async with sessions() as session:
                events = await rows(session, "SELECT * FROM option_order_outbox WHERE account_key=:key", {"key": account_key(target)})
                records = await rows(session, "SELECT * FROM orders WHERE execution_target_id=:key", {"key": account_key(target)})
            assert [event["event_kind"] for event in events] == ["CLAIM_RESERVATION"]
            assert len(records) == 2 and all(record["quantity_decimal"] == 2 and record["quantity"] is None for record in records)
            assert all(OrderRecord.from_row(record).order_source is OrderSource.OPTIONS for record in records)
            assert all(record["price_decimal"] is None and record["adapter_order_id"] is None for record in records)
            assert await lots(sessions, target) == []
    asyncio.run(scenario())


def test_committed_intake_wakes_background_dispatch_once_without_timer_or_manual_sweep():
    async def scenario():
        async with database() as (_, _, sessions, target):
            spec, command = inputs(target)
            command = confirmed_open(command)
            class Signals:
                def __init__(self):
                    self.queue = asyncio.Queue()
                    self.waiting = asyncio.Event()
                def notify(self, topic, subject):
                    self.queue.put_nowait([(topic, subject)])
                async def open(self):
                    return self
                async def wait(self):
                    self.waiting.set()
                    return await self.queue.get()
            signals = Signals()
            repository = OptionOrderGroupRepository(notifying_sessions(sessions, signals))
            service = OptionGroupService(repository, guard=None, risk=None, signals=signals)
            observed, dispatched = asyncio.Event(), []
            async def dispatch(received):
                dispatched.append(received)
                observed.set()
            service.dispatch = dispatch
            worker = asyncio.create_task(service.run())
            try:
                await asyncio.wait_for(signals.waiting.wait(), 2)
                assert not dispatched
                await prepare(repository, sessions, spec, command, confirmed=True)
                await asyncio.wait_for(observed.wait(), 2)
                assert dispatched == [command]
                # Exact command replay has no new transaction effect or hint.
                await repository.accept(command, spec, adapter_id='alpaca_paper', issuer='options', guardian_instance_id='guardian',
                    confirmed_open=True)
                for _ in range(30):
                    await asyncio.sleep(0)
                assert dispatched == [command]
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
    asyncio.run(scenario())


def test_confirmed_open_admission_serializes_account_risk_and_rechecks_before_native_send():
    from src.orders.confirmed_option_exposure import bounded_risk
    from src.orders.options_dispatch import OptionGroupDispatchRepository

    async def scenario():
        async with database() as (repo, _, sessions, target):
            pairs = [(spec, confirmed_open(command)) for spec, command in
                     (inputs(target, suffix) for suffix in ('first', 'second'))]
            spec, command = pairs[0]
            maximum = bounded_risk(spec, command.order_group)
            assert maximum > 0
            key = account_key(target)
            async with sessions() as session:
                await session.execute("""UPDATE account_exposure_limits SET max_open_risk_cash=:risk
                    WHERE account_key=:key""", {'key': key, 'risk': maximum})

            outcomes = await asyncio.gather(*(prepare(repo, sessions, plan, opening, confirmed=True)
                for plan, opening in pairs), return_exceptions=True)
            refused = [item for item in outcomes if isinstance(item, OptionDomainError)]
            assert [item.code for item in refused] == ['ACCOUNT_RISK_EXCEEDED']
            accepted = next(opening for (_, opening), outcome in zip(pairs, outcomes)
                            if not isinstance(outcome, BaseException))
            dispatch = OptionGroupDispatchRepository(sessions)
            assert await dispatch.begin(accepted, None)
            async with sessions() as session:
                await session.execute("""UPDATE account_exposure_limits SET max_open_risk_cash=0
                    WHERE account_key=:key""", {'key': key})
            with pytest.raises(OptionDomainError, match='ACCOUNT_RISK_EXCEEDED'):
                await dispatch.authorize_confirmed_open(accepted)

    asyncio.run(scenario())


def test_confirmed_open_reserves_current_broker_cash_and_rechecks_before_sending():
    from src.orders.options_dispatch import OptionGroupDispatchRepository

    async def scenario():
        async with database() as (repo, _, sessions, target):
            now = datetime.now(timezone.utc)
            candidates = []
            for suffix in ('cash-first', 'cash-second'):
                plan, command = inputs(target, suffix)
                wire = plan.model_dump(mode='json')
                start = now - timedelta(minutes=1)
                wire['entry_policy'].update(valid_from=utc_string(start),
                    entry_deadline=utc_string(now + timedelta(minutes=5)),
                    trade_date=start.astimezone(ZoneInfo('America/New_York')).date().isoformat())
                wire['exit_policy']['due_at'] = utc_string(now + timedelta(minutes=10))
                wire['confirmation'].update(confirmed_at=utc_string(now - timedelta(seconds=1)),
                    quote_as_of=utc_string(now - timedelta(seconds=2)))
                plan = OptionExecutionSpec.model_validate(wire)
                command_wire = confirmed_open(command).model_dump(mode='json')
                command_wire['order_group']['plan_hash'] = content_hash('OptionExecutionSpec', wire)
                candidates.append((plan, rehash(command_wire)))
            first = candidates[0][1].order_group
            funding = Decimal(first.signed_limit) * first.groups * candidates[0][0].legs[0].contract.multiplier
            assert funding > 0

            async def funds(amount, buying_power=100000000):
                async with sessions() as session:
                    await session.execute("""UPDATE option_account_snapshot SET cash_available=:cash,
                        option_buying_power=:bp,as_of=UTC_TIMESTAMP(6) WHERE account_key=:key""",
                        {'key': account_key(target), 'cash': amount, 'bp': buying_power})

            await funds(funding)
            results = await asyncio.gather(*(prepare(repo, sessions, plan, command, confirmed=True)
                                             for plan, command in candidates), return_exceptions=True)
            refused = [item.code for item in results if isinstance(item, OptionDomainError)]
            assert refused == ['ACCOUNT_CASH_EXCEEDED']
            accepted = next(command for (_, command), result in zip(candidates, results)
                            if not isinstance(result, BaseException))
            dispatch = OptionGroupDispatchRepository(sessions)
            assert await dispatch.begin(accepted, None)
            await funds(funding - Decimal('0.01'))
            with pytest.raises(OptionDomainError, match='ACCOUNT_CASH_EXCEEDED'):
                await dispatch.authorize_confirmed_open(accepted)
            await funds(funding, buying_power=0)
            with pytest.raises(OptionDomainError, match='ACCOUNT_BP_EXCEEDED'):
                await dispatch.authorize_confirmed_open(accepted)
            await funds(funding)
            async with sessions() as session:
                await session.execute("""UPDATE option_account_snapshot SET as_of=UTC_TIMESTAMP(6)-INTERVAL 6 SECOND
                    WHERE account_key=:key""", {'key': account_key(target)})
            with pytest.raises(OptionDomainError, match='ACCOUNT_SNAPSHOT_STALE'):
                await dispatch.authorize_confirmed_open(accepted)
            await funds(funding)
            assert (await dispatch.authorize_confirmed_open(accepted)).command_hash == accepted.payload_hash

    asyncio.run(scenario())


def test_dispatch_recovery_pages_past_failed_queue_head_in_original_queue_order():
    async def scenario():
        async with database() as (repository, _, sessions, target):
            for index in range(101):
                async with sessions() as session:
                    await session.execute("""UPDATE option_account_snapshot SET as_of=UTC_TIMESTAMP(6)
                        WHERE account_key=:key""", {'key': account_key(target)})
                spec, command = inputs(target, suffix=f'{index:03}')
                await prepare(repository, sessions, spec, confirmed_open(command), confirmed=True)
            async with sessions() as session:
                expected = await rows(session, '''SELECT group_id FROM option_order_group
                    WHERE account_key=:key ORDER BY created_at,group_id''', {'key': account_key(target)})
            service = OptionGroupService(repository, guard=None, risk=None)
            attempted = []
            async def unavailable(command):
                attempted.append(command.order_group.order_group_id)
                raise ConnectionError('retain unresolved command')
            service.dispatch = unavailable
            await service.run_once(account_keys={account_key(target)}, drain=True)
            assert attempted == [record['group_id'] for record in expected]
            assert len(attempted) == len(set(attempted)) == 101
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["different-price", "same-group-new-command", "same-round-new-group", "binding", "owner", "issuer", "expired"])
def test_changed_command_or_wrong_authority_never_creates_another_open(case):
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(repo, sessions, spec, command)
            change = command.model_dump(mode="json")
            if case == "different-price": change["order_group"]["signed_limit"] = "1.2"
            if case == "same-group-new-command": change["order_group"]["command_id"] = "other"
            if case == "same-round-new-group": change["order_group"].update(command_id="other", order_group_id="other")
            if case == "binding": change["bindings"][0]["provider_contract_id"] = "different-contract"
            if case in ("owner", "expired"):
                change["order_group"].update(command_id="other", order_group_id="other")
            if case == "expired": change["expires_at"] = "2000-01-01T00:00:00Z"
            with pytest.raises(OptionDomainError):
                await repo.accept(rehash(change), spec, adapter_id="alpaca_paper", issuer="risk" if case == "issuer" else "options",
                    guardian_instance_id="other" if case == "owner" else "guardian")
            async with sessions() as session:
                assert (await row(session, "SELECT COUNT(*) AS n FROM option_order_group WHERE account_key=:key", {"key": account_key(target)}))["n"] == 1
    asyncio.run(scenario())


def test_partial_execution_and_fee_revisions_produce_only_actual_owned_lots():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(repo, sessions, spec, command)
            first = await record(repo, fills, target, command, quantity=1)
            await record(repo, fills, target, command, quantity=1)
            current = await lots(sessions, target)
            assert len(current) == 1 and current[0]["open_contracts"] == 1
            assert current[0]["order_fill_id"] == first["order_fill_id"]
            await fills.record_fee(target, fee=FeeRevision(fill_id=first["fill"]["fill_id"], revision=1, fee_cash="0.650000000001",
                currency="USD", status="FINAL", effective_at="2026-10-05T14:00:00Z"), raw_ref="fee-fixture")
            assert (await lots(sessions, target))[0]["row_version"] == current[0]["row_version"]
            detail = await repo.details(target, command.order_group.order_group_id)
            assert {leg["leg_id"]: (leg["target_contracts"], leg["filled_contracts"]) for leg in detail["leg_progress"]} == {"long600": (2, 1), "short605": (2, 0)}
            assert detail["ownership_sequence"] == 2
    asyncio.run(scenario())


def test_close_locks_exact_owned_quantities_and_second_group_cannot_take_over_slot_after_epoch_change():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index)
            command, evidence = closing(opening, target)
            await close(repo, spec, command, evidence)
            assert [lot["reserved_close_contracts"] for lot in await lots(sessions, target)] == [2, 2]
            async with sessions() as session:
                await session.execute("UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE session_id=:id", {"id": opening.order_group.protection_session_id})
            await OptionWriterLeaseRepository(sessions).claim(opening.order_group.protection_session_id,
                WriterLeaseClaim(context=target, guardian_instance_id="replacement", command_id="takeover", expected_epoch=1))
            other, proof = closing(opening, target, suffix="second-close", epoch=2)
            with pytest.raises(OptionDomainError, match="ORDER_RECONCILIATION_REQUIRED"):
                await close(repo, spec, other, proof, owner="replacement")
            assert (await repo.details(target, command.order_group.order_group_id))["active_close_key"] == opening.order_group.protection_session_id
    asyncio.run(scenario())


def test_opening_correction_bust_and_close_overfill_are_persisted_without_clipping_opposite_exposure():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index)
            command, evidence = closing(opening, target)
            await close(repo, spec, command, evidence)
            await record(repo, fills, target, command, 0, quantity=1)
            await record(repo, fills, target, opening, 0, revision=2, quantity=1)
            current = (await lots(sessions, target))[0]
            assert (current["open_contracts"], current["closed_contracts"], current["reserved_close_contracts"]) == (1, 1, 1)
            assert "CLOSE_RESERVATION_DEFICIT" in (await repo.details(target, command.order_group.order_group_id))["quality_reasons"]
            busted = await record(repo, fills, target, opening, 0, revision=3, quantity=1, bust=True)
            assert busted["quantity_decimal"] == "0"
            assert (await lots(sessions, target))[0]["signed_remaining_contracts"] == -1
            over = await record(repo, fills, target, command, 0, revision=2, quantity=3)
            assert over["quantity_decimal"] == "3"
            assert (await lots(sessions, target))[0]["signed_remaining_contracts"] == -3
            reasons = (await repo.details(target, opening.order_group.order_group_id))["quality_reasons"]
            assert "ORDER_OVERFILLED" in reasons and "OWNED_LOT_OVERCLOSED" in reasons
            # Replayed/late lower revisions cannot undo the correction.
            await record(repo, fills, target, opening, 0, quantity=2)
            assert (await lots(sessions, target))[0]["signed_remaining_contracts"] == -3
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["insufficient", "missing-permit", "wrong-permit", "expired-permit", "unowned-lot", "overlong-permit"])
def test_close_requires_exact_unreserved_ownership_and_current_risk_permit(case):
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index, quantity=1 if case == "insufficient" else 2)
            command, proof = closing(opening, target)
            if case == "missing-permit": proof = None
            if case == "wrong-permit": proof = ClosePermit.model_validate({**proof.model_dump(mode="json"), "payload_hash": "f" * 64})
            if case == "expired-permit": proof = ClosePermit.model_validate({**proof.model_dump(mode="json"), "expires_at": "2000-01-01T00:00:00Z"})
            if case == "overlong-permit": proof = ClosePermit.model_validate({**proof.model_dump(mode="json"), "expires_at": utc_string(datetime.now(timezone.utc) + timedelta(minutes=1))})
            if case == "unowned-lot":
                wire = command.model_dump(mode="json"); wire["closing_lot_allocations"][0]["lot_id"] = "unknown"
                command = rehash(wire); proof = permit(command)
            with pytest.raises(OptionDomainError): await close(repo, spec, command, proof)
            assert all(lot["reserved_close_contracts"] == 0 for lot in await lots(sessions, target))
    asyncio.run(scenario())


def test_atomic_intake_outbox_failure_leaves_no_group_no_leg_and_no_close_reservation():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index)
            command, proof = closing(opening, target)
            failing = OptionOrderGroupRepository(sessions)
            async def fail(*args): raise RuntimeError("fixture outbox failure")
            failing._event = fail
            with pytest.raises(RuntimeError): await close(failing, spec, command, proof)
            assert all(lot["reserved_close_contracts"] == 0 for lot in await lots(sessions, target))
            with pytest.raises(OptionDomainError, match="ORDER_GROUP_NOT_FOUND"):
                await repo.details(target, command.order_group.order_group_id)
            await close(repo, spec, command, proof)  # identical request can recover a rolled-back transaction
    asyncio.run(scenario())


def test_lot_projection_outbox_failure_rolls_back_the_same_financial_execution(monkeypatch):
    from src.orders import options_ownership
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(repo, sessions, spec, command)
            async def fail(*args): raise RuntimeError("fixture projection outbox failure")
            monkeypatch.setattr(options_ownership, "group_event", fail)
            with pytest.raises(RuntimeError): await record(repo, fills, target, command)
            assert await lots(sessions, target) == []
            assert await fills.get_fill(target, "open-long600") is None
            detail = await repo.details(target, command.order_group.order_group_id)
            assert detail["ownership_sequence"] == 0 and all(leg["filled_contracts"] == 0 for leg in detail["leg_progress"])
    asyncio.run(scenario())


def test_closing_bust_restores_reservation_and_restart_retains_exact_remaining_lots():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index)
            command, proof = closing(opening, target)
            await close(repo, spec, command, proof)
            for index in range(2): await record(repo, fills, target, command, index)
            assert all(lot["signed_remaining_contracts"] == 0 for lot in await lots(sessions, target))
            await record(repo, fills, target, command, 0, revision=2, quantity=2, bust=True)
            lot = (await lots(sessions, target))[0]
            assert (lot["signed_remaining_contracts"], lot["reserved_close_contracts"], lot["closed_contracts"]) == (2, 2, 0)
            restarted = OptionOrderGroupRepository(sessions)
            assert await restarted.details(target, command.order_group.order_group_id) == await repo.details(target, command.order_group.order_group_id)
            assert (await restarted.details(target, command.order_group.order_group_id))["active_close_key"] is not None
    asyncio.run(scenario())


def test_partial_positions_cannot_close_protective_long_before_short():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index)
            command, proof = closing(opening, target)
            wire = command.model_dump(mode="json")
            wire["order_group"]["action"] = "REDUCE_RESIDUAL"
            wire["order_group"]["legs"] = wire["order_group"]["legs"][:1]
            wire["bindings"] = wire["bindings"][:1]
            wire["closing_lot_allocations"] = wire["closing_lot_allocations"][:1]
            long_only = rehash(wire)
            with pytest.raises(OptionDomainError, match="RESIDUAL_CLOSE_WOULD_UNCOVER_SHORT"):
                await close(repo, spec, long_only, permit(long_only))
            wire = command.model_dump(mode="json")
            wire["order_group"]["action"] = "REDUCE_RESIDUAL"
            wire["order_group"]["legs"] = wire["order_group"]["legs"][1:]
            wire["bindings"] = wire["bindings"][1:]
            wire["closing_lot_allocations"] = wire["closing_lot_allocations"][1:]
            short_only = rehash(wire)
            await close(repo, spec, short_only, permit(short_only))
            assert [lot["reserved_close_contracts"] for lot in await lots(sessions, target)] == [0, 2]
    asyncio.run(scenario())


def test_concurrent_close_commands_have_one_slot_one_reservation_and_one_saga_event():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index)
            commands = [closing(opening, target, suffix="close-" + str(index)) for index in range(6)]
            results = await asyncio.gather(*(close(repo, spec, command, proof) for command, proof in commands), return_exceptions=True)
            assert sum(not isinstance(value, Exception) for value in results) == 1
            assert all(value.code == "ORDER_RECONCILIATION_REQUIRED" for value in results if isinstance(value, Exception))
            assert [lot["reserved_close_contracts"] for lot in await lots(sessions, target)] == [2, 2]
            async with sessions() as session:
                assert (await row(session, "SELECT COUNT(*) AS n FROM option_order_outbox WHERE account_key=:key AND event_kind='VERIFY_CLOSE_PERMIT'", {"key": account_key(target)}))["n"] == 1
    asyncio.run(scenario())


def test_session_cannot_be_reused_for_a_second_round_and_old_receipt_does_not_extend_authority():
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, command = inputs(target)
            first = await prepare(repo, sessions, spec, command)
            wire = command.model_dump(mode="json")
            wire["order_group"].update(order_group_id="different-group", command_id="different-command", round_id="different-round")
            with pytest.raises(OptionDomainError, match="PROTECTION_SESSION_CONFLICT"):
                await repo.accept(rehash(wire), spec, adapter_id="alpaca_paper", issuer="options", guardian_instance_id="guardian")
            async with sessions() as session:
                await session.execute("UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE session_id=:id", {"id": command.order_group.protection_session_id})
            assert await repo.accept(command, spec, adapter_id="alpaca_paper", issuer="options", guardian_instance_id="guardian") == first
            assert (await repo.details(target, command.order_group.order_group_id))["admission_phase"] == "PENDING"
    asyncio.run(scenario())


def test_corrupted_lot_projection_cannot_authorize_more_close_than_financial_facts():
    from src.orders.options_inbox import OptionEventInbox
    from tests.orders.test_options_inbox_mariadb import apply, status

    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index, quantity=1)
            fact = await apply(OptionEventInbox(sessions), target, status(target, opening, "CANCELED"))
            assert fact["processing_state"] == "APPLIED"
            details = await repo.details(target, opening.order_group.order_group_id)
            assert details["order_group"]["status"] == "CANCELED"
            async with sessions() as session:
                await session.execute("UPDATE option_owned_lot SET open_contracts=200 WHERE account_key=:key", {"key": account_key(target)})
            command, proof = closing(opening, target)
            with pytest.raises(OptionDomainError, match="CLOSE_QUANTITY_EXCEEDED"):
                await close(repo, spec, command, proof)
            with pytest.raises(OptionDomainError, match="ORDER_GROUP_NOT_FOUND"):
                await repo.details(target, command.order_group.order_group_id)
    asyncio.run(scenario())


def test_order_details_read_committed_state_during_an_account_write():
    async def scenario():
        async with database() as (repo, _, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            identity = opening.order_group.order_group_id
            previous = await repo.details(target, identity)
            async with sessions() as writer:
                await row(writer, "SELECT account_key FROM option_order_account WHERE account_key=:key FOR UPDATE",
                          {"key": account_key(target)})
                await writer.execute("UPDATE option_order_group SET status='CANCELED' WHERE group_id=:id", {"id": identity})
                observed = await asyncio.wait_for(repo.details(target, identity), .5)
                assert observed == previous
            assert (await repo.details(target, identity))["order_group"]["status"] == "CANCELED"
    asyncio.run(scenario())


@pytest.mark.parametrize("authority", ["allocation", "leg", "lot-owner"])
def test_corrupt_immutable_attribution_is_detected_before_publishing_new_ownership(authority):
    async def scenario():
        async with database() as (repo, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(repo, sessions, spec, opening)
            for index in range(2): await record(repo, fills, target, opening, index)
            command, proof = closing(opening, target)
            await close(repo, spec, command, proof)
            async with sessions() as session:
                if authority == "allocation":
                    await session.execute("UPDATE option_close_allocation SET contracts=2.5 WHERE group_id=:id", {"id": command.order_group.order_group_id})
                elif authority == "leg":
                    await session.execute("UPDATE option_order_leg SET target_contracts=3 WHERE group_id=:id", {"id": opening.order_group.order_group_id})
                else:
                    await session.execute("UPDATE option_owned_lot SET basket_id='changed' WHERE account_key=:key", {"key": account_key(target)})
            with pytest.raises(OptionDomainError, match="AUTHORITY_CONFLICT"):
                await record(repo, fills, target, opening, revision=2, quantity=1)
            assert (await fills.get_fill(target, "open-long600"))["quantity_decimal"] == "2"
    asyncio.run(scenario())


def test_public_installer_has_identical_group_and_lot_schema():
    def block(path): return path.read_text().split("-- ATI_OPTIONS_V9_ORDER_GROUPS_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_ORDER_GROUPS_END", 1)[0]
    assert block(ROOT / "data/algo_trader.sql") == block(ROOT.parent / "algo-trader-ib/algo_trader.sql")
