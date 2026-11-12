import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import httpx
import pytest

from ati_shared_sdk.common.options.account_evidence import OrdersOwnershipEvidence, account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.orders.options_ownership_evidence import OptionOwnershipService
from tests.orders.test_options_leases_api import TARGET, TOKENS
from tests.orders.test_options_ownership_mariadb import app


PATH = "/internal/options/v1/ownership"
QUERY = {**TARGET.model_dump(mode="json"), "execution_target": account_key(TARGET)}
EVIDENCE = OrdersOwnershipEvidence(execution_target=TARGET, checkpoint="fixture", as_of="2026-10-05T14:00:00Z",
    complete=True, lots=[], allocated_lifecycle_refs=[], unresolved_order_refs=[])


def service():
    repo = SimpleNamespace(delivery_cursor=AsyncMock(return_value=0), snapshot=AsyncMock(return_value=EVIDENCE))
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
        source.repository.snapshot.assert_awaited_once_with(TARGET, observed_runner_head=0,
            protection_query=query, research=True)
        source.repository.snapshot.reset_mock()
        source.runner.option_journal_events.return_value = JournalPage(
            context=TARGET.model_copy(update={'expected_generation': 9}),
            after_sequence=0, head_sequence=0, next_sequence=0, has_more=False, events=[])
        await source.research_snapshot(query)
        source.repository.snapshot.assert_awaited_once_with(TARGET,
            observed_runner_head=None, protection_query=query, research=True)
    asyncio.run(scenario())
