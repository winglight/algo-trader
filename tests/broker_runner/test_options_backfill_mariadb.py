"""Real MariaDB, actual Alpaca page codec and scoped HTTP; synthetic sources."""

import asyncio
from hashlib import sha256
import json

import httpx
import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.activity_backfill import ActivityBackfillRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.options_backfill import RunnerOptionActivityBackfill
from tests.broker_runner.test_options_journal_mariadb import database, query, runner_http, target_of
from tests.broker_runner.test_options_native_events_mariadb import native_adapter
from algo_trader_broker_adapter_alpaca_paper.clients import AlpacaClients

pytestmark = pytest.mark.integration


def request(target, *, scan="synthetic-backfill", budget=1):
    return ActivityBackfillRequest(context=target, scan_id=scan, range_start="2026-10-01T00:00:00Z",
        range_end="2026-10-04T00:00:00Z", page_budget=budget)


def page(*ids):
    return json.dumps([dict(id=value, activity_type="FILL", price="1.123456789012") for value in ids]).encode()


async def connect(context, journal, selection, pages):
    adapter, backend = native_adapter(context, journal)
    active, calls = context.active_adapter(), []
    active.read_option_activity_page = adapter.read_option_activity_page
    active.index_option_activity_page = adapter.index_option_activity_page
    active.option_recovery_policy = adapter.option_recovery_policy
    async def get(query):
        calls.append(query)
        return pages[query.cursor]
    backend.get_option_activity_page = get
    await context.establish(selection)
    return adapter, backend, calls


async def records(sessions, target, table):
    async with sessions() as session:
        return (await session.execute(f"SELECT * FROM {table} WHERE account_key=:key", {"key": account_key(target)})).mappings().all()


def test_actual_http_native_bytes_to_database_indexes_and_watermarks_continue_after_process_restart(monkeypatch):
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            first = b'[{"id":"date::full-id","activity_type":"FILL","price":1.123456789012}, {"id":"date::full-id","activity_type":"OPASN"}, {"id":"last","activity_type":"FUTURE_UNKNOWN"}]'
            adapter, backend, _ = await connect(context, journal, selection, {})
            requests = []
            def handler(query):
                requests.append(query)
                return httpx.Response(200, content=first if "page_token" not in query.url.params else b"[]")
            original = httpx.AsyncClient
            # Only the broker HTTPS client is replaced; Runner HTTP still uses
            # ASGI transport through its actual authenticated typed client.
            def native_http(**kwargs):
                if kwargs.get("base_url") == "https://paper-api.alpaca.markets": kwargs["transport"] = httpx.MockTransport(handler)
                return original(**kwargs)
            monkeypatch.setattr(httpx, "AsyncClient", native_http)
            backend.get_option_activity_page = AlpacaClients(adapter._settings).get_option_activity_page
            async with runner_http(journal, context) as (client, _, app):
                app.state.option_activity_backfill = RunnerOptionActivityBackfill(journal)
                result = await client.backfill_option_activities(request(target))
                assert result.pages_indexed == 1 and result.records_indexed == 3 and not result.pagination_exhausted
                assert not result.source_complete
                app.state.option_activity_backfill = RunnerOptionActivityBackfill(journal)
                result = await client.backfill_option_activities(request(target, budget=10))
                assert result.pagination_exhausted and result.pages_indexed == 2 and not result.source_complete
                assert await client.backfill_option_activities(request(target)) == result
            assert len(requests) == 2 and requests[1].url.params["page_token"] == "last"
            stored = await records(sessions, target, "broker_option_activity_page")
            assert {item["raw_payload"] for item in stored} == {first, b"[]"}
            indexed = await records(sessions, target, "broker_option_activity_item")
            assert len(indexed) == 3 and {item["activity_type"] for item in indexed} == {"FILL", "OPASN", "FUTURE_UNKNOWN"}
            raw_by_id = {item["page_id"]: item["raw_payload"] for item in stored}
            for item in indexed:
                assert sha256(raw_by_id[item["page_id"]][item["byte_start"]:item["byte_end"]]).hexdigest() == item["raw_hash"]
            feed = await journal.page(query(target))
            assert len(feed.events) == 9 and all(item.kind == "WATERMARK" for item in feed.events)
            assert {item.watermark.dataset for item in feed.events} == {"EXECUTIONS", "FEES", "LIFECYCLE"}
            assert all(not item.watermark.source_complete for item in feed.events)
            assert not await records(sessions, target, "broker_option_raw_event")  # pages aren't invented fills
    asyncio.run(scenario())


