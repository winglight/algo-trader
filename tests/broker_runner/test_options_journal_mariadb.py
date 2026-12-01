"""Real Runner/Orders journal transactions; all native inputs are synthetic."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage, JournalQuery, SourceWatermark, journal_event_id
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import client_order_reference
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.options_journal import RunnerOptionJournal
from src.broker_runner.options_normalization import RunnerOptionNormalizer
from src.broker_runner.options_routes import router as runner_router
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_lease_service import RunnerOptionContextGuard
from src.orders.options_store import row
from src.orders.routes.options_events import router as orders_router
from tests.broker_runner.test_options_context_mariadb import database as context_database, proof, runtime
from tests.orders.test_options_groups_mariadb import ROOT, database as orders_database, inputs, lots, prepare
from tests.orders.test_options_inbox_mariadb import execution

pytestmark = pytest.mark.integration
TOKENS = {name: name + "-" * 32 for name in ("orders", "account", "market", "risk", "options")}


def target_of(connection):
    scope = connection.scope
    return ExecutionTarget(broker=connection.broker, environment=scope.environment.upper(), account_id=scope.account,
        profile_id=scope.profile_id, expected_generation=scope.expected_generation)


@asynccontextmanager
async def database(*, retired_ib=False):
    async with context_database() as (repository, native_hash, sessions):
        source = (ROOT / "data/algo_trader.sql").read_text()
        sql = "\n".join(source.split(f"-- ATI_OPTIONS_V9_{name}_BEGIN", 1)[1].split(f"-- ATI_OPTIONS_V9_{name}_END", 1)[0]
                        for name in ("RUNNER_JOURNAL", "RUNNER_NORMALIZATION", "RUNNER_ACTIVITIES", "ACTIVITY_INTERPRETATION"))
        sql = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
        async with sessions() as session:
            for statement in sql.split(";"):
                if statement.strip(): await session.execute(statement)
        context, request, *_ = runtime(repository, native_hash)
        if retired_ib:
            original = proof(native_hash, broker='IBKR', environment='LIVE')
            target = await repository.activate(original)
            await repository.invalidate(original.connection_id)
        else:
            target = target_of(await context.establish(request))
        try:
            yield RunnerOptionJournal(sessions), target, sessions, context, request
        finally:
            async with sessions() as session:
                for table in ("broker_option_activity_work", "broker_option_activity_replay_cursor", "broker_option_native_order_evidence", "broker_option_activity_item", "broker_option_activity_page", "broker_option_activity_scan", "broker_option_normalization_attempt", "broker_option_normalization_cursor", "broker_option_qualification",
                              "broker_option_event_outbox", "broker_option_watermark", "broker_option_raw_event", "broker_option_journal_account"):
                    await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": account_key(target)})


def query(target, after=0, limit=100):
    return JournalQuery(context=target, after_sequence=after, limit=limit)


def watermark(*, dataset="EXECUTIONS", complete=False, ref="fixture-run"):
    return SourceWatermark(source="fixture-source", dataset=dataset, source_ref=ref, query_hash="a" * 64,
        range_start="2026-10-04T00:00:00Z", range_end="2026-10-04T01:00:00Z", cursor=None if complete else "remaining-page",
        source_complete=complete, unresolved_refs=[] if complete else ["gap"], reconciled_at="2026-10-04T01:00:01Z")


@asynccontextmanager
async def runner_http(journal, context, *, role="orders"):
    app = FastAPI()
    app.state.option_journal = journal
    app.state.option_context = context
    app.state.options_service_auth = OptionServiceAuth(TOKENS)
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(runner_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture-runner") as http:
        client = BrokerRunnerClient(object(), options_service_token=TOKENS[role])
        async def connected(): return http
        client._ensure_client = connected
        yield client, http, app


def test_raw_receipts_and_later_normalization_have_contiguous_separate_delivery_events_after_restart():
    async def scenario():
        async with database() as (journal, target, sessions, _, _):
            notifications = []
            class Signals:
                async def notify(self, topic, key):
                    head = await journal.page(query(target))
                    notifications.append((topic, key, head.head_sequence))
            journal.signals = Signals()
            raw = await journal.receive(target, source="fixture-source", raw_payload=b'{"price":1.123456789012}', native_event_id=None)
            first = await journal.page(query(target))
            assert first.next_sequence == 1 and not first.has_more
            _, command = inputs(target)
            await journal.normalize(target, raw.raw.receipt_id, execution(target, command))
            await journal.normalize(target, raw.raw.receipt_id, execution(target, command))
            restarted = RunnerOptionJournal(sessions)
            second = await restarted.page(query(target, after=1))
            assert [event.kind for event in second.events] == ["NORMALIZED"] and second.next_sequence == 2
            assert (await restarted.page(query(target, limit=1))).has_more
            assert notifications == [('runner.options.journal', account_key(target), 1),
                                     ('runner.options.journal', account_key(target), 2)]
    asyncio.run(scenario())


def test_concurrent_repeated_native_ids_are_all_retained_without_duplicate_normalization_events():
    async def scenario():
        async with database() as (journal, target, _, _, _):
            receipts = await asyncio.gather(*(journal.receive(target, source="fixture-source", raw_payload=b"malformed raw", native_event_id="same") for _ in range(8)))
            assert sorted(value.sequence for value in receipts) == list(range(1, 9))
            _, command = inputs(target)
            await asyncio.gather(*(journal.normalize(target, receipts[0].raw.receipt_id, execution(target, command)) for _ in range(8)))
            page = await journal.page(query(target))
            assert page.head_sequence == 9 and len(page.events) == 9
    asyncio.run(scenario())


def test_retained_inactive_identity_replays_after_restart_into_orders_for_retired_scope():
    async def scenario():
        async with database(retired_ib=True) as (journal, target, sessions, _, _), orders_database(target) as (groups, _, orders_sessions, _):
            spec, command = inputs(target)
            await prepare(groups, orders_sessions, spec, command, adapter_id='ibkr_paper')
            group_id = command.order_group.order_group_id
            reference = client_order_reference(target, group_id)
            original = dict(account='U12345', orderRef=reference, orderId=81, clientId=1, permId=987, whatIf=False)
            raw_receipts = []
            for kind in ('openOrder', 'orderStatus'):
                raw_receipts.append(await journal.receive(target, source='IB_OPTION_CALLBACK', raw_payload=canonical_bytes(
                    dict(kind=kind, native_account_ref='U12345', order=original, contract={'secType': 'OPT'},
                         state=dict(status='Inactive', orderId=81, clientId=1, permId=987, filled=2)))))
            restarted = RunnerOptionJournal(sessions)
            normalizer = RunnerOptionNormalizer(restarted)
            await normalizer.replay_inactive_callbacks()
            await normalizer.replay_inactive_callbacks()
            results = await restarted.page(query(target, after=2))
            assert [event.receipt_id for event in results.events] == [item.raw.receipt_id for item in raw_receipts]
            assert [fact.kind for event in results.events for fact in event.fact.facts] == ['LINK', 'LINK']
            collector = OptionJournalCollector(orders_sessions, SimpleNamespace(option_journal_events=restarted.page), None)
            await collector.catch_up(target)
            async with orders_sessions() as session:
                values = await row(session, """SELECT COUNT(*) AS n FROM option_order_raw_inbox
                    WHERE account_key=:key AND processing_state='APPLIED'""", {'key': account_key(target)})
                assert values['n'] == 2
            assert not await lots(orders_sessions, target)
    asyncio.run(scenario())


def test_event_catchup_drains_all_journal_pages_and_attempts_each_unresolved_receipt_once():
    async def scenario():
        async with database() as (journal, target, _, _, _), orders_database(target) as (groups, _, sessions, _):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            async with journal.sessions() as session:
                account = await journal._lock(session, target)
                for index in range(103):
                    raw = await journal.receive_in_transaction(session, target, account,
                        source='fixture', raw_payload=b'callback-' + str(index).encode())
                    fact = execution(target, command, broker_execution_id='native-' + str(index))
                    if index:
                        fact['correlation']['client_order_ref'] = 'unknown-order'
                    await journal.normalize_in_transaction(session, target, account, raw.raw.receipt_id, fact)
            client = SimpleNamespace(option_journal_events=AsyncMock(side_effect=journal.page))
            collector = OptionJournalCollector(sessions, client, None)
            applied, apply = [], collector.inbox.apply
            async def tracked(target, receipt_id):
                applied.append(receipt_id)
                return await apply(target, receipt_id)
            collector.inbox.apply = tracked
            result = await collector.catch_up(target)
            assert result['consumed_sequence'] == 206 and client.option_journal_events.await_count == 3
            assert len(applied) == len(set(applied)) == 103
            assert len(await lots(sessions, target)) == 1
            async with sessions() as session:
                unresolved = await row(session, "SELECT COUNT(*) AS n FROM option_order_raw_inbox WHERE account_key=:key AND processing_state='PENDING'",
                                       {'key': account_key(target)})
                assert unresolved['n'] == 102
    asyncio.run(scenario())


def test_delayed_old_connection_facts_remain_deliverable_from_retained_verified_scope():
    async def scenario():
        async with database() as (journal, old, _, context, request):
            context.connection_changed()
            current = target_of(await context.establish(request))
            assert current.expected_generation == old.expected_generation + 1
            await journal.receive(old, source="fixture-delayed", raw_payload=b"delayed callback")
            async with runner_http(journal, context) as (client, _, _):
                page = await client.option_journal_events(query(current))
                assert page.events[0].raw.observed_target == old
                old_page = await client.option_journal_events(query(old))
                assert old_page.events == page.events and old_page.context == old
                with pytest.raises(OptionDomainError, match="BROKER_EVIDENCE_SCOPE_UNKNOWN"):
                    await client.option_journal_events(query(old.model_copy(update={"profile_id": "never-verified"})))
    asyncio.run(scenario())


def test_source_watermarks_are_independent_immutable_and_never_mean_feed_or_all_sources_complete():
    async def scenario():
        async with database() as (journal, target, _, _, _):
            await journal.receive(target, source="fixture-source", raw_payload=b"unresolved native record")
            await journal.watermark(target, watermark(complete=True))
            await journal.watermark(target, watermark(complete=True))
            await journal.watermark(target, watermark(dataset="LIFECYCLE"))
            page = await journal.page(query(target))
            assert page.head_sequence == 3 and not page.has_more
            assert page.events[1].captured_through_sequence == 1
            assert page.events[1].watermark.source_complete and not page.events[2].watermark.source_complete
            assert "complete" not in page.model_dump() and page.events[0].kind == "RAW"
            with pytest.raises(OptionDomainError, match="SOURCE_WATERMARK_CONFLICT"):
                await journal.watermark(target, watermark(complete=False))
    asyncio.run(scenario())


def test_raw_and_normalization_outbox_failures_rollback_only_their_own_atomic_stage(monkeypatch):
    async def scenario():
        async with database() as (journal, target, sessions, _, _):
            original = journal._append
            async def fail(*args): raise RuntimeError("fixture journal outbox failure")
            monkeypatch.setattr(journal, "_append", fail)
            with pytest.raises(RuntimeError, match="fixture journal outbox"):
                await journal.receive(target, source="fixture", raw_payload=b"raw")
            monkeypatch.setattr(journal, "_append", original)
            assert (await journal.page(query(target))).head_sequence == 0
            raw = await journal.receive(target, source="fixture", raw_payload=b"raw")
            monkeypatch.setattr(journal, "_append", fail)
            _, command = inputs(target)
            with pytest.raises(RuntimeError, match="fixture journal outbox"):
                await journal.normalize(target, raw.raw.receipt_id, execution(target, command))
            async with sessions() as session:
                record = await row(session, "SELECT * FROM broker_option_raw_event WHERE receipt_id=:id", {"id": raw.raw.receipt_id})
                assert record["correlation_state"] == "RAW" and record["normalized"] is None
            monkeypatch.setattr(journal, "_append", original)
            await journal.normalize(target, raw.raw.receipt_id, execution(target, command))
            assert (await journal.page(query(target))).head_sequence == 2
    asyncio.run(scenario())


def test_unknown_scope_and_changed_normalization_cannot_reassign_raw_evidence():
    async def scenario():
        async with database() as (journal, target, _, _, _):
            unknown = ExecutionTarget(**{**target.model_dump(), "expected_generation": 100})
            with pytest.raises(OptionDomainError, match="BROKER_EVIDENCE_SCOPE_UNKNOWN"):
                await journal.receive(unknown, source="fixture", raw_payload=b"raw")
            raw = await journal.receive(target, source="fixture", raw_payload=b"raw")
            _, command = inputs(target)
            await journal.normalize(target, raw.raw.receipt_id, execution(target, command))
            with pytest.raises(OptionDomainError, match="RAW_NORMALIZATION_CONFLICT"):
                await journal.normalize(target, raw.raw.receipt_id, execution(target, command, price="2"))
            with pytest.raises(OptionDomainError, match="JOURNAL_CURSOR_INVALID"):
                await journal.page(query(target, after=100))
    asyncio.run(scenario())


def test_two_http_hops_recover_normalization_after_raw_was_consumed_and_project_one_exact_fill():
    async def scenario():
        async with database() as (journal, target, _, context, _), orders_database(target) as (groups, fills, sessions, _):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            raw = await journal.receive(target, source="fixture-source", raw_payload=b'{"fixture":true}')
            async with runner_http(journal, context) as (client, _, _):
                app = FastAPI()
                app.state.options_service_auth = OptionServiceAuth(TOKENS)
                app.state.option_journal_collector = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client))
                app.add_exception_handler(OptionDomainError, option_error_response)
                app.include_router(orders_router)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture-orders") as http:
                    body, headers = {"context": target.model_dump(mode="json"), "limit": 10}, {"authorization": "Bearer " + TOKENS["risk"]}
                    first = await http.post("/internal/options/v1/order-groups/broker-events/sync", json=body, headers=headers)
                    assert first.status_code == 200, first.text
                    assert first.json()["consumed_sequence"] == 1 and first.json()["unresolved_receipts"] == 1
                    assert await lots(sessions, target) == []
                    await journal.normalize(target, raw.raw.receipt_id, execution(target, command))
                    app.state.option_journal_collector = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client))
                    second = await http.post("/internal/options/v1/order-groups/broker-events/sync", json=body, headers=headers)
                    assert second.status_code == 200, second.text
                    assert second.json()["consumed_sequence"] == 2 and second.json()["unresolved_receipts"] == 0
                    third = await http.post("/internal/options/v1/order-groups/broker-events/sync", json=body, headers=headers)
                    assert third.json()["consumed_sequence"] == 2 and third.json()["replayed_receipts"] == 0
                    owned = await lots(sessions, target)
                    assert len(owned) == 1 and owned[0]["open_contracts"] == 1
                    assert (await fills.get_fill(target, owned[0]["fill_id"]))["price_decimal"] == "1.123456789012"
    asyncio.run(scenario())


def test_consumer_cursor_failure_rolls_back_entire_page_then_duplicate_workers_consume_it_once():
    async def scenario():
        async with database() as (journal, target, _, _, _), orders_database(target) as (groups, _, sessions, _):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            raw = await journal.receive(target, source="fixture-source", raw_payload=b"raw")
            await journal.normalize(target, raw.raw.receipt_id, execution(target, command))
            page = await journal.page(query(target))
            class FailCursor:
                def __init__(self, session): self.session = session
                async def execute(self, sql, params=None):
                    if "SET consumed_sequence=" in sql: raise RuntimeError("fixture cursor failure")
                    return await self.session.execute(sql, params)
            @asynccontextmanager
            async def faulty():
                async with sessions() as session: yield FailCursor(session)
            with pytest.raises(RuntimeError, match="fixture cursor"):
                await OptionJournalCollector(faulty, None, None).ingest(page)
            async with sessions() as session:
                for table in ("option_broker_feed_cursor", "option_broker_feed_event", "option_order_raw_inbox"):
                    assert (await row(session, f"SELECT COUNT(*) AS n FROM {table} WHERE account_key=:key", {"key": account_key(target)}))["n"] == 0
            collector = OptionJournalCollector(sessions, None, None)
            assert await asyncio.gather(*(collector.ingest(page) for _ in range(6))) == [2] * 6
            await asyncio.gather(*(collector.replay(target) for _ in range(6)))
            assert len(await lots(sessions, target)) == 1
            async with sessions() as session:
                assert (await row(session, "SELECT raw_sequence FROM option_order_account WHERE account_key=:key", {"key": account_key(target)}))["raw_sequence"] == 1
    asyncio.run(scenario())


def test_consumer_gap_and_previously_consumed_content_change_are_not_skipped():
    async def scenario():
        async with database() as (journal, target, _, _, _), orders_database(target) as (_, _, sessions, _):
            for _ in range(2): await journal.receive(target, source="fixture", raw_payload=b"raw")
            collector = OptionJournalCollector(sessions, None, None)
            with pytest.raises(OptionDomainError, match="JOURNAL_GAP"):
                await collector.ingest(await journal.page(query(target, after=1)))
            page = await journal.page(query(target))
            await collector.ingest(page)
            wire = page.model_dump(mode="json")
            wire["events"][0]["raw"]["source"] = "changed-source"
            wire["events"][0]["event_id"] = journal_event_id(target, wire["events"][0])
            with pytest.raises(OptionDomainError, match="JOURNAL_INTEGRITY_CONFLICT"):
                await collector.ingest(JournalPage.model_validate(wire))
    asyncio.run(scenario())


def test_replay_fairness_passes_unresolved_early_receipts_and_wraps_after_new_links():
    async def scenario():
        async with database() as (journal, target, _, _, _), orders_database(target) as (groups, _, sessions, _):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            for index in range(3):
                raw = await journal.receive(target, source="fixture", raw_payload=b"raw")
                fact = execution(target, command, broker_execution_id="native-" + str(index))
                if index < 2: fact["correlation"]["client_order_ref"] = "unknown"
                await journal.normalize(target, raw.raw.receipt_id, fact)
            collector = OptionJournalCollector(sessions, None, None)
            await collector.ingest(await journal.page(query(target)))
            assert (await collector.replay(target, limit=1))[0]["processing_state"] == "PENDING"
            assert (await collector.replay(target, limit=1))[0]["processing_state"] == "PENDING"
            assert (await collector.replay(target, limit=1))[0]["processing_state"] == "APPLIED"
            assert (await collector.replay(target, limit=1))[0]["receive_sequence"] == 1
            assert len(await lots(sessions, target)) == 1
    asyncio.run(scenario())


def test_journal_api_authorization_and_connection_change_preserve_verified_historical_evidence():
    async def scenario():
        async with database() as (journal, target, _, context, _):
            await journal.receive(target, source="fixture", raw_payload=b"raw")
            async with runner_http(journal, context) as (client, http, app):
                for actor in (None, "market", "options", "risk"):
                    headers = {} if actor is None else {"authorization": "Bearer " + TOKENS[actor]}
                    result = await http.post("/broker/options/v1/events/query", json=query(target).model_dump(mode="json"), headers=headers)
                    assert result.status_code == (401 if actor is None else 403)
                original = journal.page
                async def changed(value):
                    result = await original(value)
                    context.connection_changed()
                    return result
                journal.page = changed
                page = await client.option_journal_events(query(target))
                assert len(page.events) == 1 and page.context == target
                with pytest.raises(OptionDomainError, match="BROKER_EVIDENCE_SCOPE_UNKNOWN"):
                    await client.option_journal_events(query(target.model_copy(update={"account_id": "unverified-account"})))
    asyncio.run(scenario())


def test_connection_change_after_consumption_retains_facts_and_new_generation_recovers_without_refill():
    async def scenario():
        async with database() as (journal, target, _, context, request), orders_database(target) as (groups, _, sessions, _):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            raw = await journal.receive(target, source="fixture", raw_payload=b"raw")
            await journal.normalize(target, raw.raw.receipt_id, execution(target, command))
            async with runner_http(journal, context) as (client, _, _):
                original = client.option_journal_events
                async def changed(query):
                    result = await original(query)
                    context.connection_changed()
                    return result
                client.option_journal_events = changed
                collector = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client))
                initial = await collector.collect(target)
                assert initial["consumed_sequence"] == 2 and initial["unresolved_receipts"] == 0
                assert len(await lots(sessions, target)) == 1
                client.option_journal_events = original
                current = target_of(await context.establish(request))
                result = await collector.collect(current)
                assert result["consumed_sequence"] == 2 and result["replayed_receipts"] == 0
                assert len(await lots(sessions, target)) == 1
    asyncio.run(scenario())


def test_byte_limited_pages_are_contiguous_and_do_not_load_an_unbounded_blob_batch():
    async def scenario():
        async with database() as (journal, target, _, _, _):
            for _ in range(3):
                await journal.receive(target, source="fixture", raw_payload=b"a" * (4 * 1024 * 1024))
            first = await journal.page(query(target))
            assert first.next_sequence == 2 and first.head_sequence == 3 and first.has_more
            assert len(canonical_bytes(first.model_dump(mode="json"))) < 16 * 1024 * 1024
            last = await journal.page(query(target, after=2))
            assert last.next_sequence == 3 and not last.has_more and len(last.events) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("suffix", ["RUNNER_JOURNAL", "RUNNER_NORMALIZATION", "RUNNER_ACTIVITIES", "ACTIVITY_INTERPRETATION", "EXECUTION_ALIASES", "ORDERS_CONSUMER"])
def test_installers_match_for_both_service_owned_journals(suffix):
    def block(path): return path.read_text().split(f"-- ATI_OPTIONS_V9_{suffix}_BEGIN", 1)[1].split(f"-- ATI_OPTIONS_V9_{suffix}_END", 1)[0]
    assert block(ROOT / "data/algo_trader.sql") == block(ROOT.parent / "algo-trader-ib/algo_trader.sql")
