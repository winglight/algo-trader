"""Durable raw recovery with a real isolated DB and explicitly synthetic broker facts."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import client_order_reference
from src.orders.options_inbox import OptionEventInbox
from src.orders.options_store import row
from tests.orders.test_options_groups_mariadb import ROOT, close, closing, database, inputs, lots, prepare, record


pytestmark = pytest.mark.integration
TIME = "2026-10-05T14:00:00Z"


def correlation(target=None, command=None, *, native=None, namespace=None):
    return dict(client_order_ref=client_order_reference(target, command.order_group.order_group_id) if command else None,
        broker_order_id=native, broker_order_session_key=namespace)


def execution(target, command, index=0, **overrides):
    leg = command.order_group.legs[index]
    return {**dict(kind="EXECUTION", correlation=correlation(target, command), broker_execution_id="native-full.001." + leg.leg_id,
        contract_id=leg.contract_id, leg_id=None, revision=1, side=leg.side, contracts=1, price="1.123456789012",
        multiplier=100, effective_at=TIME, is_bust=False), **overrides}


def fee(target, command, **overrides):
    fact = execution(target, command)
    return {**{key: fact[key] for key in ("correlation", "broker_execution_id", "contract_id", "leg_id", "revision", "effective_at")},
        "kind": "FEE", "fee_cash": "-0.123456789012", "currency": "USD", "status": "FINAL", **overrides}


def status(target, command, state):
    return dict(kind="STATUS", correlation=correlation(target, command), status=state, effective_at=TIME)


async def staged(inbox, target, fact):
    receipt = await inbox.receive(target, source="fixture-native-stream", raw_payload=b'{"fixture":true}', native_event_id="repeated-id")
    await inbox.stage(target, receipt["receipt_id"], fact)
    return receipt["receipt_id"]


async def apply(inbox, target, fact):
    identity = await staged(inbox, target, fact)
    return await inbox.apply(target, identity)


def test_malformed_unrecognized_raw_bytes_survive_restart_without_numeric_parsing_or_raw_deduplication():
    async def scenario():
        async with database() as (_, _, sessions, target):
            inbox = OptionEventInbox(sessions)
            raw = b'{"cost":123.000000000001,"bad":\xff'
            receipts = await asyncio.gather(*(inbox.receive(target, source="fixture-native", raw_payload=raw) for _ in range(6)))
            assert sorted(value["receive_sequence"] for value in receipts) == list(range(1, 7))
            restored = OptionEventInbox(sessions)
            for receipt in receipts:
                value = await restored.get(target, receipt["receipt_id"], include_raw=True)
                assert value["raw_payload"] == raw and value["raw_hash"] == sha256(raw).hexdigest()
                assert value["processing_state"] == "RECEIVED" and value["normalized"] is None
            assert len(await restored.pending(target, limit=2)) == 2
            assert len(await restored.pending(target, after_sequence=2)) == 4
            async with sessions() as session:
                account = await row(session, "SELECT * FROM option_order_account WHERE account_key=:key", {"key": account_key(target)})
                assert account["account_sequence"] == account["ownership_sequence"] == 0
    asyncio.run(scenario())


def test_execution_before_ack_stays_durable_then_native_link_replay_creates_one_exact_fill():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            native = correlation(native="17", namespace="fixture-ib-client7-sessionA")
            receipt = await staged(inbox, target, execution(target, command, correlation=native))
            waiting = await inbox.apply(target, receipt)
            assert waiting["processing_state"] == "PENDING" and waiting["reason"] == "BROKER_CORRELATION_PENDING"
            assert await lots(sessions, target) == []
            assert (await apply(inbox, target, dict(kind="LINK", correlation=correlation(target, command, native="17", namespace=native["broker_order_session_key"]), leg_id=None)))["processing_state"] == "APPLIED"
            restarted = OptionEventInbox(sessions)
            results = await asyncio.gather(*(restarted.apply(target, receipt) for _ in range(8)))
            assert all(value["processing_state"] == "APPLIED" for value in results)
            value = await fills.get_fill(target, results[0]["result_ref"]["fill_id"])
            assert value["quantity_decimal"] == "1" and value["price_decimal"] == "1.123456789012"
            assert len(await lots(sessions, target)) == 1 and await restarted.pending(target) == []
            assert (await groups.details(target, command.order_group.order_group_id))["order_group"]["status"] == "PARTIALLY_FILLED"
    asyncio.run(scenario())


def test_verified_client_reference_correlates_before_ack_and_backfill_duplicates_have_one_financial_effect():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            ids = [await staged(inbox, target, execution(target, command)) for _ in range(8)]
            results = await asyncio.gather(*(inbox.apply(target, identity) for identity in ids))
            assert all(value["processing_state"] == "APPLIED" for value in results)
            assert len({value["result_ref"]["fill_id"] for value in results}) == 1
            async with sessions() as session:
                account = await row(session, "SELECT * FROM option_order_account WHERE account_key=:key", {"key": account_key(target)})
                count = await row(session, "SELECT COUNT(*) AS n FROM option_execution_identity WHERE account_key=:key", {"key": account_key(target)})
                assert account["raw_sequence"] == 8 and count["n"] == 1
                assert account["ownership_sequence"] == account["account_sequence"]
            assert [lot["open_contracts"] for lot in await lots(sessions, target)] == [1]
    asyncio.run(scenario())


def test_fees_before_execution_keep_exact_rebate_and_same_financial_owner():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            first = await apply(inbox, target, fee(target, command))
            assert first["processing_state"] == "APPLIED"
            assert await fills.get_fill(target, first["result_ref"]["fill_id"]) is None
            assert await lots(sessions, target) == []
            final = await apply(inbox, target, execution(target, command))
            assert final["result_ref"] == first["result_ref"]
            assert (await fills.get_fill(target, final["result_ref"]["fill_id"]))["commission_decimal"] == "-0.123456789012"
    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["EXECUTION", "FEE"])
def test_pending_fee_native_identity_cannot_move_to_another_group(kind):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, first = inputs(target, "one")
            await prepare(groups, sessions, spec, first)
            spec, second = inputs(target, "two")
            await prepare(groups, sessions, spec, second)
            inbox = OptionEventInbox(sessions)
            await apply(inbox, target, fee(target, first))
            fact = execution(target, second) if kind == "EXECUTION" else fee(target, second)
            value = await apply(inbox, target, fact)
            assert value["processing_state"] == "QUARANTINED" and value["reason"] == "FEE_IDENTITY_CONFLICT"
            assert await lots(sessions, target) == []
    asyncio.run(scenario())


def test_sparse_bust_waits_for_original_and_repeated_or_older_bust_replay_does_not_override_newer_revision():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            bust = execution(target, command, contracts=None, price=None, is_bust=True, revision=2)
            identity = await staged(inbox, target, bust)
            assert (await inbox.apply(target, identity))["reason"] == "BUST_EXECUTION_UNRESOLVED"
            initial = await apply(inbox, target, execution(target, command))
            assert (await inbox.apply(target, identity))["processing_state"] == "APPLIED"
            fill_id = initial["result_ref"]["fill_id"]
            assert (await fills.get_fill(target, fill_id))["quantity_decimal"] == "0"
            assert (await apply(inbox, target, bust))["processing_state"] == "APPLIED"
            await apply(inbox, target, execution(target, command, revision=3, contracts=2))
            assert (await apply(inbox, target, bust))["processing_state"] == "APPLIED"
            assert (await fills.get_fill(target, fill_id))["quantity_decimal"] == "2"
            assert len(await lots(sessions, target)) == 1
    asyncio.run(scenario())


def test_native_order_id_reuse_is_isolated_by_broker_session_and_financial_identity_survives_profile_change():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, first = inputs(target, "one")
            await prepare(groups, sessions, spec, first)
            spec, second = inputs(target, "two")
            await prepare(groups, sessions, spec, second)
            inbox = OptionEventInbox(sessions)
            for command, namespace in ((first, "native-session-one"), (second, "native-session-two")):
                value = await apply(inbox, target, dict(kind="LINK", correlation=correlation(target, command, native="17", namespace=namespace), leg_id=None))
                assert value["processing_state"] == "APPLIED"
                value = await apply(inbox, target, execution(target, command, broker_execution_id=namespace + ".full.01",
                    correlation=correlation(native="17", namespace=namespace)))
                assert value["result_ref"]["order_group_id"] == command.order_group.order_group_id
            changed = ExecutionTarget(**{**target.model_dump(), "profile_id": "new", "expected_generation": 7})
            assert await inbox.client_reference(changed, first.order_group.order_group_id) == client_order_reference(target, first.order_group.order_group_id)
            again = await apply(inbox, changed, execution(target, first, broker_execution_id="native-session-one.full.01",
                correlation=correlation(native="17", namespace="native-session-one")))
            assert again["processing_state"] == "APPLIED" and len(await lots(sessions, target)) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("mismatch", ["side", "contract", "leg", "multiplier", "native-leg", "client", "parent-remap"])
def test_wrong_exact_correlation_is_quarantined_without_financial_effect(mismatch):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            ref = correlation(target, command, native="17", namespace="native-session")
            await apply(inbox, target, dict(kind="LINK", correlation=ref, leg_id=command.order_group.legs[0].leg_id))
            fact = execution(target, command, correlation=ref)
            if mismatch == "side": fact["side"] = "SELL"
            if mismatch == "contract": fact["contract_id"] = "opt_" + "a" * 64
            if mismatch == "leg": fact["leg_id"] = "other"
            if mismatch == "multiplier": fact["multiplier"] = 10
            if mismatch == "native-leg": fact = execution(target, command, 1, correlation=ref)
            if mismatch == "client": fact["correlation"] = {**ref, "client_order_ref": "unknown-client"}
            if mismatch == "parent-remap": fact = dict(kind="LINK", correlation=ref, leg_id=None)
            value = await apply(inbox, target, fact)
            assert value["processing_state"] == "QUARANTINED" and value["reason"] == "BROKER_CORRELATION_CONFLICT"
            assert await lots(sessions, target) == []
            assert len(await inbox.pending(target)) == 1
    asyncio.run(scenario())


def test_parent_filled_is_nonfinancial_and_bust_restores_allocation_pending():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            await apply(inbox, target, status(target, command, "FILLED"))
            initial = await groups.details(target, command.order_group.order_group_id)
            assert initial["progress_reasons"] == ["ALLOCATION_PENDING"] and await lots(sessions, target) == []
            for i in range(2): await apply(inbox, target, execution(target, command, i, contracts=2))
            state = await groups.details(target, command.order_group.order_group_id)
            assert state["order_group"]["status"] == "FILLED" and state["progress_reasons"] == []
            await apply(inbox, target, execution(target, command, contracts=None, price=None, revision=2, is_bust=True))
            state = await groups.details(target, command.order_group.order_group_id)
            assert state["order_group"]["status"] == "PARTIALLY_FILLED" and state["progress_reasons"] == ["ALLOCATION_PENDING"]
    asyncio.run(scenario())


def test_cancel_pending_and_terminal_status_do_not_release_owned_close_slot_and_late_fill_still_applies():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, opening = inputs(target)
            await prepare(groups, sessions, spec, opening)
            for index in range(2): await record(groups, fills, target, opening, index)
            command, permit = closing(opening, target)
            await close(groups, spec, command, permit)
            inbox = OptionEventInbox(sessions)
            for state in ("CANCEL_PENDING", "CANCELED", "ACKNOWLEDGED"):
                assert (await apply(inbox, target, status(target, command, state)))["processing_state"] == "APPLIED"
            result = await apply(inbox, target, execution(target, command, broker_execution_id="late-close.01"))
            assert result["processing_state"] == "APPLIED"
            state = await groups.details(target, command.order_group.order_group_id)
            assert state["order_group"]["status"] == "CANCELED" and state["active_close_key"] is not None
            assert [lot["signed_remaining_contracts"] for lot in await lots(sessions, target)] == [1, -2]
            assert [lot["reserved_close_contracts"] for lot in await lots(sessions, target)] == [1, 2]
    asyncio.run(scenario())


def test_one_native_leg_status_cannot_terminate_a_combo():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            ref = correlation(target, command, native="17", namespace="native-session")
            await apply(inbox, target, dict(kind="LINK", correlation=ref, leg_id=command.order_group.legs[0].leg_id))
            value = await apply(inbox, target, {**status(target, command, "CANCELED"), "correlation": ref})
            assert value["processing_state"] == "QUARANTINED" and value["reason"] == "BROKER_PARENT_REQUIRED"
            assert (await groups.details(target, command.order_group.order_group_id))["order_group"]["status"] == "PENDING"
    asyncio.run(scenario())


def test_marker_failure_rolls_back_financial_lots_ownership_and_outbox_but_retains_raw_for_restart():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            identity = await staged(inbox, target, execution(target, command))
            class FailMarker:
                def __init__(self, session): self.session = session
                def after_commit(self, callback): self.session.after_commit(callback)
                async def execute(self, sql, params=None):
                    if "SET processing_state='APPLIED'" in sql:
                        raise RuntimeError("fixture marker commit failure")
                    return await self.session.execute(sql, params)
            @asynccontextmanager
            async def faulty_sessions():
                async with sessions() as session:
                    yield FailMarker(session)
            with pytest.raises(RuntimeError, match="fixture marker"):
                await OptionEventInbox(faulty_sessions).apply(target, identity)
            assert await lots(sessions, target) == []
            assert (await inbox.get(target, identity))["processing_state"] == "PENDING"
            async with sessions() as session:
                for table in ("option_fill_outbox", "option_execution_identity", "option_order_effect_owner"):
                    assert (await row(session, f"SELECT COUNT(*) AS n FROM {table} WHERE account_key=:key", {"key": account_key(target)}))["n"] == 0
                assert (await row(session, "SELECT account_sequence FROM option_order_account WHERE account_key=:key", {"key": account_key(target)}))["account_sequence"] == 0
            result = await OptionEventInbox(sessions).apply(target, identity)
            assert result["processing_state"] == "APPLIED" and len(await lots(sessions, target)) == 1
    asyncio.run(scenario())


def test_normalization_and_native_revision_conflicts_preserve_original_raw_and_account_truth():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            identity = await staged(inbox, target, execution(target, command))
            with pytest.raises(OptionDomainError, match="RAW_NORMALIZATION_CONFLICT"):
                await inbox.stage(target, identity, execution(target, command, price="2"))
            initial = await inbox.apply(target, identity)
            conflict = await apply(inbox, target, execution(target, command, price="2"))
            assert conflict["processing_state"] == "QUARANTINED" and conflict["reason"] == "FILL_REVISION_CONFLICT"
            value = await fills.get_fill(target, initial["result_ref"]["fill_id"])
            assert value["price_decimal"] == "1.123456789012"
            assert (await inbox.get(target, identity, include_raw=True))["normalized"]["price"] == "1.123456789012"
    asyncio.run(scenario())


@pytest.mark.parametrize("evidence", ["raw", "allocation"])
def test_unresolved_broker_evidence_blocks_new_admission_but_not_historical_receipt(evidence):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            receipt = await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            if evidence == "raw": await inbox.receive(target, source="fixture", raw_payload=b"unknown")
            else: await apply(inbox, target, status(target, command, "FILLED"))
            assert await groups.accept(command, spec, adapter_id="alpaca_paper", issuer="options", guardian_instance_id="guardian") == receipt
            spec, next_command = inputs(target, "next")
            with pytest.raises(OptionDomainError, match="ORDER_EVIDENCE_PENDING"):
                await prepare(groups, sessions, spec, next_command)
    asyncio.run(scenario())


def test_installer_has_identical_inbox_and_native_link_authority():
    def block(path): return path.read_text().split("-- ATI_OPTIONS_V9_ORDER_INBOX_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_ORDER_INBOX_END", 1)[0]
    assert block(ROOT / "data/algo_trader.sql") == block(ROOT.parent / "algo-trader-ib/algo_trader.sql")


def test_account_scope_cannot_read_stage_or_apply_another_accounts_receipt_or_share_its_native_mapping():
    async def scenario():
        async with database() as (groups, _, sessions, target), database() as (other_groups, _, other_sessions, other):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            spec, other_command = inputs(other)
            await prepare(other_groups, other_sessions, spec, other_command)
            inbox = OptionEventInbox(sessions)
            identity = await staged(inbox, target, execution(target, command))
            for action in (inbox.get(other, identity), inbox.stage(other, identity, execution(other, other_command)), inbox.apply(other, identity)):
                with pytest.raises(OptionDomainError, match="RAW_RECEIPT_NOT_FOUND"):
                    await action
            ref = correlation(target, command, native="17", namespace="native-session")
            await apply(inbox, target, dict(kind="LINK", correlation=ref, leg_id=None))
            waiting = await apply(inbox, other, execution(other, other_command,
                correlation=correlation(native="17", namespace="native-session")))
            assert waiting["processing_state"] == "PENDING" and await lots(other_sessions, other) == []
    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["raw", "normalized"])
def test_altered_stored_evidence_is_quarantined_before_financial_projection(kind):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            identity = await staged(inbox, target, execution(target, command))
            async with sessions() as session:
                if kind == "raw":
                    await session.execute("UPDATE option_order_raw_inbox SET raw_payload=:raw WHERE receipt_id=:id", {"raw": b"tampered", "id": identity})
                else:
                    await session.execute("UPDATE option_order_raw_inbox SET normalized=JSON_SET(normalized,'$.price','7') WHERE receipt_id=:id", {"id": identity})
            value = await inbox.apply(target, identity)
            assert value["processing_state"] == "QUARANTINED" and value["reason"] == "RAW_AUTHORITY_CONFLICT"
            assert await lots(sessions, target) == []
    asyncio.run(scenario())


def test_status_outbox_failure_preserves_receipt_and_rolls_back_status_fact_and_group_projection(monkeypatch):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            identity = await staged(inbox, target, status(target, command, "FILLED"))
            from src.orders import options_ownership
            original = options_ownership.group_event
            async def fail(*args): raise RuntimeError("fixture progress outbox failure")
            monkeypatch.setattr(options_ownership, "group_event", fail)
            with pytest.raises(RuntimeError, match="fixture progress outbox"):
                await inbox.apply(target, identity)
            assert (await inbox.get(target, identity))["processing_state"] == "PENDING"
            assert (await groups.details(target, command.order_group.order_group_id))["order_group"]["status"] == "PENDING"
            async with sessions() as session:
                assert (await row(session, "SELECT COUNT(*) AS n FROM option_order_status_fact WHERE receipt_id=:id", {"id": identity}))["n"] == 0
            monkeypatch.setattr(options_ownership, "group_event", original)
            assert (await inbox.apply(target, identity))["processing_state"] == "APPLIED"
    asyncio.run(scenario())
