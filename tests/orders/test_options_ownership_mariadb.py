"""Orders ownership authority with real MariaDB and explicit synthetic broker input."""

import asyncio
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.order_events import native_order_reference
from ati_shared_sdk.common.options.order_identity import OrderIdentityQuery
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.orders.options_inbox import OptionEventInbox
from src.orders.options_ownership_evidence import OptionOwnershipRepository, OptionOwnershipService
from src.orders.options_store import lock_account, row
from src.orders.routes.options_ownership import router
from src.orders.routes.options_protection import router as protection_router
from src.orders.routes.system import router as system_router
from tests.orders.test_options_groups_mariadb import close, closing, database, inputs, lots, prepare, record
from tests.orders.test_options_inbox_mariadb import apply, correlation, execution, staged


pytestmark = pytest.mark.integration


def make_service(sessions, target):
    async def journal(query):
        assert query.context == target and query.limit == 1
        return JournalPage(context=target, after_sequence=query.after_sequence, head_sequence=query.after_sequence,
            next_sequence=query.after_sequence, has_more=False, events=[])
    guard = SimpleNamespace(guard=AsyncMock())
    runner = SimpleNamespace(option_journal_events=AsyncMock(side_effect=journal))
    return OptionOwnershipService(OptionOwnershipRepository(sessions), guard, runner)


def app(service):
    result = FastAPI()
    result.add_exception_handler(OptionDomainError, option_error_response)
    result.state.options_service_auth = OptionServiceAuth({"account": "a" * 32, "options": "o" * 32})
    result.state.option_ownership_service = service
    result.include_router(router)
    result.include_router(protection_router)
    result.include_router(system_router)
    return result


async def native_link(inbox, target, command, native="17", namespace="fixture-session", leg_id=None):
    return await apply(inbox, target, dict(kind="LINK", correlation=correlation(target, command, native=native, namespace=namespace), leg_id=leg_id))


def test_real_http_snapshot_uses_exact_current_lots_after_partial_close_bust_and_restart():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            for index in (0, 1): await record(groups, fills, target, command, leg_index=index)
            inbox = OptionEventInbox(sessions)
            await native_link(inbox, target, command)
            close_command, permit = closing(command, target)
            await close(groups, spec, close_command, permit)
            await record(groups, fills, target, close_command, quantity=1)
            before = await lots(sessions, target)
            service = make_service(sessions, target)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app(service)), base_url="http://orders") as http:
                client = OptionOrdersClient("http://orders", service_token="a" * 32, client=http)
                result = await client.option_ownership(target)
                assert result.complete and sorted(lot.signed_remaining_contracts for lot in result.lots) == [-2, 1]
                assert result.owned_order_refs == [native_order_reference(target, "fixture-session", "17")]
                assert result.allocated_lifecycle_refs == []
                assert utc_datetime(result.as_of) <= datetime.now(timezone.utc)
                assert all(lot.source_ref.startswith("opt:") for lot in result.lots)
            assert await lots(sessions, target) == before  # Query never repairs or consumes reservations.
            service.guard.guard.assert_not_awaited()
            await record(groups, fills, target, close_command, revision=2, quantity=1, bust=True)
            updated = await OptionOwnershipRepository(sessions).snapshot(target, observed_runner_head=0)
            assert sorted(lot.signed_remaining_contracts for lot in updated.lots) == [-2, 2]
            assert updated.checkpoint != result.checkpoint
            changed = target.model_copy(update={"profile_id": "reconnected", "expected_generation": 9})
            restored = await OptionOwnershipRepository(sessions).snapshot(changed, observed_runner_head=0)
            assert restored.lots == updated.lots and restored.owned_order_refs == updated.owned_order_refs
            assert restored.execution_target == changed
    asyncio.run(scenario())


def test_health_returns_while_the_same_service_validates_its_retained_journal(monkeypatch):
    from src.orders import options_ownership

    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            started, resume = asyncio.Event(), Event()
            loop = asyncio.get_running_loop()
            original = options_ownership._group_terms

            def slow_validation(states):
                loop.call_soon_threadsafe(started.set)
                assert resume.wait(2), 'Journal validation blocked the serving event loop.'
                return original(states)

            monkeypatch.setattr(options_ownership, '_group_terms', slow_validation)
            service = make_service(sessions, target)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app(service)), base_url='http://orders') as client:
                snapshot = asyncio.create_task(service.repository.snapshot(target, observed_runner_head=0))
                try:
                    await asyncio.wait_for(started.wait(), 1)
                    health = await asyncio.wait_for(client.get('/healthz'), .5)
                    assert health.status_code == 200 and health.json()['status'] == 'ok'
                    assert not snapshot.done()
                finally:
                    resume.set()
                    result = await snapshot
                assert result.complete

    asyncio.run(scenario())


