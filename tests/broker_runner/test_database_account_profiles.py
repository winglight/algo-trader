from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from ati_shared_sdk.common.broker.dto import AccountSummaryItem
from src.broker_runner.account_models import (
    AdapterType,
    BrokerProfile,
    EquitySource,
    FundSnapshot,
    ManagementMode,
    ProfileLifecycle,
    ReleaseTier,
    SnapshotQuality,
)
from src.broker_runner.account_security import account_ref_hash, mask_broker_account_ref
from src.broker_runner.account_service import (
    BrokerAccountManagementError,
    BrokerAccountProfileService,
)
from src.broker_runner.database_registry import DatabaseProfileAdapterFactory
from src.broker_runner.application import _contains_authoritative_equity
from src.broker_runner.catalog_manifest import reviewed_adapter_types
from src.broker_runner.profile_models import AdapterProfileError
from src.broker_runner.settings import BrokerRunnerSettings
from src.broker_runner.equity_ledger import apply_snapshot, first_daily_equity, trading_date_ny


def _snapshot(
    observed_at: str,
    equity: str,
    revision: int,
    *,
    cash_flow: str | None = "0",
) -> FundSnapshot:
    return FundSnapshot(
        broker_account_ref="ACC-12345678",
        equity=Decimal(equity),
        currency="USD",
        broker_observed_at=datetime.fromisoformat(observed_at),
        equity_source=EquitySource.BROKER,
        source_revision=revision,
        net_cash_flow=Decimal(cash_flow) if cash_flow is not None else None,
        quality=SnapshotQuality.GOOD,
    )


def test_live_account_callback_only_persists_authoritative_equity() -> None:
    assert _contains_authoritative_equity(
        [AccountSummaryItem(account="DU1", tag="NetLiquidation", value="100000", currency="USD")]
    )
    assert not _contains_authoritative_equity(
        [AccountSummaryItem(account="DU1", tag="BuyingPower", value="400000", currency="USD")]
    )


def test_account_index_is_keyless_and_separates_accounts_and_adapters():
    assert account_ref_hash("alpaca_paper", "ACC-1") == account_ref_hash("alpaca_paper", "ACC-1")
    assert account_ref_hash("alpaca_paper", "ACC-1") != account_ref_hash("alpaca_paper", "ACC-2")
    assert account_ref_hash("alpaca_paper", "ACC-1") != account_ref_hash("ibkr_paper", "ACC-1")
    assert mask_broker_account_ref("ACC-12345678").endswith("5678")


def test_new_york_day_uses_timezone_database_at_dst_boundaries() -> None:
    assert str(trading_date_ny(datetime.fromisoformat("2026-03-08T04:59:59+00:00"))) == "2026-03-07"
    assert str(trading_date_ny(datetime.fromisoformat("2026-03-08T05:00:00+00:00"))) == "2026-03-08"
    assert str(trading_date_ny(datetime.fromisoformat("2026-11-01T03:59:59+00:00"))) == "2026-10-31"
    assert str(trading_date_ny(datetime.fromisoformat("2026-11-01T04:00:00+00:00"))) == "2026-11-01"


def test_daily_equity_adjusts_cash_flow_and_does_not_regress_on_late_sample() -> None:
    opening = _snapshot("2026-08-31T13:00:00+00:00", "1000", 1)
    daily = first_daily_equity("account-1", opening)
    daily = apply_snapshot(
        daily,
        _snapshot("2026-08-31T20:00:00+00:00", "950", 3, cash_flow="-20"),
    )
    assert daily.adjusted_equity_change == Decimal("-30")
    assert daily.actual_daily_loss == Decimal("30")

    late = apply_snapshot(
        daily,
        _snapshot("2026-08-31T15:00:00+00:00", "1200", 2, cash_flow="-20"),
    )
    assert late.latest_equity == Decimal("950")
    assert late.peak_equity == Decimal("1200")
    assert late.last_observed_at == daily.last_observed_at


