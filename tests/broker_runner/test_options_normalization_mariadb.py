"""Synthetic native combination → actual qualified codec → exact Orders fills."""

import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import (BrokerOptionBinding, OptionContract, OptionContractKey,
    QualificationBatch, QualificationRequest, QualificationResult)
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.order_events import client_order_reference
from src.broker_runner.options_normalization import RunnerOptionNormalizer, scope_of
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_lease_service import RunnerOptionContextGuard
from src.orders.options_store import row
from tests.broker_runner.test_options_journal_mariadb import database, query, runner_http
from tests.broker_runner.test_options_native_events_mariadb import native_adapter
from tests.orders.test_options_groups_mariadb import database as orders_database, inputs, lots, prepare
from algo_trader_broker_adapter_alpaca_paper.raw_stream import CapturedTradeFrame

pytestmark = pytest.mark.integration
IDS = [f"00000000-0000-4000-8000-{number:012d}" for number in range(8)]
TIME = "2026-10-05T14:00:00.123456789Z"


def fixture(target, spec, command):
    values, native, executions = [], [], []
    for index, leg in enumerate(spec.legs):
        wire = leg.contract.model_dump(mode="json")
        identity = wire.pop("contract_id")
        contract = OptionContract(identity, OptionContractKey(**wire), None, None, None, "ACTIVE")
        binding = BrokerOptionBinding("alpaca_paper", "0.1.0", "paper", target.account_id, identity,
            IDS[index+3], command.bindings[index].local_symbol, None, "2026-10-05T13:00:00Z", "fixture-v1")
        values.append(QualificationResult(identity, "EXACT", binding, contract, ()))
        native.append(dict(id=IDS[index+1], asset_id=binding.broker_contract_id, symbol=binding.local_symbol,
            asset_class="us_option", order_class="mleg", side=command.order_group.legs[index].side.lower(), client_order_id="native-child-label"))
        executions.append(dict(order_id=IDS[index+1], symbol=binding.local_symbol, execution_id="full::native-id-"+str(index),
            qty="2", price="2.123456789012" if index == 0 else "0.82", timestamp=TIME))
    result = QualificationBatch(tuple(values), "2026-10-05T13:00:00Z")
    request = QualificationRequest(**dataclass_to_payload(scope_of(target)), contracts=tuple(value.contract for value in values))
    data = dict(event="fill", timestamp=TIME, order=dict(id=IDS[0], client_order_id=client_order_reference(target, command.order_group.order_group_id),
        asset_class="", order_class="mleg", legs=native, filled_qty="999", filled_avg_price="888"),
        legs=executions, qty="999", price="777")
    raw = json.dumps(dict(stream="trade_updates", data=data)).encode().replace(b'"2.123456789012"', b'2.123456789012')
    return request, result, raw


async def connect_codec(context, journal):
    adapter, backend = await native_adapter(context, journal)
    context.active_adapter().decode_option_event = adapter.decode_option_event
    context.normalizer = RunnerOptionNormalizer(journal)
    return adapter, backend, context.normalizer


@pytest.mark.asyncio
async def test_repeated_qualification_keeps_evidence_without_replaying_unrelated_history():
    async with database() as (journal, target, sessions, context, selection):
        _, _, normalizer = await connect_codec(context, journal)
        await context.establish(selection)
        request, original, _ = fixture(target, *inputs(target))
        refreshed = replace(original, results=tuple(
            replace(item, binding=replace(item.binding, qualified_at="2026-10-05T13:00:01Z"))
            for item in original.results), observed_at="2026-10-05T13:00:01Z")
        context.active_adapter().qualify_option_contracts = AsyncMock(side_effect=[
            original, original, refreshed, refreshed, refreshed])
        normalizer.replay = AsyncMock(wraps=normalizer.replay)
        journal.signals = Mock()
        async with runner_http(journal, context, role="market") as (client, _, app):
            app.state.option_activity_worker = SimpleNamespace(replay_scope=(
                account_key(target), target.profile_id, context.active_adapter().adapter_id))
            assert await client.qualify_option_contracts(request) == original
            normalizer.replay.assert_awaited_once()
            journal.signals.notify.assert_any_call("runner.options.interpret", account_key(target))
            journal.signals.notify.reset_mock()
            assert await client.qualify_option_contracts(request) == original
            assert await client.qualify_option_contracts(request) == refreshed
            normalizer.replay.assert_awaited_once()
            journal.signals.notify.assert_not_called()
            async with sessions() as session:
                retained = await row(session, "SELECT COUNT(*) n FROM broker_option_qualification "
                                     "WHERE account_key=:key", {"key": account_key(target)})
                assert retained["n"] == 2 * len(original.results)
            app.state.option_activity_worker.replay_scope = (account_key(target), "another-profile",
                                                            context.active_adapter().adapter_id)
            assert await client.qualify_option_contracts(request) == refreshed
            assert normalizer.replay.await_count == 2
            del app.state.option_activity_worker
            assert await client.qualify_option_contracts(request) == refreshed
            assert normalizer.replay.await_count == 3


