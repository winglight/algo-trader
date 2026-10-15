"""REST archive + actual codec + qualifications + HTTP feed + exact Orders."""

import asyncio
from dataclasses import replace
import json

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.activity_backfill import ActivityInterpretRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import digest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import QualificationBatch, QualificationRequest
from src.broker_runner.options_activity_interpretation import RunnerOptionActivityInterpreter
from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.broker_runner.options_backfill import RunnerOptionActivityBackfill
from src.broker_runner.options_normalization import RunnerOptionNormalizer, scope_of
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_lease_service import RunnerOptionContextGuard
from tests.broker_runner.test_options_backfill_mariadb import connect, request, records
from tests.broker_runner.test_options_journal_mariadb import database, query, runner_http
from tests.broker_runner.test_options_normalization_mariadb import fixture
from tests.orders.test_options_alias_mariadb import bound_inputs, EXEC
from tests.orders.test_options_groups_mariadb import database as orders_database, prepare, lots
from algo_trader_broker_adapter_alpaca_paper.raw_stream import CapturedTradeFrame

pytestmark = pytest.mark.integration


async def setup(journal, target, context, selection, spec, command, *, qualified=True):
    qualification_request, qualification_result, raw = fixture(target, spec, command)
    data = json.loads(raw)["data"]
    # Rebuild only this declared test fixture; production preserves raw bytes.
    data["legs"][0]["price"] = "2.123456789012"
    activities = []
    for index, leg in enumerate(data["legs"]):
        leg["execution_id"] = EXEC if index == 0 else "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        activities.append(dict(activity_type="FILL", type="fill", id="20261005140000::" + leg["execution_id"],
            order_id=data["order"]["id"], symbol=leg["symbol"], side=data["order"]["legs"][index]["side"],
            qty=leg["qty"], price=leg["price"], transaction_time=leg["timestamp"]))
    pages = {None: json.dumps(activities).encode(), activities[-1]["id"]: b"[]"}
    adapter, backend, calls = await connect(context, journal, selection, pages)
    active = context.active_adapter()
    active.decode_option_event = adapter.decode_option_event
    active.read_option_order_evidence = adapter.read_option_order_evidence
    order_calls = []
    async def order(query):
        order_calls.append(query)
        return json.dumps(data["order"]).encode()
    backend.get_option_order_evidence = order
    context.normalizer = RunnerOptionNormalizer(journal)
    if qualified: await context.normalizer.save_qualifications(target, qualification_request, qualification_result, adapter.adapter_id)
    raw = json.dumps(dict(stream="trade_updates", data=data)).encode()
    return adapter, backend, order_calls, raw, qualification_request, qualification_result, pages


async def consume(journal, context, sessions, target):
    async with runner_http(journal, context) as (client, _, _):
        return await OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client)).collect(target)


@pytest.mark.parametrize("rest_first", [True, False])
def test_real_rest_order_evidence_and_ws_in_either_order_post_only_two_exact_legs(rest_first):
    async def scenario():
        async with database() as (journal, target, runner_sessions, context, selection), orders_database(target) as (groups, _, sessions, _):
            spec, command = bound_inputs(target)
            await prepare(groups, sessions, spec, command)
            adapter, backend, calls, raw, *_ = await setup(journal, target, context, selection, spec, command)
            if not rest_first:
                await adapter._handle_native_trade_update(CapturedTradeFrame(raw, backend.raw_handler))
                assert (await consume(journal, context, sessions, target))["unresolved_receipts"] == 0
            worker = RunnerOptionActivityWorker(context, RunnerOptionActivityBackfill(journal),
                RunnerOptionActivityInterpreter(journal), None)
            result = await worker.run_once()
            assert result["backfill"].pagination_exhausted
            progress = result["interpretation"]
            assert progress.published == 2 and progress.pending == 0 and not progress.source_complete
            assert len(calls) == 1  # Second leg uses retained validated parent proof.
            assert (await consume(journal, context, sessions, target))["unresolved_receipts"] == 0
            if rest_first:
                await adapter._handle_native_trade_update(CapturedTradeFrame(raw, backend.raw_handler))
                assert (await consume(journal, context, sessions, target))["unresolved_receipts"] == 0
            assert len(await lots(sessions, target)) == 2
            async with sessions() as session:
                rows = (await session.execute("SELECT * FROM option_execution_identity WHERE account_key=:key", {"key": account_key(target)})).mappings().all()
                assert len(rows) == 2
                assert all(("::" in row["broker_execution_id"]) == rest_first for row in rows)
                assert (await groups.details(target, command.order_group.order_group_id))["order_group"]["status"] == "FILLED"
            archived = await records(runner_sessions, target, "broker_option_native_order_evidence")
            assert len(archived) == 1 and archived[0]["validated"]
            # Repeated overlap creates more provenance, never additional fills.
            await RunnerOptionActivityBackfill(journal).collect(request(target, scan="overlap", budget=2), context)
            # Restart performs one bounded current catch-up, then interprets
            # saved pages. Repeated provenance cannot create duplicate fills.
            result = await RunnerOptionActivityWorker(context, RunnerOptionActivityBackfill(journal),
                RunnerOptionActivityInterpreter(journal), None).run_once()
            assert result['backfill'].pagination_exhausted and result['interpretation'].published == 6
            assert (await consume(journal, context, sessions, target))["unresolved_receipts"] == 0
            assert len(await lots(sessions, target)) == 2
    asyncio.run(scenario())