def test_daily_equity_without_cash_flow_is_degraded_not_order_pnl_fallback() -> None:
    daily = first_daily_equity(
        "account-1", _snapshot("2026-08-31T13:00:00+00:00", "1000", 1, cash_flow=None)
    )
    daily = apply_snapshot(
        daily, _snapshot("2026-08-31T14:00:00+00:00", "900", 2, cash_flow=None)
    )
    assert daily.metric_quality == "degraded"
    assert daily.adjusted_equity_change is None
    assert daily.actual_daily_loss is None


class _Repository:
    def __init__(self, adapter_type: AdapterType):
        self.adapter_type = adapter_type
        self.profiles = {}
        self.secrets = {}

    async def get_adapter_type(self, adapter_type):
        return self.adapter_type if adapter_type == self.adapter_type.adapter_type else None

    async def insert_profile(self, profile):
        if profile.profile_id in self.profiles:
            raise RuntimeError("duplicate")
        self.profiles[profile.profile_id] = profile

    async def get_profile(self, profile_id):
        return self.profiles.get(profile_id)

    async def list_profiles(self):
        return list(self.profiles.values())

    async def put_profile_secrets(self, profile_uuid, secrets, *, updated_by):
        self.secrets[profile_uuid] = dict(secrets)

    async def get_profile_secrets(self, profile_uuid):
        return self.secrets.get(profile_uuid)

    async def clear_profile_secrets(self, profile_uuid):
        self.secrets.pop(profile_uuid, None)

    async def update_profile(self, profile_id, *, expected_revision, **changes):
        profile = self.profiles[profile_id]
        if profile.revision != expected_revision:
            return False
        self.profiles[profile_id] = replace(
            profile,
            display_name=changes["display_name"],
            enabled=changes["enabled"],
            lifecycle_status=changes["lifecycle_status"],
            configuration_status=changes["configuration_status"],
            diagnostic_codes=tuple(changes["diagnostic_codes"]),
            config=dict(changes["config"]),
            config_fingerprint=changes["config_fingerprint"],
            revision=profile.revision + 1,
            updated_by=changes["updated_by"],
        )
        return True

    async def account_view(self, account_id):
        return None

    async def list_profile_accounts(self, profile_uuid):
        return []


class _ProbeFactory:
    def __init__(self, result):
        self.result = result

    async def probe(self, adapter_type, profile_id, config, secrets):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _ProbeError(RuntimeError):
    code = "broker_credentials_rejected"


def _catalog(mode=ManagementMode.API_MULTI_ACCOUNT, available=True):
    return AdapterType(
        adapter_type="alpaca_paper",
        display_name="Alpaca Paper",
        installed_version="1.0.0",
        protocol_version="1.0",
        management_mode=mode,
        release_tier=ReleaseTier.PUBLIC,
        config_schema_version="v1",
        config_schema={
            "properties": {
                "data_feed": {"type": "string"},
                "api_key": {"type": "string", "writeOnly": True},
                "secret": {"type": "string", "writeOnly": True},
            },
            "required": ["data_feed", "api_key", "secret"],
        },
        available=available,
    )


@pytest.mark.asyncio
async def test_create_rejects_uninstalled_and_deployment_managed_types() -> None:
    unavailable = BrokerAccountProfileService(
        _Repository(_catalog(available=False))
    )
    with pytest.raises(BrokerAccountManagementError) as error:
        await unavailable.create_profile(
            {"profile_id": "alpaca_main", "adapter_type": "alpaca_paper"},
            actor="admin",
        )
    assert error.value.code == "ADAPTER_NOT_INSTALLED"

    singleton = BrokerAccountProfileService(
        _Repository(_catalog(mode=ManagementMode.DEPLOYMENT_SINGLETON)),
    )
    with pytest.raises(BrokerAccountManagementError) as error:
        await singleton.create_profile(
            {"profile_id": "alpaca_main", "adapter_type": "alpaca_paper"},
            actor="admin",
        )
    assert error.value.code == "DEPLOYMENT_MANAGED_ADAPTER"


