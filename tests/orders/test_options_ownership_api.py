import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import httpx
import pytest

from ati_shared_sdk.common.options.account_evidence import OrdersOwnershipEvidence, account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from ati_shared_sdk.common.options.research_evidence import RESEARCH_GROUP_HISTORY_MEDIA_TYPE
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.orders.options_ownership_evidence import OptionOwnershipService
from tests.orders.test_options_leases_api import TARGET, TOKENS
from tests.orders.test_options_ownership_mariadb import app


PATH = "/internal/options/v1/ownership"
QUERY = {**TARGET.model_dump(mode="json"), "execution_target": account_key(TARGET)}
EVIDENCE = OrdersOwnershipEvidence(execution_target=TARGET, checkpoint="fixture", as_of="2026-10-05T14:00:00Z",
    complete=True, lots=[], allocated_lifecycle_refs=[], unresolved_order_refs=[])


def service():
    async def snapshot(*_, research_head_task=None, **__):
        if research_head_task is not None:
            await research_head_task
        return EVIDENCE

    repo = SimpleNamespace(delivery_cursor=AsyncMock(return_value=0), snapshot=AsyncMock(side_effect=snapshot))
    guard = SimpleNamespace(guard=AsyncMock())
    runner = SimpleNamespace(option_journal_events=AsyncMock(return_value=JournalPage(context=TARGET,
        after_sequence=0, head_sequence=0, next_sequence=0, has_more=False, events=[])))
    return OptionOwnershipService(repo, guard, runner)


def test_only_account_service_can_query_ownership_even_with_caller_role_headers():
    async def scenario():
        source = service()
        application = app(source)
        application.state.options_service_auth = OptionServiceAuth(TOKENS)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://orders") as http:
            for role in (None, "risk", "options", "orders", "market", "account"):
                headers = {"X-Service": "account"}
                if role: headers["Authorization"] = "Bearer " + TOKENS[role]
                result = await http.get(PATH, params=QUERY, headers=headers)
                assert result.status_code == (200 if role == "account" else 401 if role is None else 403)
            assert source.repository.snapshot.await_count == 1
            source.guard.guard.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["missing", "unknown", "duplicate", "hash", "generation", "float", "body", "post"])
def test_closed_query_cannot_inject_ownership_or_select_defaults(case):
    async def scenario():
        source = service()
        query = dict(QUERY)
        if case == "missing": query.pop("account_id")
        if case == "unknown": query["complete"] = "true"
        if case == "hash": query["execution_target"] = "0" * 64
        if case == "generation": query["expected_generation"] = str(2**53)
        if case == "float": query["expected_generation"] = "1.0"
        if case == "duplicate": query = list(query.items()) + [("account_id", "other")]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app(source)), base_url="http://orders") as http:
            response = await http.request("POST" if case == "post" else "GET", PATH, params=query,
                content=b'{"lots":[]}' if case == "body" else None, headers={"Authorization": "Bearer " + TOKENS["account"]})
            assert response.status_code == (405 if case == "post" else 409 if case == "hash" else 422)
            source.repository.snapshot.assert_not_awaited()
            source.guard.guard.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize("missing", ["auth", "storage"])
def test_unavailable_dependencies_never_create_empty_complete_ownership(missing):
    async def scenario():
        source = service()
        application = app(source)
        if missing == "auth": application.state.options_service_auth = OptionServiceAuth({})
        if missing == "storage": application.state.option_ownership_service = None
        if missing in {"guard", "runner"}: setattr(source, missing, None)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://orders") as http:
            response = await http.get(PATH, params=QUERY, headers={"Authorization": "Bearer " + TOKENS["account"]})
            assert response.status_code == 503
            source.repository.snapshot.assert_not_awaited()
    asyncio.run(scenario())


def test_connection_state_cannot_hide_local_facts_and_wrong_source_scope_is_not_used():
    async def scenario():
        source = service()
        source.guard.guard.side_effect = [None, OptionDomainError("EXECUTION_TARGET_CHANGED", "Changed", status=409)]
        assert await source.option_ownership(TARGET) == EVIDENCE
        source.guard.guard.assert_not_awaited()
        source = service()
        source.runner.option_journal_events.return_value = JournalPage(context=TARGET.model_copy(update={"expected_generation": 9}),
            after_sequence=0, head_sequence=0, next_sequence=0, has_more=False, events=[])
        await source.option_ownership(TARGET)
        source.repository.snapshot.assert_awaited_once_with(TARGET,
            observed_runner_head=None, protection_query=None, research=False)
    asyncio.run(scenario())