def test_late_qualification_http_replay_normalizes_original_frame_and_posts_only_actual_legs():
    async def scenario():
        async with database() as (journal, target, _, context, selection), orders_database(target) as (groups, _, sessions, _):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            adapter, backend, normalizer = await connect_codec(context, journal)
            await context.establish(selection)
            request, result, raw = fixture(target, spec, command)
            await backend.receive_trade(CapturedTradeFrame(raw, backend.raw_handler))
            page = await journal.page(query(target))
            assert len(page.events) == 1 and page.events[0].kind == "RAW"
            async with runner_http(journal, context) as (client, _, _):
                collector = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client))
                assert (await collector.collect(target))["unresolved_receipts"] == 1
            async def qualify(_): return result
            context.active_adapter().qualify_option_contracts = qualify
            async with runner_http(journal, context, role="market") as (client, _, _):
                assert await client.qualify_option_contracts(request) == result
            # Fair replay may have wrapped its cursor on this query; the next
            # bounded feed read reattempts any earlier unresolved frame.
            async with runner_http(journal, context) as (client, _, _):
                restored = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client))
                # The independent background pass discovers the persisted
                # scope; no Options/Guardian sync request drives this recovery.
                outcomes = await restored.run_once()
                assert len(outcomes) == 1
                outcome = outcomes[0]
                assert outcome["unresolved_receipts"] == 0 and outcome["consumed_sequence"] == 2
            assert len(await lots(sessions, target)) == 2
            assert (await groups.details(target, command.order_group.order_group_id))["order_group"]["status"] == "FILLED"
            async with sessions() as session:
                records = (await session.execute("SELECT f.quantity_decimal,f.price_decimal,f.commission_decimal FROM order_fills f JOIN orders o ON o.id=f.order_id WHERE o.execution_target_id=:key ORDER BY f.price_decimal DESC", {"key": account_key(target)})).mappings().all()
                assert len(records) == 2 and [str(record["quantity_decimal"]) for record in records] == ["2.000000000000"] * 2
                assert str(records[0]["price_decimal"]) == "2.123456789012"
                assert all(record["commission_decimal"] == 0 for record in records)
                fees = (await session.execute("SELECT raw_ref,fee_cash FROM option_fee_revision WHERE account_key=:key",
                    {"key": account_key(target)})).mappings().all()
                assert len(fees) == 2 and all(fee["raw_ref"] == "fee-model:alpaca-paper-options-v1"
                                              and fee["fee_cash"] == 0 for fee in fees)
            # Duplicate raw delivery remains visible but produces no new fills.
            await backend.receive_trade(CapturedTradeFrame(raw, backend.raw_handler))
            async with runner_http(journal, context) as (client, _, _):
                from tests.options_change_fixture import MemoryChangeSignals
                worker = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client), signals=MemoryChangeSignals())
                task = asyncio.create_task(worker.run())
                try:
                    deadline = asyncio.get_running_loop().time() + 5
                    while asyncio.get_running_loop().time() < deadline:
                        async with sessions() as session:
                            cursor = (await session.execute("SELECT consumed_sequence FROM option_broker_feed_cursor WHERE account_key=:key",
                                {"key": account_key(target)})).mappings().first()
                        if cursor["consumed_sequence"] == 4:
                            break
                        await asyncio.sleep(0.01)
                    assert cursor["consumed_sequence"] == 4
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                assert task.cancelled()
            assert len(await lots(sessions, target)) == 2
    asyncio.run(scenario())