@pytest.mark.asyncio
@pytest.mark.parametrize('environment', ['PAPER', 'LIVE'])
async def test_generic_profile_service_accepts_reviewed_third_provider_in_user_selected_environment(environment):
    catalog = replace(_catalog(), adapter_type='provider_v3', display_name='Third provider')
    repository = _Repository(catalog)
    service = BrokerAccountProfileService(repository)
    created = await service.create_profile(dict(profile_id='custom_account', adapter_type='provider_v3',
        environment=environment, config={'data_feed':'current'}, secrets={'api_key':'fixture-key','secret':'fixture-secret'}),
        actor='admin')
    assert created['environment'] == environment and created['configured'] is True
    profile = repository.profiles['custom_account']
    stored_secrets = repository.secrets[profile.id]
    assert stored_secrets['api_key'] == 'fixture-key'
    assert profile.adapter_type == 'provider_v3' and profile.environment == environment


@pytest.mark.asyncio
async def test_okx_profile_creation_keeps_production_and_demo_separate():
    catalog = reviewed_adapter_types()["ccxt_crypto"]
    repository = _Repository(catalog)
    service = BrokerAccountProfileService(repository)
    config = {"exchange_id": "okx", "sandbox": False, "live": True, "allowed_symbols": "BTC/USDC"}
    payload = {
        "profile_id": "okx_live", "adapter_type": "ccxt_crypto", "config": config,
        "secrets": {"api_key": "fixture-key", "secret": "fixture-secret", "passphrase": "fixture-phrase"},
    }
    with pytest.raises(BrokerAccountManagementError) as error:
        await service.create_profile({**payload, "environment": "PAPER"}, actor="admin")
    assert error.value.code == "BROKER_PROFILE_ENVIRONMENT_INVALID"

    result = await service.create_profile(payload, actor="admin")
    assert result["environment"] == "LIVE"
    assert result["configured"] is True and result["active"] is False


@pytest.mark.asyncio
async def test_create_separates_secrets_and_rejects_install_injection() -> None:
    repository = _Repository(_catalog())
    service = BrokerAccountProfileService(repository)
    with pytest.raises(BrokerAccountManagementError) as error:
        await service.create_profile(
            {
                "profile_id": "alpaca_main",
                "adapter_type": "alpaca_paper",
                "config": {"data_feed": "iex", "image": "evil/latest"},
                "secrets": {"api_key": "a", "secret": "b"},
            },
            actor="admin",
        )
    assert error.value.code == "BROKER_PROFILE_CONFIG_INVALID"

    created = await service.create_profile(
        {
            "profile_id": "alpaca_main",
            "adapter_type": "alpaca_paper",
            "display_name": "Main",
            "config": {"data_feed": "iex"},
            "secrets": {"api_key": "a", "secret": "b"},
        },
        actor="admin",
    )
    assert created["credentials"] == {"configured": True}
    assert created["configured"] is True
    assert created["configuration_status"] == "valid"
    assert created["lifecycle_status"] == "ready"
    assert created["config"] == {"data_feed": "iex"}
    assert "secrets" not in created
    stored_secrets = next(iter(repository.secrets.values()))
    assert stored_secrets == {'api_key': 'a', 'secret': 'b'}


@pytest.mark.asyncio
async def test_required_credentials_reject_empty_values() -> None:
    service = BrokerAccountProfileService(
        _Repository(_catalog())
    )

    with pytest.raises(BrokerAccountManagementError) as error:
        await service.create_profile(
            {
                "profile_id": "alpaca_main",
                "adapter_type": "alpaca_paper",
                "config": {"data_feed": "iex"},
                "secrets": {"api_key": "", "secret": "b"},
            },
            actor="admin",
        )

    assert error.value.code == "BROKER_PROFILE_SECRET_INVALID"