def test_index_cursor_and_watermarks_rollback_together_raw_page_survives_and_replays_without_network(monkeypatch):
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            _, _, calls = await connect(context, journal, selection, {None: page("a"), "a": b"[]"})
            original = journal._append
            async def fail(session, target, account, body):
                if body["watermark"]["source_ref"].startswith("ap_"): raise RuntimeError("fixture page outbox failure")
                return await original(session, target, account, body)
            monkeypatch.setattr(journal, "_append", fail)
            with pytest.raises(RuntimeError, match="page outbox"):
                await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            assert len(calls) == 1 and (await journal.page(query(target))).head_sequence == 3
            assert (await records(sessions, target, "broker_option_activity_page"))[0]["state"] == "RAW"
            assert (await records(sessions, target, "broker_option_activity_scan"))[0]["pages_indexed"] == 0
            assert not await records(sessions, target, "broker_option_activity_item")
            monkeypatch.setattr(journal, "_append", original)
            result = await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            assert result.records_indexed == 1 and len(calls) == 1
            assert (await journal.page(query(target))).head_sequence == 6
    asyncio.run(scenario())


def test_concurrent_workers_retain_each_observation_and_advance_one_server_cursor():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            _, backend, _ = await connect(context, journal, selection, {})
            calls, entered = [], asyncio.Event()
            async def get(native):
                calls.append(native)
                if len(calls) == 6: entered.set()
                await asyncio.wait_for(entered.wait(), 10)
                return page("a")
            backend.get_option_activity_page = get
            values = await asyncio.gather(*(RunnerOptionActivityBackfill(journal).collect(request(target), context) for _ in range(6)))
            assert all(value.pages_indexed == 1 for value in values)
            stored = await records(sessions, target, "broker_option_activity_page")
            assert len(stored) == 6 and sum(value["state"] == "INDEXED" for value in stored) == 1
            assert len(await records(sessions, target, "broker_option_activity_item")) == 1
            assert (await journal.page(query(target))).head_sequence == 6
    asyncio.run(scenario())


@pytest.mark.parametrize("raw", [b'{broken page', b'[{"activity_type":"FILL"}]', page("a", "a")])
def test_bad_pages_are_retained_not_exhausted_and_later_valid_response_can_resume(raw):
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            pages = {None: raw}
            _, _, calls = await connect(context, journal, selection, pages)
            result = await RunnerOptionActivityBackfill(journal).collect(request(target, budget=10), context)
            assert result.pages_indexed == 0 and not result.pagination_exhausted
            assert "ACTIVITY_PAGE_INVALID" in result.unresolved_refs and len(calls) == 1
            retained = (await records(sessions, target, "broker_option_activity_page"))[0]
            assert retained["raw_payload"] == raw and retained["state"] == "INVALID"
            pages[None] = b"[]"
            result = await RunnerOptionActivityBackfill(journal).collect(request(target), context)
            assert result.pagination_exhausted and result.pages_indexed == 1 and len(calls) == 2
    asyncio.run(scenario())


def test_cursor_cycle_stops_with_retained_evidence_and_does_not_advance_missing_page():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            _, _, calls = await connect(context, journal, selection, {None: page("a"), "a": page("b"), "b": page("a")})
            result = await RunnerOptionActivityBackfill(journal).collect(request(target, budget=10), context)
            assert result.pages_indexed == 2 and result.records_indexed == 2 and not result.pagination_exhausted
            assert "ACTIVITY_PAGINATION_CYCLE" in result.unresolved_refs
            assert len(calls) == 3 and len(await records(sessions, target, "broker_option_activity_page")) == 3
    asyncio.run(scenario())