def test_unreceived_unprocessed_quarantined_and_unknown_orders_all_block_completeness():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            repository = OptionOwnershipRepository(sessions)
            assert "BROKER_JOURNAL_LAG" in (await repository.snapshot(target, observed_runner_head=1)).quality_reasons
            unavailable = await repository.snapshot(target, observed_runner_head=None)
            assert not unavailable.complete
            assert 'BROKER_JOURNAL_UNAVAILABLE' in unavailable.quality_reasons
            inbox = OptionEventInbox(sessions)
            raw = await inbox.receive(target, source="fixture", raw_payload=b'{}')
            value = await repository.snapshot(target, observed_runner_head=0)
            assert not value.complete and raw["receipt_id"] in value.unresolved_order_refs
            pending_id = await staged(inbox, target, execution(target, command, correlation=correlation(native="unknown", namespace="unknown")))
            assert (await inbox.apply(target, pending_id))["processing_state"] == "PENDING"
            conflict = await apply(inbox, target, execution(target, command, side="SELL"))
            assert conflict["processing_state"] == "QUARANTINED"
            value = await repository.snapshot(target, observed_runner_head=0)
            assert set(value.unresolved_order_refs) == {raw["receipt_id"], pending_id, conflict["receipt_id"]}
            for state in ("SENDING", "SUBMISSION_UNKNOWN", "CANCEL_PENDING"):
                async with sessions() as session:
                    await lock_account(session, target)
                    await session.execute("UPDATE option_order_group SET status=:state WHERE group_id=:id", {"state": state, "id": command.order_group.order_group_id})
                value = await repository.snapshot(target, observed_runner_head=0)
                assert not value.complete and command.order_group.order_group_id in value.unresolved_order_refs
                assert "ORDER_STATE_UNRESOLVED" in value.quality_reasons
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["lot-quantity", "lot-owner", "lot-missing", "sequence", "fill-payload", "raw-link", "normalized-link", "link-owner", "plan"])
def test_corrupted_projection_or_evidence_never_returns_fabricated_complete_snapshot(case):
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            await record(groups, fills, target, command)
            await native_link(OptionEventInbox(sessions), target, command)
            repository = OptionOwnershipRepository(sessions)
            assert (await repository.snapshot(target, observed_runner_head=0)).complete
            async with sessions() as session:
                await lock_account(session, target)
                key = {"key": account_key(target)}
                if case == "lot-quantity": await session.execute("UPDATE option_owned_lot SET signed_remaining_contracts=99 WHERE account_key=:key", key)
                if case == "lot-owner": await session.execute("UPDATE option_owned_lot SET basket_id='other' WHERE account_key=:key", key)
                if case == "lot-missing": await session.execute("DELETE FROM option_owned_lot WHERE account_key=:key", key)
                if case == "sequence": await session.execute("UPDATE option_order_account SET ownership_sequence=0 WHERE account_key=:key", key)
                if case == "fill-payload": await session.execute("UPDATE option_execution_identity SET payload_hash=REPEAT('0',64) WHERE account_key=:key", key)
                if case == "raw-link": await session.execute("UPDATE option_order_raw_inbox SET raw_payload='tampered' WHERE account_key=:key", key)
                if case == "normalized-link": await session.execute("UPDATE option_order_raw_inbox SET normalized_hash=REPEAT('0',64) WHERE account_key=:key", key)
                if case == "link-owner": await session.execute("UPDATE option_broker_order_link SET client_order_ref='other' WHERE account_key=:key", key)
                if case == "plan": await session.execute("UPDATE option_order_group SET plan_hash=REPEAT('0',64) WHERE account_key=:key", key)
            with pytest.raises(OptionDomainError):
                await OptionOwnershipRepository(sessions).snapshot(target, observed_runner_head=0)
    asyncio.run(scenario())