def test_live_ownership_uses_the_consumed_boundary_not_a_later_moving_head():
    async def scenario():
        source = service()
        source.repository.snapshot.side_effect = [EVIDENCE.model_copy(update={
            'complete':False,'quality_reasons':['ORDER_EVENTS_UNRESOLVED']}), EVIDENCE]
        source.collector = SimpleNamespace(collect=AsyncMock(side_effect=[
            dict(has_more=True, unresolved_receipts=1, observed_runner_head=102),
            dict(has_more=False, unresolved_receipts=0, observed_runner_head=104)]))
        assert await source.option_ownership(TARGET) == EVIDENCE
        source.runner.option_journal_events.assert_awaited_once()
        assert source.repository.snapshot.await_args_list == [
            call(TARGET,observed_runner_head=0,protection_query=None,research=False),
            call(TARGET,observed_runner_head=104,protection_query=None,research=False)]
        assert source.collector.collect.await_count == 2
    asyncio.run(scenario())


def test_account_reads_report_unresolved_ownership_without_replaying_the_journal():
    async def scenario():
        source = service()
        source.collector = SimpleNamespace(collect=AsyncMock(side_effect=AssertionError('Replay cannot run in the read path')))
        incomplete = EVIDENCE.model_copy(update={'complete':False,'quality_reasons':['ORDER_EVENTS_UNRESOLVED']})
        async def snapshot(*_, research_head_task, **__):
            assert await research_head_task == 0
            return incomplete

        source.repository.snapshot.side_effect = snapshot
        assert await source.account_snapshot(TARGET) == incomplete
        source.collector.collect.assert_not_awaited()
        assert source.repository.snapshot.await_args.kwargs['account_read'] is True
    asyncio.run(scenario())


def test_research_reads_retained_journal_without_the_current_execution_connection():
    async def scenario():
        source = service()
        source.guard.guard.side_effect = OptionDomainError('EXECUTION_TARGET_CHANGED', 'Reconnected', status=409)
        source.collector = SimpleNamespace(collect=AsyncMock())
        query = ProtectionOrdersQuery(context=TARGET, protection_session_id='protection',
            basket_id='basket', round_id='round', plan_hash='a' * 64)
        assert await source.research_snapshot(query) == EVIDENCE
        source.guard.guard.assert_not_awaited()
        source.collector.collect.assert_not_awaited()
        head = source.repository.snapshot.await_args.kwargs['research_head_task']
        assert head.result() == 0
        source.repository.snapshot.assert_awaited_once_with(TARGET, observed_runner_head=None,
            protection_query=query, research=True, include_group_history=False, research_head_task=head)
        source.repository.snapshot.reset_mock()
        source.runner.option_journal_events.return_value = JournalPage(
            context=TARGET.model_copy(update={'expected_generation': 9}),
            after_sequence=0, head_sequence=0, next_sequence=0, has_more=False, events=[])
        await source.research_snapshot(query)
        head = source.repository.snapshot.await_args.kwargs['research_head_task']
        assert head.result() is None
        source.repository.snapshot.assert_awaited_once_with(TARGET,
            observed_runner_head=None, protection_query=query, research=True, include_group_history=False, research_head_task=head)
    asyncio.run(scenario())


def test_research_group_history_is_opt_in_on_the_existing_read_scope():
    async def scenario():
        source = service()
        application = app(source)
        application.state.options_service_auth = OptionServiceAuth(TOKENS)
        query = ProtectionOrdersQuery(context=TARGET, protection_session_id='protection',
            basket_id='basket', round_id='round', plan_hash='a' * 64)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://orders") as http:
            path = "/internal/options/v1/order-groups/research-snapshot"
            for role, accept in (('options', 'application/json'),
                                 ('options', RESEARCH_GROUP_HISTORY_MEDIA_TYPE), ('risk', 'application/json')):
                response = await http.post(path, json=query.model_dump(mode='json'),
                    headers={'Authorization':'Bearer ' + TOKENS[role], 'Accept':accept})
                assert response.status_code == 200
        calls = source.repository.snapshot.await_args_list
        assert len(calls) == 3
        for requested, invocation in zip((False, True, False), calls, strict=True):
            head = invocation.kwargs['research_head_task']
            assert head.result() == 0
            assert invocation == call(TARGET, observed_runner_head=None, protection_query=query, research=True,
                include_group_history=requested, research_head_task=head)
    asyncio.run(scenario())