def test_concurrent_normalizers_append_one_batch_and_crash_after_raw_can_resume(monkeypatch):
    async def scenario():
        async with database() as (journal, target, sessions, context, _):
            spec, command = inputs(target)
            adapter, _, normalizer = await connect_codec(context, journal)
            request, result, raw = fixture(target, spec, command)
            await normalizer.save_qualifications(target, request, result, adapter.adapter_id)
            receipt = await journal.receive(target, source="ALPACA_TRADE_UPDATES", raw_payload=raw)
            original = journal._append
            async def fail(*args): raise RuntimeError("fixture normalized outbox failure")
            monkeypatch.setattr(journal, "_append", fail)
            with pytest.raises(RuntimeError): await normalizer.process(adapter, target, receipt.raw.receipt_id)
            assert (await journal.page(query(target))).head_sequence == 1
            monkeypatch.setattr(journal, "_append", original)
            restored = RunnerOptionNormalizer(journal)
            assert all(await asyncio.gather(*(restored.process(adapter, target, receipt.raw.receipt_id) for _ in range(6))))
            page = await journal.page(query(target))
            assert page.head_sequence == 2 and page.events[-1].fact.kind == "BATCH"
            assert len(page.events[-1].fact.facts) == 6
    asyncio.run(scenario())


def test_unresolved_front_of_queue_does_not_starve_valid_later_native_frame():
    async def scenario():
        async with database() as (journal, target, _, context, _):
            spec, command = inputs(target)
            adapter, _, normalizer = await connect_codec(context, journal)
            request, result, raw = fixture(target, spec, command)
            await normalizer.save_qualifications(target, request, result, adapter.adapter_id)
            for _ in range(3): await journal.receive(target, source="ALPACA_TRADE_UPDATES", raw_payload=b"malformed")
            await journal.receive(target, source="ALPACA_TRADE_UPDATES", raw_payload=raw)
            for _ in range(4): await RunnerOptionNormalizer(journal).replay(adapter, target, limit=1)
            page = await journal.page(query(target))
            assert [event.kind for event in page.events] == ["RAW"] * 4 + ["NORMALIZED"]
    asyncio.run(scenario())


def test_qualification_cannot_cross_scope_or_change_economic_hash():
    async def scenario():
        async with database() as (journal, target, _, context, _):
            spec, command = inputs(target)
            adapter, _, normalizer = await connect_codec(context, journal)
            request, result, _ = fixture(target, spec, command)
            with pytest.raises(OptionDomainError):
                await normalizer.save_qualifications(target, replace(request, account="other"), result, adapter.adapter_id)
            wrong = replace(result.results[0], contract=replace(result.results[0].contract,
                key=replace(result.results[0].contract.key, strike="601")))
            with pytest.raises(OptionDomainError):
                await normalizer.save_qualifications(target, request, replace(result, results=(wrong, result.results[1])), adapter.adapter_id)
    asyncio.run(scenario())


def test_parent_only_fill_keeps_allocation_pending_and_creates_no_financial_row():
    async def scenario():
        async with database() as (journal, target, _, context, selection), orders_database(target) as (groups, _, sessions, _):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            adapter, backend, normalizer = await connect_codec(context, journal)
            await context.establish(selection)
            request, result, raw = fixture(target, spec, command)
            await normalizer.save_qualifications(target, request, result, adapter.adapter_id)
            wire = json.loads(raw)
            wire["data"].pop("legs")
            await backend.receive_trade(CapturedTradeFrame(json.dumps(wire).encode(), backend.raw_handler))
            async with runner_http(journal, context) as (client, _, _):
                assert (await OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client)).collect(target))["unresolved_receipts"] == 0
            state = await groups.details(target, command.order_group.order_group_id)
            assert "ALLOCATION_PENDING" in state["progress_reasons"]
            assert state["order_group"]["status"] != "FILLED" and await lots(sessions, target) == []
    asyncio.run(scenario())