def test_late_qualification_and_unresolved_front_are_replayed_without_losing_original_activities():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            spec, command = bound_inputs(target)
            adapter, _, _, _, q, result, pages = await setup(journal, target, context, selection, spec, command, qualified=False)
            native = json.loads(pages[None]); native[0]["symbol"] = "UNRESOLVED"
            pages[None] = json.dumps(native).encode()
            await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            replay = RunnerOptionActivityInterpreter(journal)
            request_replay = ActivityInterpretRequest(context=target, limit=1)
            await replay.replay(request_replay, context)
            await replay.replay(request_replay, context)
            work = await records(sessions, target, "broker_option_activity_work")
            assert len(work) == 2 and all(item["processing_state"] == "PENDING" for item in work)
            assert any(item["reason"] == "QUALIFICATION_PENDING" for item in work)
            await context.normalizer.save_qualifications(target, q, result, adapter.adapter_id)
            for _ in range(3): progress = await RunnerOptionActivityInterpreter(journal).replay(request_replay, context)
            assert progress.published == 1 and progress.pending == 1
            assert len(await records(sessions, target, "broker_option_raw_event")) == 1
    asyncio.run(scenario())


def test_raw_and_normalized_promotion_and_work_receipt_rollback_together_then_restart(monkeypatch):
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            spec, command = bound_inputs(target)
            await setup(journal, target, context, selection, spec, command)
            await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            original = journal._append
            async def fail(session, target, account, body):
                if body["kind"] == "NORMALIZED": raise RuntimeError("fixture activity promotion crash")
                return await original(session, target, account, body)
            monkeypatch.setattr(journal, "_append", fail)
            with pytest.raises(RuntimeError):
                await RunnerOptionActivityInterpreter(journal).replay(ActivityInterpretRequest(context=target, limit=1), context)
            assert not await records(sessions, target, "broker_option_raw_event")
            assert all(item["processing_state"] == "PENDING" for item in await records(sessions, target, "broker_option_activity_work"))
            assert len(await records(sessions, target, "broker_option_native_order_evidence")) == 1
            monkeypatch.setattr(journal, "_append", original)
            progress = await RunnerOptionActivityInterpreter(journal).replay(ActivityInterpretRequest(context=target, limit=10), context)
            assert progress.published == 2 and progress.pending == 0
    asyncio.run(scenario())


def test_six_concurrent_interpreters_publish_each_activity_once():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            spec, command = bound_inputs(target)
            await setup(journal, target, context, selection, spec, command)
            await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            await asyncio.gather(*(RunnerOptionActivityInterpreter(journal).replay(ActivityInterpretRequest(context=target, limit=10), context) for _ in range(6)))
            assert len(await records(sessions, target, "broker_option_raw_event")) == 2
            page = await journal.page(query(target))
            assert sum(item.kind == "NORMALIZED" for item in page.events) == 2
    asyncio.run(scenario())


def test_explicit_stock_order_is_excluded_unknown_activity_types_remain_in_archive():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            spec, command = bound_inputs(target)
            _, backend, _, _, _, _, pages = await setup(journal, target, context, selection, spec, command)
            values = json.loads(pages[None]); values[1]["activity_type"] = "OPASN"
            pages[None] = json.dumps(values).encode()
            original = backend.get_option_order_evidence
            async def stock(query):
                order = json.loads(await original(query)); order["legs"][0]["asset_class"] = "us_equity"
                return json.dumps(order).encode()
            backend.get_option_order_evidence = stock
            await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            progress = await RunnerOptionActivityInterpreter(journal).replay(ActivityInterpretRequest(context=target, limit=10), context)
            assert progress.non_option == 1 and progress.published == progress.pending == 0 and not progress.source_complete
            assert not await records(sessions, target, "broker_option_raw_event")
            assert len(await records(sessions, target, "broker_option_activity_item")) == 2
    asyncio.run(scenario())