@pytest.mark.asyncio
async def test_stale_update_cannot_replace_profile_credentials() -> None:
    repository = _Repository(_catalog())
    service = BrokerAccountProfileService(repository)
    created = await service.create_profile(
        {
            "profile_id": "alpaca_main",
            "adapter_type": "alpaca_paper",
            "config": {"data_feed": "iex"},
            "secrets": {"api_key": "original", "secret": "original-secret"},
        },
        actor="admin",
    )

    with pytest.raises(BrokerAccountManagementError) as error:
        await service.update_profile(
            "alpaca_main",
            {
                "secret_action": "replace",
                "secrets": {"api_key": "stale", "secret": "stale-secret"},
            },
            expected_revision=created["revision"] + 1,
            actor="admin",
        )

    assert error.value.code == "BROKER_PROFILE_REVISION_CONFLICT"
    profile = repository.profiles["alpaca_main"]
    assert repository.secrets[profile.id]["api_key"] == "original"


@pytest.mark.asyncio
async def test_ib_flex_configuration_only_updates_retained_document_allowlist(monkeypatch) -> None:
    from types import SimpleNamespace
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from src.broker_runner.account_routes import router
    from algo_trader_broker_adapter_ibkr_paper.adapter import IBKRPaperAdapter
    from algo_trader_broker_adapter_ibkr_paper import flex

    repository = _Repository(reviewed_adapter_types()["ibkr_paper"])
    now = datetime.now(timezone.utc)
    repository.profiles["ibkr_paper"] = BrokerProfile(
        id="ib-profile", profile_id="ibkr_paper", adapter_type="ibkr_paper",
        display_name="IB Paper", environment="PAPER",
        management_mode=ManagementMode.DEPLOYMENT_SINGLETON, enabled=True,
        lifecycle_status=ProfileLifecycle.READY, configuration_status="valid",
        diagnostic_codes=(), config_schema_version="ibkr-deployment.v2",
        config={}, config_fingerprint="", current_broker_account_id=None,
        revision=1, created_by="installer", updated_by="installer", created_at=now, updated_at=now,
    )
    adapter = IBKRPaperAdapter({}, client=SimpleNamespace())
    gateway = adapter._client
    app = FastAPI()
    app.include_router(router)
    app.state.broker_admin_api_token = "admin-fixture"
    app.state.active_profile_id = "ibkr_paper"
    app.state.adapter = adapter
    app.state.broker_account_profile_service = BrokerAccountProfileService(repository)
    headers = {"X-Broker-Admin-Token": "admin-fixture", "If-Match": '"1"',
               "Idempotency-Key": "configure-flex"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runner") as client:
        from src.server.routes import broker_accounts as facade
        from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
        main = FastAPI()
        main.include_router(facade.router)
        main.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
            "fixture-admin", ("admin",), now, now)
        main.state.broker_switch_orchestrator = SimpleNamespace(control=SimpleNamespace(broker_runner_url="http://runner"))
        monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
        monkeypatch.setenv("BROKER_RUNNER_ADMIN_TOKEN", "admin-fixture")
        # Exercise the same Flex mutation through the public Gateway facade.
        # Its upstream transport still calls the real Runner route/secret store.
        monkeypatch.setattr(facade.httpx, "AsyncClient", lambda **kwargs: AsyncClient(
            transport=ASGITransport(app=app), **kwargs))
        async with AsyncClient(transport=ASGITransport(app=main), base_url="http://main") as browser:
            response = await browser.patch("/runtime/broker-accounts/ibkr_paper/flex", headers={
                "If-Match": headers["If-Match"], "Idempotency-Key": headers["Idempotency-Key"]}, json={
                "config": {"ib_flex_query_id": "123", "ib_flex_accounts": "DU1, DU1"},
                "secret_action": "replace", "secrets": {"ib_flex_token": "fixture-only-flex-token"},
            })
        assert response.status_code == 200, response.text
        assert "fixture-only-flex-token" not in response.text
        assert response.json()["config"] == {"ib_flex_query_id": "123", "ib_flex_accounts": "DU1"}
        assert response.headers["etag"] == '"2"'
        stored_secrets = repository.secrets["ib-profile"]
        assert stored_secrets == {"ib_flex_token": "fixture-only-flex-token"}
        assert adapter._client is gateway
        assert adapter._flex_archive_accounts == frozenset({"DU1"})
        assert not hasattr(flex, "_download") and not hasattr(adapter, "_flex")

        factory = DatabaseProfileAdapterFactory(deployment_settings={"ibkr_paper": {
            "ib_gateway_host": "deployment-gateway", "ib_flex_token": "legacy-environment-token"}})
        current = repository.profiles["ibkr_paper"]
        settings = factory.settings("ibkr_paper", current.profile_id, current.config,
                                    stored_secrets)
        restarted = IBKRPaperAdapter(settings, client=SimpleNamespace())
        assert restarted._flex_archive_accounts == adapter._flex_archive_accounts
        assert settings["ib_gateway_host"] == "deployment-gateway"

        clear = await client.patch("/broker/admin/profiles/ibkr_paper/flex", headers={
            **headers, "If-Match": '"2"', "Idempotency-Key": "clear-flex"}, json={
            "config": current.config, "secret_action": "clear"})
        assert clear.status_code == 200, clear.text
        assert adapter._flex_archive_accounts == frozenset({"DU1"}) and adapter._client is gateway
        assert not repository.secrets
        assert factory.settings("ibkr_paper", current.profile_id, current.config, {})["ib_flex_token"] == ""


