from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts.maintenance import bootstrap_broker_profiles
from src.broker_runner import database_registry
from src.broker_runner.account_models import ManagementMode


def test_ibkr_package_provider_checks_installed_package_entrypoint(monkeypatch) -> None:
    checked_modules: list[str] = []

    def module_installed(module_name: str) -> bool:
        checked_modules.append(module_name)
        return module_name == "algo_trader_broker_adapter_ibkr_paper"

    monkeypatch.setattr(bootstrap_broker_profiles, "_module_installed", module_installed)

    missing = bootstrap_broker_profiles._missing_adapter_plugins(
        ("ibkr_paper",),
        env={"BROKER_RUNNER_IBKR_PAPER_PROVIDER": "package"},
        discovered={
            "ibkr_paper": "algo_trader_broker_adapter_ibkr_paper:create_adapter",
        },
    )

    assert missing == []
    assert checked_modules == ["algo_trader_broker_adapter_ibkr_paper"]


def test_database_factory_loads_resolved_ibkr_package_entrypoint(monkeypatch) -> None:
    loaded: list[tuple[str, dict[str, object]]] = []
    adapter = object()

    def load_adapter(entrypoint: str, settings: dict[str, object]):
        loaded.append((entrypoint, settings))
        return adapter

    monkeypatch.setattr(database_registry, "load_adapter", load_adapter)
    factory = database_registry.DatabaseProfileAdapterFactory(
        deployment_settings={"ibkr_paper": {"ib_gateway_host": "ib-gateway"}},
        provider_env={"BROKER_RUNNER_IBKR_PAPER_PROVIDER": "package"},
        discovered_entrypoints={
            "ibkr_paper": "algo_trader_broker_adapter_ibkr_paper:create_adapter",
        },
    )

    assert factory.load("ibkr_paper", "ibkr_paper", {}, {}) is adapter
    assert loaded == [
        (
            "algo_trader_broker_adapter_ibkr_paper:create_adapter",
            {"ib_gateway_host": "ib-gateway"},
        )
    ]


@pytest.mark.asyncio
async def test_interrupted_deployment_profile_bootstrap_repairs_missing_binding() -> None:
    profile = SimpleNamespace(
        id="profile-uuid",
        profile_id="ibkr_paper",
        adapter_type="ibkr_paper",
        config={},
        current_broker_account_id=None,
        management_mode=ManagementMode.DEPLOYMENT_SINGLETON,
    )
    snapshot = SimpleNamespace(
        broker_account_ref="DU1234567",
        currency="USD",
    )
    repository = SimpleNamespace(
        bind_broker_account=AsyncMock(return_value=True),
        record_fund_snapshot=AsyncMock(),
        get_encrypted_secrets=AsyncMock(return_value=None),
        get_profile=AsyncMock(return_value=profile),
    )
    factory = SimpleNamespace(probe=AsyncMock(return_value=snapshot))
    cipher = SimpleNamespace(
        encrypt_account_ref=lambda profile_id, account_ref: b"encrypted-ref",
        account_ref_hash=lambda adapter_type, account_ref: b"account-hash",
        decrypt=lambda profile_id, encrypted: {},
    )

    await bootstrap_broker_profiles._ensure_profile_binding(
        repository=repository,
        factory=factory,
        cipher=cipher,
        profile=profile,
    )

    factory.probe.assert_awaited_once_with("ibkr_paper", "ibkr_paper", {}, {})
    repository.bind_broker_account.assert_awaited_once()
    bound_account_id = repository.bind_broker_account.await_args.kwargs["account_id"]
    repository.record_fund_snapshot.assert_awaited_once_with(bound_account_id, snapshot)


@pytest.mark.asyncio
async def test_unavailable_provider_does_not_block_profile_import() -> None:
    profile = SimpleNamespace(profile_id="ibkr_paper")

    imported = await bootstrap_broker_profiles._try_ensure_profile_binding(
        repository=SimpleNamespace(),
        factory=SimpleNamespace(),
        cipher=SimpleNamespace(),
        profile=profile,
    )

    assert imported is False