def test_native_child_before_parent_links_replays_without_double_counting_shared_execution():
    async def scenario():
        async with database() as (journal, target, _, context, selection), orders_database(target) as (groups, _, sessions, _):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            adapter, backend, normalizer = await connect_codec(context, journal)
            await context.establish(selection)
            request, result, raw = fixture(target, spec, command)
            await normalizer.save_qualifications(target, request, result, adapter.adapter_id)
            wire = json.loads(raw)
            parent, execution = wire["data"]["order"], wire["data"]["legs"][1]
            child = {"stream": "trade_updates", "data": {"event": "fill", "order": parent["legs"][1],
                **{key: execution[key] for key in ("execution_id", "qty", "price", "timestamp")}}}
            await backend.receive_trade(CapturedTradeFrame(json.dumps(child).encode(), backend.raw_handler))
            async with runner_http(journal, context) as (client, _, _):
                collector = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client))
                assert (await collector.collect(target))["unresolved_receipts"] == 1
                assert await lots(sessions, target) == []
                await backend.receive_trade(CapturedTradeFrame(raw, backend.raw_handler))
                for _ in range(4): outcome = await collector.collect(target)
                assert outcome["unresolved_receipts"] == 0
            assert len(await lots(sessions, target)) == 2
            async with sessions() as session:
                events = (await session.execute("SELECT event_kind,COUNT(*) AS n FROM option_fill_outbox "
                    "WHERE account_key=:key GROUP BY event_kind", {"key": account_key(target)})).mappings().all()
                assert {event["event_kind"]: event["n"] for event in events} == {"FILL_REVISION": 2, "FEE_REVISION": 2}
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["ambiguous", "tampered", "concurrent-ambiguous"])
def test_ambiguous_or_corrupted_qualification_is_not_used_to_guess_an_execution(case):
    async def scenario():
        async with database() as (journal, target, sessions, context, _):
            spec, command = inputs(target)
            adapter, _, normalizer = await connect_codec(context, journal)
            request, result, raw = fixture(target, spec, command)
            await normalizer.save_qualifications(target, request, result, adapter.adapter_id)
            if case in {"ambiguous", "concurrent-ambiguous"}:
                old = result.results[0]
                key = replace(old.contract.key, deliverable_id="ADJUSTED_SYNTHETIC")
                identity = "opt_" + digest(dataclass_to_payload(key))
                alternate = replace(old, canonical_id=identity, contract=replace(old.contract, canonical_id=identity, key=key),
                    binding=replace(old.binding, canonical_id=identity, metadata_version="fixture-v2"))
                batch = QualificationBatch((alternate,), result.observed_at)
                selection = QualificationRequest(**dataclass_to_payload(scope_of(target)), contracts=(alternate.contract,))
                if case == "concurrent-ambiguous":
                    original = adapter.decode_option_event
                    async def decode_then_change(event, resolver):
                        decoded = await original(event, resolver)
                        await normalizer.save_qualifications(target, selection, batch, adapter.adapter_id)
                        return decoded
                    adapter.decode_option_event = decode_then_change
                else:
                    await normalizer.save_qualifications(target, selection, batch, adapter.adapter_id)
            else:
                async with sessions() as session:
                    await session.execute("UPDATE broker_option_qualification SET payload_hash=:hash WHERE account_key=:key",
                        {"key": account_key(target), "hash": "0" * 64})
            receipt = await journal.receive(target, source="ALPACA_TRADE_UPDATES", raw_payload=raw)
            assert not await normalizer.process(adapter, target, receipt.raw.receipt_id)
            assert (await journal.page(query(target))).head_sequence == 1
            async with sessions() as session:
                attempt = await row(session, "SELECT reason FROM broker_option_normalization_attempt WHERE receipt_id=:id", {"id": receipt.raw.receipt_id})
                assert attempt["reason"] == ("QUALIFICATION_CONFLICT" if case == "tampered" else "QUALIFICATION_AMBIGUOUS")
    asyncio.run(scenario())