@pytest.mark.asyncio
async def test_account_creation_never_probes_or_requires_verification() -> None:
    repository = _Repository(_catalog())
    factory = _ProbeFactory(_ProbeError("offline"))
    from unittest.mock import AsyncMock
    factory.probe = AsyncMock(side_effect=AssertionError("No account verification"))
    service = BrokerAccountProfileService(repository,
                                          adapter_factory=factory)
    result = await service.create_profile({
        "profile_id": "alpaca_main", "adapter_type": "alpaca_paper",
        "config": {"data_feed": "iex"}, "secrets": {"api_key": "a", "secret": "b"},
    }, actor="admin")
    assert result["configured"] is True
    assert result["lifecycle_status"] == "ready"
    factory.probe.assert_not_awaited()
    assert not hasattr(service, "validate_profile")


@pytest.mark.asyncio
async def test_first_connected_account_is_registered_without_a_verification_step():
    repository = _Repository(_catalog())
    service = BrokerAccountProfileService(repository)
    await service.create_profile({
        "profile_id": "alpaca_main", "adapter_type": "alpaca_paper",
        "config": {"data_feed": "iex"}, "secrets": {"api_key": "a", "secret": "b"},
    }, actor="admin")
    from unittest.mock import AsyncMock
    async def bind(**kwargs):
        repository.profiles["alpaca_main"] = replace(
            repository.profiles["alpaca_main"], current_broker_account_id=kwargs["account_id"],
            revision=2)
        repository.account_view = AsyncMock(return_value={
            "profile_id": repository.profiles["alpaca_main"].id,
            "broker_account_ref": kwargs["account_ref"],
        })
        return True
    repository.bind_broker_account = AsyncMock(side_effect=bind)
    rows = [AccountSummaryItem(account="TEST-A", tag="NetLiquidation", value="100", currency="USD")]
    account_id = await service.ensure_account_binding("alpaca_main", rows)
    assert account_id
    assert await service.ensure_account_binding("alpaca_main", rows) == account_id
    # A later different account cannot replace the selected identity implicitly.
    assert await service.ensure_account_binding("alpaca_main", [
        AccountSummaryItem(account="OTHER", tag="NetLiquidation", value="20", currency="USD")]) == account_id
    repository.bind_broker_account.assert_awaited_once()
    kwargs = repository.bind_broker_account.await_args.kwargs
    assert kwargs["account_ref"] == "TEST-A"
    assert kwargs["updated_by"] == "runtime-account-discovery"