def test_qualification_changed_after_decode_cannot_publish_old_contract_proof():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            spec, command = bound_inputs(target)
            adapter, _, _, _, _, result, _ = await setup(journal, target, context, selection, spec, command)
            old = result.results[0]
            key = replace(old.contract.key, deliverable_id="ALTERNATE_SYNTHETIC")
            identity = "opt_" + digest(dataclass_to_payload(key))
            alternate = replace(old, canonical_id=identity, contract=replace(old.contract, canonical_id=identity, key=key),
                binding=replace(old.binding, canonical_id=identity, metadata_version="fixture-v2"))
            original = context.active_adapter().decode_option_event
            async def decode_then_change(event, qualify, order):
                value = await original(event, qualify, order)
                await context.normalizer.save_qualifications(target,
                    QualificationRequest(**dataclass_to_payload(scope_of(target)), contracts=(alternate.contract,)),
                    QualificationBatch((alternate,), result.observed_at), adapter.adapter_id)
                return value
            context.active_adapter().decode_option_event = decode_then_change
            await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            await RunnerOptionActivityInterpreter(journal).replay(ActivityInterpretRequest(context=target, limit=1), context)
            assert not await records(sessions, target, "broker_option_raw_event")
            assert any(value["reason"] == "QUALIFICATION_AMBIGUOUS" for value in await records(sessions, target, "broker_option_activity_work"))
    asyncio.run(scenario())


def test_scope_change_during_native_order_read_keeps_original_order_without_publishing_old_request():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            spec, command = bound_inputs(target)
            _, backend, _, _, _, _, _ = await setup(journal, target, context, selection, spec, command)
            await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            original = backend.get_option_order_evidence
            async def changed(query):
                raw = await original(query)
                context.connection_changed()
                return raw
            backend.get_option_order_evidence = changed
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await RunnerOptionActivityInterpreter(journal).replay(ActivityInterpretRequest(context=target, limit=1), context)
            assert len(await records(sessions, target, "broker_option_native_order_evidence")) == 1
            assert not await records(sessions, target, "broker_option_raw_event")
            assert all(value["processing_state"] == "PENDING" for value in await records(sessions, target, "broker_option_activity_work"))
    asyncio.run(scenario())


def test_cached_native_order_tampering_remains_pending_without_another_financial_receipt():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            spec, command = bound_inputs(target)
            await setup(journal, target, context, selection, spec, command)
            await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            interpreter = RunnerOptionActivityInterpreter(journal)
            await interpreter.replay(ActivityInterpretRequest(context=target, limit=1), context)
            async with sessions() as session:
                await session.execute("UPDATE broker_option_native_order_evidence SET raw_payload=:raw WHERE account_key=:key", {"key": account_key(target), "raw": b'{}'})
            progress = await interpreter.replay(ActivityInterpretRequest(context=target, limit=1), context)
            assert progress.published == 1 and progress.pending == 1
            assert any(value["reason"] == "NATIVE_ORDER_CONFLICT" for value in await records(sessions, target, "broker_option_activity_work"))
            assert len(await records(sessions, target, "broker_option_raw_event")) == 1
    asyncio.run(scenario())


def test_interpretation_http_cannot_inject_native_facts_skip_cursors_or_bypass_service_roles():
    async def scenario():
        async with database() as (journal, target, _, context, selection):
            spec, command = bound_inputs(target)
            _, _, calls, *_ = await setup(journal, target, context, selection, spec, command)
            from tests.broker_runner.test_options_journal_mariadb import TOKENS
            async with runner_http(journal, context) as (_, http, app):
                path = "/broker/options/v1/activities/interpret"
                wire = ActivityInterpretRequest(context=target, limit=1).model_dump(mode="json")
                assert (await http.post(path, json=wire)).status_code == 401
                assert (await http.post(path, json=wire, headers={"Authorization": "Bearer " + TOKENS["market"]})).status_code == 403
                headers = {"Authorization": "Bearer " + TOKENS["account"]}
                assert (await http.post(path, json=wire, headers=headers)).status_code == 503
                app.state.option_activity_interpreter = RunnerOptionActivityInterpreter(journal)
                for change in ({"limit": 11}, {"limit": True}, {"fact": {}}, {"after_work_id": 999}, {"context": {}}):
                    assert (await http.post(path, json={**wire, **change}, headers=headers)).status_code == 422
                assert not calls
    asyncio.run(scenario())
