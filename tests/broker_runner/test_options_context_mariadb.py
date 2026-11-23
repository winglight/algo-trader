"""Real MariaDB fences with explicit synthetic broker/profile evidence."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import httpx
from fastapi import FastAPI

from algo_trader_broker_sdk import AccountSummaryItem, BrokerCapabilities, BrokerConnectionState, dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContextRequest, ReconcileOptionsRequest, OptionReconciliation
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.options_routes import router
from algo_trader_broker_sdk.options_capabilities import OPTIONS_METHODS
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from src.broker_runner.account_security import account_ref_hash
from src.broker_runner.options_context import RunnerOptionContext
from src.broker_runner.options_context_repository import OptionContextRepository, VerifiedOptionConnection

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


@asynccontextmanager
async def database():
    url = os.getenv("ATI_OPTIONS_TEST_DB_URL")
    if not url:
        pytest.skip("Explicit isolated MariaDB test URL required")
    assert urlparse(url).path.lstrip("/").startswith("ati_options_test")
    engine = create_async_engine(DatabaseSettings(url))
    sessions = engine.session_factory()
    native_hash = digest(str(uuid4()))
    installed = False
    schema = (ROOT / "data/algo_trader.sql").read_text()
    sql = (schema.split("CREATE TABLE IF NOT EXISTS broker_account_fund_state", 1)[0]
           + schema.split("-- ATI_OPTIONS_V9_RUNNER_CONTEXT_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_RUNNER_CONTEXT_END", 1)[0])
    sql = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    try:
        async with sessions() as session:
            for statement in sql.split(";"):
                if statement.strip():
                    await session.execute(statement)
        installed = True
        yield OptionContextRepository(sessions), native_hash, sessions
    finally:
        try:
            if installed:
                async with sessions() as session:
                    hashes = [native_hash] + [account_ref_hash(f"options:{broker}:PAPER",
                        ("DU-fixture-" if broker == "IBKR" else "fixture-") + native_hash)
                        for broker in ("ALPACA", "IBKR", "provider-v3")]
                    for value in hashes:
                        await session.execute("DELETE FROM option_broker_connection WHERE account_id IN (SELECT account_id FROM option_broker_account_identity WHERE native_identity_hash=:hash)", {"hash": value})
                        await session.execute("DELETE FROM broker_account_admission_fence WHERE native_identity_hash=:hash", {"hash": value})
                        await session.execute("DELETE FROM option_broker_account_identity WHERE native_identity_hash=:hash", {"hash": value})
        finally:
            await engine.dispose()


def proof(native_hash, **overrides):
    return VerifiedOptionConnection(**{**dict(broker="ALPACA", environment="PAPER", native_identity_hash=native_hash,
        profile_id="profile-a", profile_account_id="legacy-a", profile_revision=1, runner_instance_id="runner-a",
        connection_nonce="socket-a", connected_at="2026-10-01T14:00:00Z"), **overrides})


def test_same_connection_retries_get_one_generation_and_same_financial_identity():
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            evidence = proof(native_hash)
            targets = await asyncio.gather(*(repo.activate(evidence) for _ in range(8)))
            assert len({account_key(target) for target in targets}) == 1
            assert {target.expected_generation for target in targets} == {1}
            restarted = OptionContextRepository(sessions)
            assert await restarted.activate(evidence) == targets[0]
            await restarted.guard(targets[0], evidence.connection_id)
    asyncio.run(scenario())


def test_profile_switch_and_process_restart_preserve_identity_but_fence_old_context():
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            first_proof = proof(native_hash)
            first = await repo.activate(first_proof)
            second_proof = proof(native_hash, profile_id="profile-b", profile_account_id="legacy-b", runner_instance_id="runner-b")
            second = await OptionContextRepository(sessions).activate(second_proof)
            assert first.account_id == second.account_id and second.expected_generation == 2
            assert account_key(first) == account_key(second)
            with pytest.raises(OptionDomainError, match="CONNECTION_FENCED"):
                await repo.guard(first, first_proof.connection_id)
            with pytest.raises(OptionDomainError, match="CONNECTION_FENCED"):
                await repo.activate(first_proof)
            await repo.invalidate(first_proof.connection_id)  # late old shutdown cannot retire the replacement
            await repo.guard(second, second_proof.connection_id)
            await repo.invalidate(second_proof.connection_id)
            with pytest.raises(OptionDomainError):
                await repo.guard(second, second_proof.connection_id)
            with pytest.raises(OptionDomainError, match="CONNECTION_FENCED"):
                await repo.activate(second_proof)
            third = await repo.activate(proof(native_hash, runner_instance_id="restarted-process"))
            assert third.account_id == first.account_id and third.expected_generation == 3
    asyncio.run(scenario())


def test_broker_and_environment_are_separate_identity_namespaces():
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            targets = [await repo.activate(proof(native_hash, broker=broker, environment=environment))
                for broker, environment in [("ALPACA", "PAPER"), ("ALPACA", "LIVE"), ("provider-"+"x"*119, "PAPER")]]
            assert len({target.account_id for target in targets}) == 3
    asyncio.run(scenario())


def test_two_competing_runners_cannot_both_pass_latest_fence():
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            proofs = [proof(native_hash, runner_instance_id="runner-" + str(index)) for index in range(2)]
            targets = await asyncio.gather(*(repo.activate(item) for item in proofs))
            outcomes = await asyncio.gather(*(repo.guard(target, item.connection_id) for target, item in zip(targets, proofs)), return_exceptions=True)
            assert sum(value is None for value in outcomes) == 1
            assert sum(isinstance(value, OptionDomainError) for value in outcomes) == 1
    asyncio.run(scenario())


class FixtureAdapter:
    adapter_id = "alpaca_paper"
    provider_id = "ALPACA"
    def __init__(self, native):
        self.native = native
        self.connected = True
        self.since = datetime(2026, 10, 1, tzinfo=timezone.utc)
        self.summary_calls = 0
        self.on_summary = None
        for method in OPTIONS_METHODS:
            setattr(self, method, lambda *args: None)
    def capabilities(self):
        return BrokerCapabilities(adapter_name=self.adapter_id, environment="PAPER", options_protocol_version="options/1.0")
    def manifest(self):
        return SimpleNamespace(adapter_id=self.adapter_id, provider_id=self.provider_id, environment="PAPER")
    def connection_state_snapshot(self):
        return BrokerConnectionState(connected=self.connected, adapter=self.adapter_id, connected_since=self.since)
    async def get_account_summary(self, account):
        self.summary_calls += 1
        if self.on_summary:
            self.on_summary()
        return [AccountSummaryItem("wrong-first-account", "NetLiquidation", "1", "USD"),
                AccountSummaryItem(self.native, "NetLiquidation", "10000", "USD")]


def runtime(repo, native_hash, *, broker="ALPACA"):
    native = ("DU-fixture-" if broker == "IBKR" else "fixture-") + native_hash
    adapter_id = {"IBKR": "ibkr_paper", "ALPACA": "alpaca_paper"}.get(broker, "fixture-provider-v3")
    raw_hash = account_ref_hash(adapter_id, native)
    profile = SimpleNamespace(id="profile-uuid", profile_id="profile-a", adapter_type=adapter_id, environment="PAPER",
        enabled=True, configuration_status="valid", current_broker_account_id="legacy-a", revision=1, deleted_at=None)
    account = dict(profile_id=profile.id, status="verified", broker_account_ref_hash=raw_hash, broker_account_ref=native)
    class Profiles:
        async def get_profile(self, profile_id):
            return profile if profile_id == profile.profile_id else None
        async def account_view(self, account_id):
            return account if account_id == profile.current_broker_account_id else None
    adapter = FixtureAdapter(native)
    adapter.adapter_id = adapter_id
    adapter.provider_id = broker
    selected = [profile.profile_id]
    async def selection(): return selected[0]
    async def no_switch(): return None
    context = RunnerOptionContext(repo, profile_service=SimpleNamespace(repository=Profiles()),
        active_adapter=lambda: adapter, active_profile=lambda: profile.profile_id,
        selected_profile=selection, switch_guard=no_switch, runner_instance_id="fixture-runner")
    request = OptionContextRequest("options/1.0", broker, "paper", profile.profile_id, "legacy-a", 1)
    return context, request, adapter, profile, account, selected


@pytest.mark.parametrize("failure", [None, "wrong-environment", "unconfirmed", "wrong-native-account"])
def test_ib_live_option_context_uses_mode_and_confirmed_native_account(failure):
    async def scenario():
        repo = SimpleNamespace(activate=AsyncMock(), guard=AsyncMock())
        context, _, adapter, profile, account, selected = runtime(repo, "fixture", broker="IBKR")
        context.ib_account_mode = "live"
        profile.profile_id = selected[0] = "ibkr_paper"
        adapter.manifest = lambda: SimpleNamespace(adapter_id="ibkr_paper", provider_id="IBKR", environment="LIVE")
        adapter.option_account_identities = AsyncMock(return_value=(adapter.native,))
        account.update(environment="LIVE", environment_source="USER_CONFIRMED")
        target = ExecutionTarget(broker="IBKR", environment="LIVE", account_id="option-live",
                                 profile_id="ibkr_paper", expected_generation=1)
        repo.activate.return_value = target
        if failure == "wrong-environment":
            account["environment"] = "PAPER"
        elif failure == "unconfirmed":
            account["environment_source"] = "UNKNOWN"
        elif failure == "wrong-native-account":
            adapter.option_account_identities.return_value = ("other-account",)
        if failure:
            error = ("BROKER_ACCOUNT_IDENTITY_MISMATCH" if failure == "wrong-native-account"
                     else "BROKER_ACCOUNT_ENVIRONMENT_MISMATCH")
            with pytest.raises(OptionDomainError, match=error):
                await context.current_target()
            repo.activate.assert_not_awaited()
        else:
            assert await context.current_target() == target
            evidence = repo.activate.await_args.args[0]
            assert evidence.environment == "LIVE"
            assert evidence.native_identity_hash == account_ref_hash("options:IBKR:LIVE", adapter.native)
            assert (await context.guard(context.scope(target)))[1] == adapter.native

    asyncio.run(scenario())


@pytest.mark.parametrize("provider", ["ALPACA", "IBKR", "provider-v3"])
def test_runtime_verifies_selected_native_account_and_reconnects_without_resetting_financial_identity(provider):
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, request, adapter, profile, account, selected = runtime(repo, native_hash, broker=provider)
            first = await context.establish(request)
            assert (await context.establish(request)).scope == first.scope
            assert adapter.summary_calls == 1
            assert (await context.guard(first.scope))[1] == adapter.native
            context.connection_changed()  # reconnect even if vendor reused connected_since
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await context.guard(first.scope)
            second = await context.establish(request)
            assert second.scope.account == first.scope.account and second.scope.expected_generation == 2
            assert adapter.summary_calls == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["disabled", "deleted", "wrong-binding", "disconnected", "wrong-selection", "wrong-revision"])
def test_runtime_never_fabricates_a_context_for_unverified_or_changed_connection(case):
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, request, adapter, profile, account, selected = runtime(repo, native_hash)
            if case == "disabled": profile.enabled = False
            if case == "deleted": account["deleted_at"] = "deleted"
            if case == "wrong-binding": account["profile_id"] = "another-profile"
            if case == "disconnected": adapter.connected = False
            if case == "wrong-selection": selected[0] = "another-profile"
            if case == "wrong-revision": request = replace(request, profile_revision=2)
            with pytest.raises(OptionDomainError):
                await context.establish(request)
            async with sessions() as session:
                result = await session.execute("SELECT COUNT(*) AS n FROM option_broker_account_identity WHERE native_identity_hash=:hash", {"hash": native_hash})
                assert result.mappings().first()["n"] == 0
    asyncio.run(scenario())


def test_reconnect_during_native_verification_cannot_acquire_a_fence():
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, request, adapter, profile, account, selected = runtime(repo, native_hash)
            adapter.on_summary = context.connection_changed
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await context.establish(request)
    asyncio.run(scenario())


def test_installer_has_identical_runner_context_schema():
    def block(path):
        return path.read_text().split("-- ATI_OPTIONS_V9_RUNNER_CONTEXT_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_RUNNER_CONTEXT_END", 1)[0]
    assert block(ROOT / "data/algo_trader.sql") == block(ROOT.parent / "algo-trader-ib/algo_trader.sql")


@asynccontextmanager
async def http_client(context, principal="account"):
    tokens = {name: name + "-" * 32 for name in ("account", "orders", "market", "options", "risk")}
    app = FastAPI()
    app.state.option_context = context
    app.state.options_service_auth = OptionServiceAuth(tokens)
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as http:
        client = BrokerRunnerClient(object(), options_service_token=tokens[principal])
        async def connected(): return http
        client._ensure_client = connected
        yield client, http, tokens


def test_typed_client_http_real_registry_reconciliation_and_stale_context():
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, request, adapter, profile, account, selected = runtime(repo, native_hash)
            seen = []
            adapter.bind_option_account = seen.append
            async def reconcile(query):
                assert seen[-1].scope.account == query.account
                assert seen[-1].native_account_ref == adapter.native
                return OptionReconciliation((), (), (), (), True, True, True, False, (), None, "2026-10-01T14:00:00Z")
            adapter.reconcile_options = reconcile
            async with http_client(context) as (client, http, tokens):
                current = await client.establish_option_context(request)
                await client.guard_option_context(current.scope)
                query = ReconcileOptionsRequest(**dataclass_to_payload(current.scope), since=None, cursor=None)
                observed = await client.reconcile_options(query)
                assert not observed.complete  # missing lifecycle never certifies flat
                context.connection_changed()
                with pytest.raises(OptionDomainError) as error:
                    await client.reconcile_options(query)
                assert (error.value.code, error.value.status) == ("EXECUTION_TARGET_CHANGED", 409)
                fresh = await client.establish_option_context(request)
                assert fresh.scope.account == current.scope.account and fresh.scope.expected_generation == current.scope.expected_generation + 1
                await client.guard_option_context(fresh.scope)
                await context.close()
                with pytest.raises(OptionDomainError):
                    await client.guard_option_context(fresh.scope)
                assert len(seen) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["reconnect", "selected-profile", "durable-fence", "invalid-response"])
def test_inflight_read_discards_evidence_after_context_changes(change):
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, request, adapter, profile, account, selected = runtime(repo, native_hash)
            async def reconcile(query):
                if change == "reconnect": context.connection_changed()
                if change == "selected-profile": selected[0] = "other-profile"
                if change == "durable-fence": await repo.activate(proof(account_ref_hash("options:ALPACA:PAPER", adapter.native), runner_instance_id="replacement-runner"))
                if change == "invalid-response": return {"positions": [], "orders_complete": True}
                return OptionReconciliation((), (), (), (), True, True, True, True, (), None, "2026-10-01T14:00:00Z")
            adapter.reconcile_options = reconcile
            async with http_client(context) as (client, http, tokens):
                current = await client.establish_option_context(request)
                query = ReconcileOptionsRequest(**dataclass_to_payload(current.scope), since=None, cursor=None)
                with pytest.raises(OptionDomainError) as error:
                    await client.reconcile_options(query)
                assert error.value.status == (502 if change == "invalid-response" else 409)
    asyncio.run(scenario())


def test_http_auth_and_closed_input_precede_any_account_discovery():
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, request, adapter, profile, account, selected = runtime(repo, native_hash)
            async with http_client(context) as (client, http, tokens):
                for authorization, expected in [(None, 401), ("Bearer invalid", 401), ("Bearer " + tokens["options"], 403), ("Bearer " + tokens["risk"], 403)]:
                    headers = {"Authorization": authorization} if authorization else {}
                    response = await http.post("/broker/options/v1/context", json=dataclass_to_payload(request), headers=headers)
                    assert response.status_code == expected
                for payload in [{**dataclass_to_payload(request), "native_account_ref": "injected"},
                                {**dataclass_to_payload(request), "profile_revision": 1.0}]:
                    response = await http.post("/broker/options/v1/context", json=payload, headers={"Authorization": "Bearer " + tokens["account"]})
                    assert response.status_code == 422
                assert adapter.summary_calls == 0
                current = await client.establish_option_context(request)
                for suffix, principal in [("reconciliation", "market"), ("lifecycle/query", "orders"), ("contracts/query", "account"),
                                          ("account/state", "orders"), ("account/permissions", "market")]:
                    response = await http.post("/broker/options/v1/" + suffix, json={}, headers={"Authorization": "Bearer " + tokens[principal]})
                    assert response.status_code == 403
    asyncio.run(scenario())


def test_adapter_swap_with_same_reported_timestamp_needs_new_generation():
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, request, adapter, profile, account, selected = runtime(repo, native_hash)
            current = await context.establish(request)
            other = FixtureAdapter(adapter.native)
            context.active_adapter = lambda: other
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await context.guard(current.scope)
            fresh = await context.establish(request)
            assert fresh.scope.account == current.scope.account and fresh.scope.expected_generation == current.scope.expected_generation + 1
    asyncio.run(scenario())


def test_application_lifespan_wires_registry_connection_listener_and_switch_gate(monkeypatch, tmp_path):
    """Actual runner application + MariaDB; profile/Redis/vendor are synthetic."""
    import json
    from unittest.mock import AsyncMock
    from src.broker_runner import application
    from src.broker_runner.settings import BrokerRunnerSettings
    from ati_shared_sdk.common.options.models import ExecutionTarget

    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path / "runner-logs"))

    async def scenario():
        async with database() as (repo, native_hash, sessions):
            fixture, request, adapter, profile, account, selected = runtime(repo, native_hash)
            profile.config = {}
            fixture.profiles.repository.get_adapter_type = AsyncMock(return_value=SimpleNamespace(available=True))
            fixture.profiles.repository.get_profile_secrets = AsyncMock(return_value=None)
            fixture.profiles.repository.ensure_account_storage = AsyncMock()
            listeners = []
            adapter.start, adapter.close = AsyncMock(), AsyncMock()
            adapter.set_trade_update_handler = lambda handler: None
            adapter.set_position_update_handler = lambda handler: None
            adapter.add_connection_listener = listeners.append
            adapter.remove_connection_listener = listeners.remove

            class Redis:
                gate = None
                async def init_pool(self): pass
                async def close(self): pass
                async def get_client(self): return self
                async def get(self, key):
                    if key == "broker_runner:active_adapter_id": return selected[0]
                    if key == "broker_adapter_switch:gate": return self.gate
                    return None
                async def publish(self, *args): pass
            redis = Redis()
            monkeypatch.setattr(application, "RedisClientManager", lambda _: redis)
            monkeypatch.setattr(application, "BrokerAccountRepository", lambda _: fixture.profiles.repository)
            monkeypatch.setattr(application, "BrokerAccountProfileService", lambda *args, **kwargs: fixture.profiles)
            monkeypatch.setattr(application, "DatabaseProfileAdapterFactory", lambda **kwargs: SimpleNamespace(load=lambda *args: adapter))
            monkeypatch.setenv("MARIADB_URL", os.environ["ATI_OPTIONS_TEST_DB_URL"])
            monkeypatch.setenv("ATI_OPTIONS_SERVICE_TOKENS", json.dumps({"account": "a" * 32, "risk": "r" * 32}))
            adapter.submission_gate_version = 1
            adapter.place_stock_order_guarded = AsyncMock()
            adapter.submit_option_order_guarded = AsyncMock()
            adapter.cancel_option_order_guarded = AsyncMock()
            adapter.place_stock_order = AsyncMock()
            settings = BrokerRunnerSettings(database_profile_registry_enabled=True, service_registry_enabled=False,
                redis_url="redis://fixture:6379")
            app = application.create_app(settings)
            async with app.router.lifespan_context(app):
                assert isinstance(app.state.option_context, RunnerOptionContext)
                from src.broker_runner.options_journal import RunnerOptionJournal
                assert isinstance(app.state.option_journal, RunnerOptionJournal)
                assert app.state.option_context.journal is app.state.option_journal
                assert len(listeners) == 1
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as transport:
                    client = BrokerRunnerClient(object(), options_service_token="a" * 32)
                    async def connected(): return transport
                    client._ensure_client = connected
                    current = await client.establish_option_context(request)
                    listeners[0]("disconnected", {})
                    with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                        await client.guard_option_context(current.scope)
                    current = await client.establish_option_context(request)
                    redis.gate = json.dumps({"operation_id": "fixture-switch"})
                    with pytest.raises(OptionDomainError) as error:
                        await client.guard_option_context(current.scope)
                    assert (error.value.code, error.value.status) == ("EXECUTION_SWITCH_GATED", 409)
                    redis.gate = None
                    await client.guard_option_context(current.scope)
                    target = ExecutionTarget(account_id=current.scope.account, broker=current.broker, environment="PAPER",
                        profile_id=current.scope.profile_id, expected_generation=current.scope.expected_generation)
                    risk = BrokerRunnerClient(object(), options_service_token="r" * 32)
                    risk._ensure_client = connected
                    assert (await risk.admission_fence(target, enforce=True)).required
                    response = await transport.post("/broker/orders/stock", json={
                        "symbol": "SPY", "side": "BUY", "quantity": 1, "order_type": "LMT", "limit_price": 20})
                    assert response.status_code == 409 and response.json()["error"]["code"] == "ACCOUNT_ADMISSION_REQUIRED"
                    adapter.place_stock_order.assert_not_awaited()
            assert app.state.option_context is None and not listeners
            assert app.state.option_journal is None
            target = ExecutionTarget(account_id=current.scope.account, broker=current.broker, environment="PAPER",
                profile_id=current.scope.profile_id, expected_generation=current.scope.expected_generation)
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_UNAVAILABLE"):
                await repo.guard(target, current.connection_id)
    asyncio.run(scenario())


def test_account_projection_through_runner_http_persists_exact_reconciliation_and_detects_unowned_orders():
    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.broker.options import (
        BrokerOptionBinding, NativeBuyingPower, NativeOrderReference, OptionAccountPermissions, OptionAccountPosition,
        OptionAccountState, NativeStockInventory, NativeStockPosition, OptionContract, OptionContractKey,
    )
    from ati_shared_sdk.common.options.account_evidence import OrdersOwnershipEvidence, OwnedLotEvidence
    from ati_shared_sdk.common.options.canonical import utc_string
    from ati_shared_sdk.common.options.models import ExecutionTarget
    from ati_shared_sdk.common.options.order_events import native_order_reference
    from src.account.options_projection import RunnerAccountEvidence
    from src.account.options_repository import OptionAccountRepository
    from src.account.options_service import OptionAccountEvidenceService
    from src.account.routes.options import router as account_router

    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, selection, adapter, profile, account, selected = runtime(repo, native_hash)
            async with http_client(context) as (client, http, tokens):
                connection = await client.establish_option_context(selection)
                scope = connection.scope
                target = ExecutionTarget(account_id=scope.account, broker=connection.broker, environment="PAPER",
                    profile_id=scope.profile_id, expected_generation=scope.expected_generation)
                key = OptionContractKey("SPY", "2026-10-09", "C", "600", "USD", 100, "AMERICAN", "PHYSICAL", "STANDARD_100_SHARES")
                contract = OptionContract("opt_" + digest(dataclass_to_payload(key)), key, None, None, None, "ACTIVE")
                now = datetime.now(timezone.utc)
                stamp = utc_string(now)
                binding = BrokerOptionBinding("alpaca_paper", "fixture", "paper", scope.account, contract.canonical_id,
                    "vendor-fixture", "symbol-fixture", None, stamp, "metadata-fixture")
                position = OptionAccountPosition(contract, binding, "position", 2, "80.123456789012", "CASH_PER_CONTRACT",
                    "raw-position", "a" * 64, stamp, stamp)
                observed = OptionAccountState(scope, "snapshot-http", stamp, stamp, "USD", "10000.123456789012", "9000", "8000",
                    (NativeBuyingPower("options_buying_power", "8000"),), "OPTIONS_BUYING_POWER", "broker-checkpoint",
                    (position,), (), tuple(NativeOrderReference("ALPACA_ORDER_UUID", ref) for ref in ("owned-parent", "external-parent")),
                    (), True, True, True, True, (),stock_inventory=NativeStockInventory('ALPACA_POSITIONS',
                        (NativeStockPosition('ALPACA:00000000-0000-4000-8000-000000000002','SPY','-100.125','USD','e'*64,stamp,stamp),),
                        True,(),stamp,stamp,'f'*64,provider_id=target.broker))
                permissions = OptionAccountPermissions(scope, "ALLOWED", "fixture", ("LONG_CALL",), "ALLOWED", "ALLOWED",
                    "SUPPORTED", "OPTIONS_BUYING_POWER", stamp, utc_string(now + timedelta(seconds=5)), "permissions-fixture", ())
                adapter.option_account_state = AsyncMock(return_value=observed)
                adapter.option_account_permissions = AsyncMock(return_value=permissions)
                owned = OrdersOwnershipEvidence(execution_target=target, checkpoint="owned-checkpoint", as_of=stamp, complete=True,
                    lots=[OwnedLotEvidence(lot_id="owned-lot", basket_id="basket", round_id="round", contract_id=contract.canonical_id,
                        signed_remaining_contracts=2, source_ref="fill")], allocated_lifecycle_refs=[], unresolved_order_refs=[],
                    owned_order_refs=[native_order_reference(target, "ALPACA_ORDER_UUID", "owned-parent")])
                source = SimpleNamespace(option_ownership=AsyncMock(return_value=owned))
                sql = (ROOT / "data/algo_trader.sql").read_text().split("-- ATI_OPTIONS_V9_ACCOUNT_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_ACCOUNT_END", 1)[0]
                sql = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
                async with sessions() as session:
                    for statement in sql.split(";"):
                        if statement.strip(): await session.execute(statement)
                try:
                    account_repository = OptionAccountRepository(sessions, clock=lambda: now)
                    app = FastAPI()
                    app.state.options_service_auth = OptionServiceAuth(tokens)
                    app.state.option_account_service = OptionAccountEvidenceService(account_repository,
                        broker=RunnerAccountEvidence(client), orders=source)
                    app.add_exception_handler(OptionDomainError, option_error_response)
                    app.include_router(account_router)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://account-fixture") as account_http:
                        response = await account_http.post(f"/internal/options/v1/accounts/{target.account_id}/snapshots",
                            headers={"authorization": "Bearer " + tokens["options"]},
                            json=dict(context=target.model_dump(), max_age_ms=5000, refresh=True, include_positions=True, include_open_orders=True))
                        assert response.status_code == 200, response.text
                        body = response.json()
                        assert body["observation"]["equity_cash"] == "10000.123456789012"
                        assert body["observation"]["positions"][0]["cost_basis_cash"] == "160.246913578024"
                        assert body["observation"]["positions"][0]["average_premium_per_unit"] is None
                        stock=body['observation']['stock_inventory']
                        assert stock['complete'] and stock['positions'][0]['signed_quantity']=='-100.125'
                        assert stock['positions'][0]['instrument_id']=='ALPACA:00000000-0000-4000-8000-000000000002'
                        assert body["unowned_order_refs"] == [native_order_reference(target, "ALPACA_ORDER_UUID", "external-parent")]
                        assert body["blocking_reasons"] == ["UNOWNED_ORDERS"]
                        recovered = await OptionAccountRepository(sessions, clock=lambda: now).by_checkpoint(target, body["checkpoint"])
                        assert recovered == body
                        context.connection_changed()
                        rejected = await account_http.get(f"/internal/options/v1/accounts/{target.account_id}/capabilities",
                            params={**target.model_dump(), "execution_target": account_key(target)},
                            headers={"authorization": "Bearer " + tokens["options"]})
                        assert rejected.status_code == 409
                        assert adapter.option_account_state.await_count == 1
                        assert adapter.option_account_permissions.await_count == 1
                finally:
                    async with sessions() as session:
                        for table in ("option_account_outbox", "option_account_fee", "option_account_lifecycle", "option_account_snapshot", "option_account_broker_observation", "option_account_cursor"):
                            await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": account_key(target)})
    asyncio.run(scenario())


@pytest.mark.parametrize("provider,expected", [("ALPACA",200),("IBKR",502),(None,502),("provider-v3",502)])
def test_runner_account_read_rejects_native_facts_without_the_verified_provider(provider, expected):
    from unittest.mock import AsyncMock
    from algo_trader_broker_sdk.options_account import OptionAccountState, NativeBuyingPower, NativeStockInventory
    from ati_shared_sdk.common.options.canonical import utc_string
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, selection, adapter, *_ = runtime(repo, native_hash)
            bound = await context.establish(selection)
            stamp = utc_string(datetime.now(timezone.utc))
            inventory = NativeStockInventory("ALPACA_POSITIONS", (), True, (), stamp, stamp, "a"*64, provider_id=provider)
            native = OptionAccountState(bound.scope, "snapshot", stamp, stamp, "USD", "1", "1", "1",
                (NativeBuyingPower("native-funds","1"),), "OPTIONS_BUYING_POWER", "checkpoint", (), (), (), (),
                True, True, False, False, (), stock_inventory=inventory)
            adapter.option_account_state = AsyncMock(return_value=native)
            async with http_client(context) as (_, http, tokens):
                response = await http.post("/broker/options/v1/account/state", json=dataclass_to_payload(bound.scope),
                    headers={"Authorization":"Bearer "+tokens["account"]})
                assert response.status_code == expected, response.text
    asyncio.run(scenario())


@pytest.mark.parametrize("status", [None, "unverified", "pending", "active", "verified"])
def test_current_account_context_has_no_verification_status_gate(status):
    async def scenario():
        context, request, adapter, profile, account, selected = runtime(None, "synthetic")
        account["status"] = status
        current = await context._current(request.profile_id)
        assert current[0] is adapter and current[2] is account
    asyncio.run(scenario())