@pytest.mark.asyncio
@pytest.mark.parametrize("accounts", [[], [""], ["TEST-A", "TEST-B"], ["TEST-A", ""]])
async def test_automatic_registration_never_selects_an_ambiguous_account(accounts):
    repository = _Repository(_catalog())
    service = BrokerAccountProfileService(repository)
    await service.create_profile({
        "profile_id": "alpaca_main", "adapter_type": "alpaca_paper",
        "config": {"data_feed": "iex"}, "secrets": {"api_key": "a", "secret": "b"},
    }, actor="admin")
    rows = [AccountSummaryItem(account=a, tag="NetLiquidation", value="100", currency="USD") for a in accounts]
    assert await service.ensure_account_binding("alpaca_main", rows) is None


@pytest.mark.asyncio
async def test_clearing_required_credentials_is_the_only_local_unconfigured_state() -> None:
    repository = _Repository(_catalog())
    service = BrokerAccountProfileService(repository)
    created = await service.create_profile(
        {
            "profile_id": "alpaca_main",
            "adapter_type": "alpaca_paper",
            "config": {"data_feed": "iex"},
            "secrets": {"api_key": "a", "secret": "b"},
        },
        actor="admin",
    )

    updated = await service.update_profile(
        "alpaca_main",
        {"secret_action": "clear"},
        expected_revision=created["revision"],
        actor="admin",
    )

    assert updated["configured"] is False
    assert updated["configuration_status"] == "invalid"
    assert updated["lifecycle_status"] == "draft"


def test_database_factory_normalizes_projectx_root_list_per_profile() -> None:
    factory = DatabaseProfileAdapterFactory(projectx_state_root="state")

    settings = factory.settings(
        "projectx_topstep",
        "evaluation_a",
        {"allowed_roots": "mnq, MES"},
        {},
    )

    assert settings["allowed_roots"] == ("MNQ", "MES")
    assert settings["dry_run_state_path"] == "state/evaluation_a/dry-run-state.json"


def test_database_registry_requires_a_service_authentication_token() -> None:
    with pytest.raises(AdapterProfileError) as error:
        BrokerRunnerSettings.from_env(
            {
                "BROKER_RUNNER_DATABASE_PROFILE_REGISTRY_ENABLED": "true",
                "MARIADB_URL": "mariadb://user:pass@db/algo_trader",
            }
        )

    assert error.value.code == "broker_profile_admin_token_missing"


@pytest.mark.parametrize("legacy_keys", [{}, {
    "BROKER_RUNNER_CREDENTIAL_KEY": "invalid-obsolete-key",
    "BROKER_RUNNER_CREDENTIAL_KEY_VERSION": "obsolete",
    "BROKER_RUNNER_ACCOUNT_HMAC_KEY": "invalid-obsolete-hmac",
}])
def test_database_registry_starts_without_account_encryption_keys(legacy_keys):
    settings = BrokerRunnerSettings.from_env({
        "BROKER_RUNNER_DATABASE_PROFILE_REGISTRY_ENABLED": "true",
        "MARIADB_URL": "mariadb://fixture:fixture@db/ati_options_test_keyless",
        "BROKER_RUNNER_ADMIN_TOKEN": "test-admin",
        **legacy_keys,
    })
    assert settings.database_profile_registry_enabled
    assert settings.admin_api_token == "test-admin"


@pytest.mark.asyncio
async def test_projectx_account_identity_is_never_returned_in_profile_config() -> None:
    catalog = reviewed_adapter_types()["projectx_topstep"]
    repository = _Repository(catalog)
    service = BrokerAccountProfileService(
        repository, allow_controlled=True
    )
    created = await service.create_profile(
        {
            "profile_id": "projectx_eval_a",
            "adapter_type": "projectx_topstep",
            "environment": "PROP_FIRM",
            "config": {"execution_mode": "read_only", "market_data_mode": "provider_read_only"},
            "secrets": {
                "username": "user",
                "api_key": "key",
                "account": "TOPSTEP-SECRET-123",
            },
        },
        actor="admin",
    )
    profile = repository.profiles["projectx_eval_a"]
    repository.profiles["projectx_eval_a"] = replace(
        profile,
        config={**profile.config, "account": "LEGACY-ACCOUNT", "confirmed_account": "LEGACY"},
    )

    viewed = await service.get_profile("projectx_eval_a")

    assert "account" not in created["config"]
    assert "account" not in viewed["config"]
    assert "confirmed_account" not in viewed["config"]
    assert "TOPSTEP-SECRET-123" not in str(viewed)


