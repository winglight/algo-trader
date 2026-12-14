"""Real MariaDB writer fences; no broker connection or submission occurs."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import os
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim, WriterLeaseRenew
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.orders.options_leases import OptionWriterLeaseRepository
from src.orders.options_lease_service import OptionWriterLeaseService
from src.orders.options_store import lock_account, row
from src.orders.routes.options_leases import router

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


@asynccontextmanager
async def database():
    url = os.getenv("ATI_OPTIONS_TEST_DB_URL")
    if not url:
        pytest.skip("Explicit isolated MariaDB URL required")
    assert urlparse(url).path.lstrip("/").startswith("ati_options_test")
    engine = create_async_engine(DatabaseSettings(url))
    sessions = engine.session_factory()
    targets = [ExecutionTarget(account_id="test-" + str(uuid4()), broker="ALPACA", environment="PAPER",
        profile_id="profile", expected_generation=1) for _ in range(2)]
    sql = (ROOT / "data/algo_trader.sql").read_text()
    block = sql.split("-- ATI_OPTIONS_V9_WRITER_LEASES_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_WRITER_LEASES_END", 1)[0]
    block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
    installed = False
    try:
        async with sessions() as session:
            await session.execute(re.search(r"CREATE TABLE IF NOT EXISTS option_order_account \([\s\S]*?\n\) ENGINE=InnoDB;", sql).group())
            for statement in block.split(";"):
                if statement.strip():
                    await session.execute(statement)
        installed = True
        yield OptionWriterLeaseRepository(sessions), sessions, targets, "session-" + str(uuid4())
    finally:
        try:
            if installed:
                async with sessions() as session:
                    for target in targets:
                        for table in ("option_writer_command", "option_writer_outbox", "option_writer_lease", "option_order_account"):
                            await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": account_key(target)})
        finally:
            await engine.dispose()


def claim(target, **overrides):
    return WriterLeaseClaim(**{**dict(context=target, guardian_instance_id="guardian-a", command_id="claim", expected_epoch=None), **overrides})


def renew(target, **overrides):
    return WriterLeaseRenew(**{**dict(context=target, guardian_instance_id="guardian-a", command_id="renew", guardian_epoch=1), **overrides})


async def expire(sessions, identity):
    async with sessions() as session:
        await session.execute("UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE session_id=:id", {"id": identity})


async def assert_writer(repo, sessions, target, identity, epoch, owner=None):
    async with sessions() as session:
        await lock_account(session, target)
        return await repo.assert_writer(session, target, identity, epoch, owner=owner)


async def counts(sessions, target):
    async with sessions() as session:
        return [(await row(session, f"SELECT COUNT(*) AS n FROM {table} WHERE account_key=:key", {"key": account_key(target)}))["n"]
                for table in ("option_writer_lease", "option_writer_command", "option_writer_outbox")]


def test_concurrent_retries_persist_one_lease_one_command_and_one_event_with_db_clock():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            results = await asyncio.gather(*(repo.claim(identity, claim(targets[0])) for _ in range(8)))
            assert all(value == results[0] for value in results)
            assert await counts(sessions, targets[0]) == [1, 1, 1]
            async with sessions() as session:
                state = await row(session, "SELECT * FROM option_writer_lease WHERE session_id=:id", {"id": identity})
            assert state["expires_at"] - state["updated_at"] == timedelta(seconds=15)
            restarted = OptionWriterLeaseRepository(sessions)
            assert await restarted.get(targets[0], identity) == results[0]
            assert await restarted.claim(identity, claim(targets[0])) == results[0]
            assert await assert_writer(restarted, sessions, targets[0], identity, 1, "guardian-a") == results[0]
    asyncio.run(scenario())


def test_competing_guardians_get_one_owner_without_extending_the_deadline_on_claim():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            requests = [claim(targets[0], guardian_instance_id=f"guardian-{index}", command_id=f"claim-{index}") for index in range(8)]
            results = await asyncio.gather(*(repo.claim(identity, item) for item in requests), return_exceptions=True)
            good = [result for result in results if not isinstance(result, Exception)]
            assert len(good) == 1
            assert all(result.code == "WRITER_LEASE_BUSY" for result in results if isinstance(result, Exception))
            assert await counts(sessions, targets[0]) == [1, 1, 1]
            again = await repo.claim(identity, claim(targets[0], guardian_instance_id=good[0].guardian_instance_id, command_id="same-owner-again"))
            assert again == good[0]
            assert await counts(sessions, targets[0]) == [1, 2, 1]
    asyncio.run(scenario())


def test_expired_lease_reacquisition_changes_epoch_even_for_the_same_guardian():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            await repo.claim(identity, claim(targets[0]))
            await expire(sessions, identity)
            with pytest.raises(OptionDomainError, match="WRITER_LEASE_EXPIRED"):
                await repo.renew(identity, renew(targets[0]))
            with pytest.raises(OptionDomainError, match="WRITER_LEASE_EXPIRED"):
                await assert_writer(repo, sessions, targets[0], identity, 1)
            next_lease = await repo.claim(identity, claim(targets[0], command_id="reacquire", expected_epoch=1))
            assert next_lease.guardian_epoch == 2 and next_lease.resource_version == 2
            with pytest.raises(OptionDomainError, match="WRITER_FENCED"):
                await repo.renew(identity, renew(targets[0], command_id="old-heartbeat"))
            with pytest.raises(OptionDomainError, match="WRITER_FENCED"):
                await assert_writer(repo, sessions, targets[0], identity, 1)
            await assert_writer(repo, sessions, targets[0], identity, 2)
    asyncio.run(scenario())


def test_new_owner_takeover_and_delayed_old_receipts_cannot_restore_old_authority():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            original = await repo.claim(identity, claim(targets[0]))
            heartbeat = await repo.renew(identity, renew(targets[0]))
            assert heartbeat.guardian_epoch == 1 and heartbeat.resource_version == 2
            await expire(sessions, identity)
            second = await OptionWriterLeaseRepository(sessions).claim(identity, claim(targets[0], guardian_instance_id="guardian-b", command_id="takeover", expected_epoch=1))
            assert (second.guardian_epoch, second.resource_version) == (2, 3)
            assert await repo.claim(identity, claim(targets[0])) == original
            assert await repo.renew(identity, renew(targets[0])) == heartbeat
            assert await repo.get(targets[0], identity) == second
            assert await counts(sessions, targets[0]) == [1, 3, 3]
            with pytest.raises(OptionDomainError, match="WRITER_FENCED"):
                await assert_writer(repo, sessions, targets[0], identity, 1, "guardian-a")
            with pytest.raises(OptionDomainError, match="WRITER_FENCED"):
                await assert_writer(repo, sessions, targets[0], identity, 2, "guardian-a")
    asyncio.run(scenario())


def test_renewal_is_durable_idempotent_and_does_not_change_epoch():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            notifications = []
            repo.signals = SimpleNamespace(notify=lambda *hint: notifications.append(hint))
            first = await repo.claim(identity, claim(targets[0]))
            results = await asyncio.gather(*(repo.renew(identity, renew(targets[0])) for _ in range(8)))
            assert all(result == results[0] for result in results)
            assert results[0].guardian_epoch == first.guardian_epoch == 1
            assert results[0].resource_version == 2
            assert results[0].expires_at >= first.expires_at
            assert await counts(sessions, targets[0]) == [1, 2, 2]
            assert notifications == [('orders.options.context', account_key(targets[0]))]
    asyncio.run(scenario())


def test_reconnect_preserves_writer_ownership_and_a_different_profile_remains_fenced():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            first = targets[0]
            second = first.model_copy(update={"expected_generation": 2})
            wrong = second.model_copy(update={"profile_id": "different-profile"})
            await repo.claim(identity, claim(first))
            with pytest.raises(OptionDomainError, match="WRITER_CONTEXT_FENCED"):
                await repo.claim(identity, claim(wrong, command_id="different-active-profile"))
            current = await repo.claim(identity, claim(second, command_id="same-account"))
            assert current.guardian_epoch == 1
            await expire(sessions, identity)
            new = await repo.claim(identity, claim(second, command_id="reconnect", expected_epoch=1))
            assert new.guardian_epoch == 2 and new.execution_target == second
            assert await counts(sessions, first) == [1, 3, 2]
            assert (await repo.renew(identity, renew(first, guardian_epoch=2))).guardian_epoch == 2
            assert (await repo.get(first, identity)).guardian_epoch == 2
            await expire(sessions, identity)
            with pytest.raises(OptionDomainError, match="WRITER_CONTEXT_FENCED"):
                await repo.claim(identity, claim(wrong, command_id="same-generation-profile"))
    asyncio.run(scenario())


def test_lease_session_cannot_move_to_another_financial_account():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            original = await repo.claim(identity, claim(targets[0]))
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await repo.claim(identity, claim(targets[1]))
            with pytest.raises(OptionDomainError, match="WRITER_LEASE_NOT_FOUND"):
                await repo.get(targets[1], identity)
            assert await counts(sessions, targets[1]) == [0, 0, 0]
            assert await repo.get(targets[0], identity) == original
    asyncio.run(scenario())


def test_concurrent_accounts_colliding_on_one_session_get_one_owner_and_one_scope_rejection():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            results = await asyncio.gather(*(repo.claim(identity, claim(target)) for target in targets), return_exceptions=True)
            assert sum(not isinstance(value, Exception) for value in results) == 1
            errors = [value for value in results if isinstance(value, Exception)]
            assert len(errors) == 1 and isinstance(errors[0], OptionDomainError)
            assert errors[0].code == "EXECUTION_TARGET_CHANGED"
            assert sorted([await counts(sessions, target) for target in targets]) == [[0, 0, 0], [1, 1, 1]]
    asyncio.run(scenario())


def test_versions_never_overflow_and_failed_takeover_keeps_the_original_owner():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            await repo.claim(identity, claim(targets[0]))
            async with sessions() as session:
                await session.execute("""UPDATE option_writer_lease SET epoch=9007199254740991,
                    expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE session_id=:id""", {"id": identity})
            with pytest.raises(OptionDomainError, match="WRITER_VERSION_EXHAUSTED"):
                await repo.claim(identity, claim(targets[0], guardian_instance_id="guardian-b", command_id="overflow"))
            persisted = await repo.get(targets[0], identity)
            assert persisted.guardian_epoch == 2**53 - 1 and persisted.guardian_instance_id == "guardian-a"
            assert await counts(sessions, targets[0]) == [1, 1, 1]
    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", ["session", "operation", "owner", "expected_epoch", "context"])
def test_command_id_is_bound_to_its_entire_request_and_operation(conflict):
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            await repo.claim(identity, claim(targets[0]))
            request = claim(targets[0])
            method = repo.claim
            if conflict == "session": identity += "-other"
            if conflict == "operation": method, request = repo.renew, renew(targets[0], command_id="claim")
            if conflict == "owner": request = claim(targets[0], guardian_instance_id="different")
            if conflict == "expected_epoch": request = claim(targets[0], expected_epoch=1)
            if conflict == "context": request = claim(ExecutionTarget.model_validate({**targets[0].model_dump(), "expected_generation": 2}))
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await method(identity, request)
            assert await counts(sessions, targets[0]) == [1, 1, 1]
    asyncio.run(scenario())


def test_initial_and_takeover_compare_and_swap_reject_stale_epochs():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            with pytest.raises(OptionDomainError, match="WRITER_EPOCH_CONFLICT"):
                await repo.claim(identity, claim(targets[0], expected_epoch=7))
            assert await counts(sessions, targets[0]) == [0, 0, 0]
            await repo.claim(identity, claim(targets[0], expected_epoch=0))
            await expire(sessions, identity)
            with pytest.raises(OptionDomainError, match="WRITER_EPOCH_CONFLICT"):
                await repo.claim(identity, claim(targets[0], expected_epoch=0, command_id="stale"))
    asyncio.run(scenario())


def test_outbox_failure_rolls_back_first_claim_and_existing_renewal():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            async def fail(*args): raise RuntimeError("fixture outbox unavailable")
            failing = OptionWriterLeaseRepository(sessions)
            failing._event = fail
            with pytest.raises(RuntimeError, match="outbox"):
                await failing.claim(identity, claim(targets[0]))
            assert await counts(sessions, targets[0]) == [0, 0, 0]
            original = await repo.claim(identity, claim(targets[0]))
            with pytest.raises(RuntimeError, match="outbox"):
                await failing.renew(identity, renew(targets[0]))
            assert await repo.get(targets[0], identity) == original
            assert await counts(sessions, targets[0]) == [1, 1, 1]
    asyncio.run(scenario())


def test_expiry_is_checked_after_waiting_for_transaction_lock():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            await repo.claim(identity, claim(targets[0]))
            async with sessions() as session:
                await lock_account(session, targets[0])
                pending = asyncio.create_task(repo.renew(identity, renew(targets[0])))
                await asyncio.sleep(0.05)
                assert not pending.done()
                await session.execute("UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE session_id=:id", {"id": identity})
            with pytest.raises(OptionDomainError, match="WRITER_LEASE_EXPIRED"):
                await pending
    asyncio.run(scenario())


def test_live_group_transaction_fence_holds_off_concurrent_takeover():
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            await repo.claim(identity, claim(targets[0]))
            async with sessions() as session:
                await lock_account(session, targets[0])
                await repo.assert_writer(session, targets[0], identity, 1)
                pending = asyncio.create_task(repo.claim(identity, claim(targets[0], guardian_instance_id="guardian-b", command_id="takeover")))
                await asyncio.sleep(0.05)
                assert not pending.done()
                # Model expiration as the first writer's mutation commits.
                await session.execute("UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE session_id=:id", {"id": identity})
            result = await pending
            assert result.guardian_epoch == 2
    asyncio.run(scenario())


def test_http_client_and_restarted_repository_share_the_same_writer_authority():
    class Guard:
        def __init__(self, target): self.target, self.calls = target, 0
        async def guard(self, target):
            self.calls += 1
            if target != self.target: raise OptionDomainError("CONNECTION_FENCED", "Fixture connection changed.", status=409)
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            guard = Guard(targets[0])
            app = FastAPI()
            app.add_exception_handler(OptionDomainError, option_error_response)
            app.state.options_service_auth = OptionServiceAuth({"risk": "r" * 32, "options": "o" * 32})
            app.state.option_writer_service = OptionWriterLeaseService(repo, guard)
            app.include_router(router)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as http:
                client = OptionOrdersClient("http://orders", service_token="r" * 32, client=http)
                receipt = await client.claim_writer(identity, claim(targets[0]))
                assert receipt.guardian_epoch == 1
                app.state.option_writer_service = OptionWriterLeaseService(OptionWriterLeaseRepository(sessions), guard)
                assert await client.claim_writer(identity, claim(targets[0])) == receipt
                updated = await client.renew_writer(identity, renew(targets[0]))
                assert updated.resource_version == 2
                assert await client.writer_lease(identity, targets[0]) == updated
                assert guard.calls == 4
                guard.target = None
                offline = await client.renew_writer(identity, renew(targets[0], command_id="offline-renew"))
                assert offline.guardian_epoch == receipt.guardian_epoch and offline.resource_version == 3
                await expire(sessions, identity)
                recovered = await client.claim_writer(identity, claim(targets[0], command_id="offline-reclaim",
                    guardian_instance_id="replacement", expected_epoch=offline.guardian_epoch))
                assert recovered.guardian_epoch == offline.guardian_epoch + 1
                with pytest.raises(OptionDomainError, match="WRITER_FENCED"):
                    await client.renew_writer(identity, renew(targets[0], command_id="old-owner"))
                assert guard.calls == 4
                with pytest.raises(OptionDomainError, match="CONNECTION_FENCED"):
                    await client.claim_writer(identity, claim(targets[0], command_id="unverified-bootstrap"))
                assert await counts(sessions, targets[0]) == [1, 4, 4]
    asyncio.run(scenario())


def test_orders_application_lifecycle_uses_existing_database_and_closes_its_scoped_client(monkeypatch):
    import json
    from src.orders import application
    from src.orders.config import OrdersServiceSettings
    from src.orders.resources import OrdersServiceResources
    from src.orders.exposure_providers import ConfiguredCashPolicies, RunnerCashInstruments
    from src.orders.cash_callback_settlement import CashCallbackSettlement
    monkeypatch.setenv("ORDERS_AUTO_CONFIGURE_BROKER_RUNNER", "false")
    monkeypatch.setattr(application, "_auto_configure_redis_manager", lambda *args: None)
    monkeypatch.setattr(application, "build_audit_reporter_from_env", lambda *args, **kwargs: None)
    async def wait_without_redis(self):
        await asyncio.Future()
    monkeypatch.setattr(CashCallbackSettlement, 'run', wait_without_redis)
    broker = SimpleNamespace(close=AsyncMock(),
        current_option_context=AsyncMock(side_effect=OptionDomainError("OPTION_CONTEXT_REQUIRED", "No test account selected")))
    guard = SimpleNamespace(guard_option_context=AsyncMock(), current_option_context=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(application, "_build_broker_runner_client_factory", lambda *args, **kwargs: iter((broker, guard)).__next__)
    old_service = SimpleNamespace(startup=AsyncMock(), shutdown=AsyncMock(),
        backfill_missing_trade_attributions=AsyncMock(return_value=0),
        _publish_cached_spec_daily_metrics=AsyncMock(), _channel=lambda channel: channel)
    assembled = {}
    def execution_service(*args, **kwargs):
        assembled.update(kwargs)
        old_service._exposure_admission = kwargs["exposure_admission"]
        old_service._guarded_runner_client = kwargs["guarded_runner_client"]
        old_service._repository = args[0]
        old_service._change_signals = kwargs["change_signals"]
        return old_service
    monkeypatch.setattr(application, "OrderExecutionService", execution_service)
    async def scenario():
        async with database() as (repo, sessions, targets, identity):
            target = targets[0]
            guard.current_option_context.return_value = target
            monkeypatch.setenv("ORDERS_CASH_ADMISSION_POLICIES", json.dumps([dict(broker=target.broker,
                environment=target.environment, account_id=target.account_id, symbol="SPY", policy_id="cash-policy", revision=1,
                fees=dict(policy_id="fee-v1", source_ref="configured-test-bound", instrument_id="ALPACA:synthetic-SPY-asset",
                    currency="USD", max_quantity="100", max_notional_cash="10000", opening_fee_cash="1", closing_fee_cash="1",
                    as_of="2026-10-01T00:00:00Z", expires_at="2026-10-09T00:00:00Z"))]))
            legacy = SimpleNamespace(session_factory=sessions, **{name: AsyncMock() for name in (
                "ensure_sim_persistence_columns", "ensure_broker_neutral_columns", "ensure_trade_attribution_columns",
                "ensure_option_contract_columns", "validate_adapter_schema")})
            resources = OrdersServiceResources(repository=legacy, trade_log_repository=SimpleNamespace(),
                options_service_tokens={"risk": "r" * 32, "orders": "o" * 32})
            app = application.create_app(OrdersServiceSettings(service_registry_enabled=False), resources)
            assert app.state.option_writer_service is None
            async with app.router.lifespan_context(app):
                admission = assembled["exposure_admission"]
                assert admission.repository is app.state.exposure_dispatch_repository
                assert app.state.cash_callback_settlement.admission is admission
                assert app.state.cash_callback_settlement.runner is broker
                cash_task = next(task for task in asyncio.all_tasks() if task.get_name() == "orders.cash-callback-settlement")
                assert not cash_task.done()
                assert isinstance(admission.planner.policies, ConfiguredCashPolicies)
                assert isinstance(admission.planner.instruments, RunnerCashInstruments)
                assert admission.planner.instruments.runner is broker
                assert admission.risk._token == "o" * 32
                assert app.state.option_writer_service.repository.sessions is sessions
                assert app.state.option_journal_collector.sessions is sessions
                assert app.state.option_journal_collector.client is broker
                assert not hasattr(app.state.option_journal_collector, 'account_fees')
                assert app.state.option_ownership_service.repository.sessions is sessions
                assert app.state.option_ownership_service.runner is broker
                assert app.state.option_lifecycle_service.ownership is app.state.option_ownership_service
                assert app.state.option_terminal_service.ownership is app.state.option_ownership_service
                guard.guard_option_context.assert_not_awaited()
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as http:
                    client = OptionOrdersClient("http://orders", service_token="r" * 32, client=http)
                    receipt = await client.claim_writer(identity, claim(targets[0]))
                    assert receipt == await repo.get(targets[0], identity)
                assert guard.current_option_context.await_count == 2
                guard.guard_option_context.assert_not_awaited()
            broker.close.assert_awaited_once()
            guard.close.assert_awaited_once()
            assert app.state.option_journal_collector is None
            assert app.state.option_ownership_service is None
            old_service.shutdown.assert_awaited_once()
            assert cash_task.cancelled() and app.state.cash_callback_settlement is None
    asyncio.run(scenario())


def test_installer_has_identical_writer_lease_schema():
    def block(path):
        return path.read_text().split("-- ATI_OPTIONS_V9_WRITER_LEASES_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_WRITER_LEASES_END", 1)[0]
    assert block(ROOT / "data/algo_trader.sql") == block(ROOT.parent / "algo-trader-ib/algo_trader.sql")
