from scripts.maintenance import bootstrap_broker_profiles
from src.broker_runner import database_registry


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