def test_inflight_connection_change_retains_old_page_and_current_generation_resumes_without_refetch():
    async def scenario():
        async with database() as (journal, old, sessions, context, selection):
            _, backend, _ = await connect(context, journal, selection, {})
            calls = []
            async def get(native):
                calls.append(native)
                context.connection_changed()
                return page("a")
            backend.get_option_activity_page = get
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await RunnerOptionActivityBackfill(journal).collect(request(old), context)
            assert (await records(sessions, old, "broker_option_activity_page"))[0]["state"] == "RAW"
            current = target_of(await context.establish(selection))
            result = await RunnerOptionActivityBackfill(journal).collect(request(current), context)
            assert result.pages_indexed == 1 and len(calls) == 1 and current.expected_generation != old.expected_generation
    asyncio.run(scenario())


@pytest.mark.parametrize("column,value", [("raw_payload", b"[]"), ("cursor_in", "forged"), ("page_number", 3)])
def test_retained_page_tampering_is_rejected_before_cursor_advances_or_network_retries(monkeypatch, column, value):
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            _, _, calls = await connect(context, journal, selection, {None: page("a")})
            collector = RunnerOptionActivityBackfill(journal)
            original = collector._index
            async def fail(*args): raise RuntimeError("fixture process death after native receive")
            monkeypatch.setattr(collector, "_index", fail)
            with pytest.raises(RuntimeError): await collector.collect(request(target), context)
            async with sessions() as session:
                await session.execute(f"UPDATE broker_option_activity_page SET {column}=:value WHERE account_key=:key", {"key": account_key(target), "value": value})
            # Directly reattempt the retained receipt for metadata tampering:
            # changed cursor/number no longer matches the fair lookup query.
            stored = (await records(sessions, target, "broker_option_activity_page"))[0]
            key = (await records(sessions, target, "broker_option_activity_scan"))[0]["scan_key"]
            with pytest.raises(OptionDomainError, match="CONFLICT"):
                await original(target, key, stored, context.active_adapter())
            assert len(calls) == 1 and (await journal.page(query(target))).head_sequence == 3
    asyncio.run(scenario())


def test_scan_identity_query_cannot_change_and_new_overlapping_scan_reads_late_activities():
    async def scenario():
        async with database() as (journal, target, sessions, context, selection):
            pages = {None: b"[]"}
            _, _, calls = await connect(context, journal, selection, pages)
            collector = RunnerOptionActivityBackfill(journal)
            assert (await collector.collect(request(target), context)).pagination_exhausted
            changed = request(target).model_copy(update={"range_start": "2026-10-02T00:00:00Z"})
            with pytest.raises(OptionDomainError, match="ACTIVITY_SCAN_CONFLICT"): await collector.collect(changed, context)
            pages[None] = page("late-created::assignment")
            result = await collector.collect(request(target, scan="later-overlap"), context)
            assert result.records_indexed == 1 and not result.pagination_exhausted and len(calls) == 2
            assert len(await records(sessions, target, "broker_option_activity_scan")) == 2
    asyncio.run(scenario())


def test_http_auth_closed_input_future_window_and_unconfigured_storage_prevent_broker_io():
    async def scenario():
        async with database() as (journal, target, _, context, selection):
            _, _, calls = await connect(context, journal, selection, {None: b"[]"})
            async with runner_http(journal, context) as (_, http, app):
                wire = request(target).model_dump(mode="json")
                route = "/broker/options/v1/activities/backfill"
                assert (await http.post(route, json=wire)).status_code == 401
                from tests.broker_runner.test_options_journal_mariadb import TOKENS
                assert (await http.post(route, json=wire, headers={"Authorization": "Bearer " + TOKENS["market"]})).status_code == 403
                headers = {"Authorization": "Bearer " + TOKENS["account"]}
                assert (await http.post(route, json=wire, headers=headers)).status_code == 503
                app.state.option_activity_backfill = RunnerOptionActivityBackfill(journal)
                for changed in ({**wire, "cursor": "skip-page"}, {**wire, "page_budget": 11}, {**wire, "page_budget": True},
                                {**wire, "range_start": "2026-01-01T00:00:00Z"}, {**wire, "context": {}}):
                    assert (await http.post(route, json=changed, headers=headers)).status_code == 422
                future = {**wire, "range_start": "2999-10-01T00:00:00Z", "range_end": "2999-10-02T00:00:00Z"}
                assert (await http.post(route, json=future, headers=headers)).status_code == 422
                assert not calls
    asyncio.run(scenario())