def test_group_history_uses_only_applied_native_status_or_the_exact_local_receipt(monkeypatch):
    import json
    import sqlite3
    from datetime import datetime
    from src.orders import options_ownership_evidence

    query = ProtectionOrdersQuery(context=TARGET, protection_session_id='protection',
        basket_id='basket', round_id='round', plan_hash='a' * 64)
    with sqlite3.connect(':memory:') as database:
        database.row_factory = sqlite3.Row
        def json_value(value, path):
            item = json.loads(value) if value is not None else None
            for key in path.split('.')[1:]:
                item = item.get(key) if isinstance(item, dict) else None
            return item
        database.create_function('JSON_VALUE', 2, json_value)
        database.create_function('JSON_QUERY', 2, lambda value, path:
            json.dumps(item) if (item := json_value(value, path)) is not None else None)
        database.executescript("""
            CREATE TABLE option_order_group (group_id, created_at, account_key, round_id, basket_id, session_id,
                plan_hash, admission_phase, status, payload_hash);
            CREATE TABLE option_order_status_fact (receipt_id, group_id, status, effective_at);
            CREATE TABLE option_order_raw_inbox (receipt_id, processing_state);
            CREATE TABLE option_cancel_command (account_key, group_id, phase, receipt_payload, receipt_hash, command_hash,
                accepted_receipt);
            CREATE TABLE option_order_outbox (account_key, group_id, resource_version, event_kind, payload);
            INSERT INTO option_order_raw_inbox VALUES ('first','APPLIED'), ('unapplied','PENDING'), ('working','APPLIED');
            INSERT INTO option_order_status_fact VALUES ('first','native','FILLED','2026-12-01T16:00:20'),
                ('unapplied','native','CANCELED','2026-12-01T16:00:30'),
                ('working','pending','ACKNOWLEDGED','2026-12-01T16:00:30');
        """)
        key = account_key(TARGET)
        for gid, phase, status, scope in [('native','AUTHORIZED','FILLED','protection'),
                ('unsent','ABORTED','CANCELED','protection'), ('pending','AUTHORIZED','ACKNOWLEDGED','protection'),
                ('other','AUTHORIZED','FILLED','another-protection')]:
            database.execute("INSERT INTO option_order_group VALUES (?,?,?,?,?,?,?,?,?,?)",
                (gid,'2026-12-01T16:00:00',key,'round','basket',scope,'a'*64,phase,status,'command-hash'))
        receipt = dict(kind='NOT_SENT', canceled_at='2026-12-01T16:00:12Z', request={'reason':'ENTRY_SESSION_CLOSED'},
                       original={'payload_hash':'command-hash','order_group':{'order_group_id':'unsent'}})
        database.execute("INSERT INTO option_cancel_command VALUES (?,?,?,?,?,?,?)",
            (key,'unsent','ACKNOWLEDGED',json.dumps(receipt),'receipt-hash','receipt-hash','{"resource_version":3}'))
        checked = {'reason':'SESSION_CLOSED','checked_at':'2026-12-01T16:00:11Z'}
        for version, proof in [(2,'receipt-hash'), (3,'unrelated'), (3,'receipt-hash')]:
            database.execute("INSERT INTO option_order_outbox VALUES (?,?,?,?,?)",
                (key,'unsent',version,'CANCELED_NOT_SENT',
                 json.dumps(dict(proof_hash=proof, entry_preflight=checked if proof=='receipt-hash' else {}))))

        async def rows(_, sql, params):
            values = [dict(record) for record in database.execute(sql, params)]
            for value in values:
                for clock in ('created_at', 'terminal_at'):
                    if value[clock] is not None:
                        value[clock] = datetime.fromisoformat(value[clock])
            return values

        monkeypatch.setattr(options_ownership_evidence, 'rows', rows)
        result = asyncio.run(options_ownership_evidence.research_group_history(None, query))
    assert [(row['group_id'],row['created_at'],row['terminal_at'],row['unsent_reason']) for row in result] == [
        ('native','2026-12-01T16:00:00Z','2026-12-01T16:00:20Z',None),
        ('pending','2026-12-01T16:00:00Z',None,None),
        ('unsent','2026-12-01T16:00:00Z','2026-12-01T16:00:12Z','ENTRY_SESSION_CLOSED'),
    ]
    assert 'entry_preflight' not in result[0] and 'entry_preflight' not in result[1]
    assert result[2]['entry_preflight'] == checked