def test_reused_native_order_ids_keep_exact_session_parent_and_leg_evidence():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            await native_link(inbox, target, command, namespace="sessionA")
            await native_link(inbox, target, command, namespace="sessionB")
            leg = command.order_group.legs[0]
            await apply(inbox, target, dict(kind="BATCH", facts=[dict(kind="LEG_LINK",
                correlation=correlation(target, command, native="18", namespace="sessionA"), contract_id=leg.contract_id)]))
            result = await OptionOwnershipRepository(sessions).snapshot(target, observed_runner_head=0)
            assert set(result.owned_order_refs) == {native_order_reference(target, scope, native) for scope, native in
                [("sessionA", "17"), ("sessionB", "17"), ("sessionA", "18")]}
            assert not any(ref in {"17", "18"} for ref in result.owned_order_refs)
            group = command.order_group
            query = OrderIdentityQuery(context=target, order_group_id=group.order_group_id,
                protection_session_id=group.protection_session_id, basket_id=group.basket_id,
                round_id=group.round_id, plan_hash=group.plan_hash)
            service = make_service(sessions, target)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app(service)), base_url="http://orders") as http:
                client = OptionOrdersClient("http://orders", service_token="o" * 32, client=http)
                identity = await client.order_identity(query)
                assert identity.query == query and len(identity.links) == 3
                assert {link.broker_order_ref for link in identity.links} == set(result.owned_order_refs)
                assert [(link.broker_order_id, link.leg_id) for link in identity.links].count(("17", None)) == 2
                assert any(link.broker_order_id == "18" and link.leg_id == leg.leg_id for link in identity.links)
                assert len({link.broker_session_ref for link in identity.links}) == 2
                assert "sessionA" not in identity.model_dump_json() and "sessionB" not in identity.model_dump_json()
                denied = await http.post("/internal/options/v1/order-groups/identity", json=query.model_dump(mode="json"),
                    headers={"Authorization": "Bearer " + "a" * 32})
                assert denied.status_code == 403
            async with sessions() as session:
                await session.execute("UPDATE option_order_raw_inbox SET raw_payload='tampered' WHERE account_key=:key",
                    {"key": account_key(target)})
            with pytest.raises(OptionDomainError, match="RAW_AUTHORITY_CONFLICT"):
                await OptionOwnershipRepository(sessions).order_identity(query)
            other = target.model_copy(update={"account_id": "another"})
            # A different account has no lot/order ownership despite reused native IDs.
            try:
                empty = await OptionOwnershipRepository(sessions).snapshot(other, observed_runner_head=0)
                assert empty.complete and not empty.owned_order_refs and not empty.lots
            finally:
                async with sessions() as session:
                    await session.execute("DELETE FROM option_order_account WHERE account_key=:key", {"key": account_key(other)})
    asyncio.run(scenario())


def test_oversized_evidence_is_explicitly_rejected_and_waiting_read_observes_committed_financial_change(monkeypatch):
    from src.orders import options_ownership_evidence as module
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            repository = OptionOwnershipRepository(sessions)
            monkeypatch.setattr(module, "MAX_EVIDENCE_ROWS", 0)
            with pytest.raises(OptionDomainError, match="OWNERSHIP_EVIDENCE_LIMIT"):
                await repository.snapshot(target, observed_runner_head=0)
            monkeypatch.setattr(module, "MAX_EVIDENCE_ROWS", 10000)
            # The read must acquire the account lock before any consistent reads.
            async with sessions() as session:
                await lock_account(session, target)
                task = asyncio.create_task(repository.snapshot(target, observed_runner_head=0))
                await asyncio.sleep(0.05)
                assert not task.done()
                await session.execute("UPDATE option_order_group SET status='SUBMISSION_UNKNOWN' WHERE group_id=:id", {"id": command.order_group.order_group_id})
            result = await asyncio.wait_for(task, 5)
            assert "ORDER_STATE_UNRESOLVED" in result.quality_reasons
    asyncio.run(scenario())


def test_opening_bust_after_close_retains_opposite_residual_quantity_and_blocks_completeness():
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = inputs(target)
            await prepare(groups, sessions, spec, command)
            for index in (0, 1): await record(groups, fills, target, command, leg_index=index)
            close_command, permit = closing(command, target)
            await close(groups, spec, close_command, permit)
            for index in (0, 1): await record(groups, fills, target, close_command, leg_index=index)
            flat = await OptionOwnershipRepository(sessions).snapshot(target, observed_runner_head=0)
            assert flat.complete and {lot.signed_remaining_contracts for lot in flat.lots} == {0}
            await record(groups, fills, target, command, revision=2, bust=True)
            residual = await OptionOwnershipRepository(sessions).snapshot(target, observed_runner_head=0)
            assert sorted(lot.signed_remaining_contracts for lot in residual.lots) == [-2, 0]
            assert not residual.complete and "OWNED_LOT_OVERCLOSED" in residual.quality_reasons
    asyncio.run(scenario())