def test_schema_contains_all_broker_account_tables() -> None:
    schema = open("data/algo_trader.sql", encoding="utf-8").read()
    for table in (
        "broker_adapter_types",
        "broker_adapter_profiles",
        "broker_adapter_profile_credentials",
        "broker_accounts",
        "broker_account_fund_state",
        "broker_account_equity_snapshots",
        "broker_account_equity_daily",
        "broker_profile_operations",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in schema
    assert "singleton_adapter_type" in schema


def test_alpaca_environment_profiles_keep_separate_credentials_and_fixed_scope():
    async def scenario():
        catalog = reviewed_adapter_types()['alpaca_paper']
        repository = _Repository(catalog)
        service = BrokerAccountProfileService(repository)
        for environment in ('paper', 'live'):
            config = {'alpaca_environment': environment, 'alpaca_data_feed': 'iex'}
            secrets = {'alpaca_api_key_id': environment + '-key', 'alpaca_secret_key': environment + '-secret'}
            created = await service.create_profile(dict(profile_id='alpaca_' + environment,
                adapter_type='alpaca_paper', environment=environment.upper(), config=config, secrets=secrets),
                actor='admin')
            assert created['environment'] == environment.upper()
            assert created['credentials'] == {'configured': True} and 'secrets' not in created
            profile = repository.profiles['alpaca_' + environment]
            assert repository.secrets[profile.id] == secrets
            with pytest.raises(BrokerAccountManagementError) as error:
                await service.update_profile(profile.profile_id,
                    {'config': {**config, 'alpaca_environment': 'live' if environment == 'paper' else 'paper'}},
                    expected_revision=profile.revision, actor='admin')
            assert error.value.code == 'BROKER_PROFILE_ENVIRONMENT_INVALID'
            assert repository.profiles[profile.profile_id].config == config
        with pytest.raises(BrokerAccountManagementError) as error:
            await service.create_profile(dict(profile_id='alpaca_mismatch', adapter_type='alpaca_paper', environment='LIVE',
                config={'alpaca_data_feed': 'iex'}, secrets={'alpaca_api_key_id': 'key', 'alpaca_secret_key': 'secret'}),
                actor='admin')
        assert error.value.code == 'BROKER_PROFILE_ENVIRONMENT_INVALID'
        assert set(repository.profiles) == {'alpaca_paper', 'alpaca_live'}
        assert len(repository.secrets) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("status", [None, "verified", "unverified", "pending"])
def test_public_account_has_no_legacy_verification_state(status):
    view = BrokerAccountProfileService._public_account({
        "id": "logical", "status": status, "last_verified_at": "old", "first_verified_at": "old",
    })
    assert view["status"] == "active"
    assert "last_verified_at" not in view and "first_verified_at" not in view


@pytest.mark.asyncio
async def test_legacy_validating_profile_can_be_loaded_without_verification():
    from dataclasses import asdict
    from src.broker_runner.account_repository import BrokerAccountRepository
    repository = _Repository(_catalog())
    service = BrokerAccountProfileService(repository)
    await service.create_profile({
        "profile_id": "alpaca_main", "adapter_type": "alpaca_paper",
        "config": {"data_feed": "iex"}, "secrets": {"api_key": "a", "secret": "b"},
    }, actor="admin")
    row = asdict(repository.profiles["alpaca_main"])
    row["lifecycle_status"] = "validating"
    row["config_json"] = row["config"]
    loaded = BrokerAccountRepository._profile(row)
    assert loaded.lifecycle_status is ProfileLifecycle.READY and loaded.configured

