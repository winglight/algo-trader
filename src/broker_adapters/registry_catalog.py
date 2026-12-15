"""Reviewed native profile registrations and activation metadata."""
from dataclasses import replace
from src.broker_runner.profile_models import AdapterProfileDefinition, AdapterProfileError

IBKR_PAPER_PROVIDER_ENV = "BROKER_RUNNER_IBKR_PAPER_PROVIDER"
ASSET_CAPABILITY_GATE_ENV = "BROKER_ASSET_CAPABILITY_GATE_ENABLED"
BUILTIN_PROFILES = {
    "sim": AdapterProfileDefinition(
        profile_id="sim",
        display_name="Sim Adapter",
        plugin_name="sim",
        source_kind="builtin",
        entrypoint="src.broker_adapters.sim:create_adapter",
        settings_namespace="BROKER_RUNNER_SIM_",
        environment="SIMULATED",
    ),
    "ibkr_paper": AdapterProfileDefinition(
        profile_id="ibkr_paper",
        display_name="IBKR Paper Adapter",
        plugin_name="ibkr_paper",
        source_kind="builtin",
        entrypoint="src.broker_adapters.ibkr_paper:create_adapter",
        settings_namespace="BROKER_RUNNER_IB_",
        environment="PAPER",
    ),
    "projectx_topstep": AdapterProfileDefinition(
        profile_id="projectx_topstep",
        display_name="TopstepX / ProjectX Adapter",
        plugin_name="projectx_topstep",
        source_kind="builtin",
        entrypoint="src.broker_adapters.projectx_topstep:create_adapter",
        settings_namespace="BROKER_RUNNER_PROJECTX_",
        environment="PROP_FIRM",
    ),
}
EXTERNAL_PROFILES = {
    "alpaca_paper": AdapterProfileDefinition(
        profile_id="alpaca_paper",
        display_name="Alpaca Paper Adapter",
        plugin_name="alpaca_paper",
        source_kind="package",
        entrypoint="algo_trader_broker_adapter_alpaca_paper:create_adapter",
        settings_namespace="BROKER_RUNNER_ALPACA_",
        environment="PAPER",
    ),
    "ccxt_crypto": AdapterProfileDefinition(
        profile_id="ccxt_crypto",
        validation_timeout_seconds=45.0,
        display_name="OKX Spot + Linear Perpetual (CCXT)",
        plugin_name="ccxt_crypto",
        source_kind="package",
        entrypoint="algo_trader_broker_adapter_ccxt_crypto:create_adapter",
        settings_namespace="BROKER_RUNNER_CCXT_CRYPTO_",
        environment="PAPER",
    ),
}


def registry_definitions(enabled_profile_ids, env, discovered):
    definitions = dict(BUILTIN_PROFILES)
    if "ibkr_paper" in enabled_profile_ids:
        environment = str(env.get("BROKER_RUNNER_IB_ENVIRONMENT", "paper")).strip().lower()
        definitions["ibkr_paper"] = replace(definitions["ibkr_paper"], environment=environment.upper())
    package_ibkr_entrypoint = discovered.pop("ibkr_paper", None)
    package_alpaca_entrypoint = discovered.pop("alpaca_paper", None)
    package_ccxt_crypto_entrypoint = discovered.pop("ccxt_crypto", None)

    if "ibkr_paper" in enabled_profile_ids:
        provider = str(env.get(IBKR_PAPER_PROVIDER_ENV, "core")).strip().lower()
        if provider not in {"core", "package"}:
            raise AdapterProfileError(
                "broker_profile_provider_invalid",
                f"{IBKR_PAPER_PROVIDER_ENV} must be core or package",
            )
        if provider == "package":
            if not package_ibkr_entrypoint:
                raise AdapterProfileError(
                    "broker_profile_plugin_unavailable",
                    "IBKR Paper package provider was selected but is not installed",
                )
            builtin = definitions["ibkr_paper"]
            definitions["ibkr_paper"] = AdapterProfileDefinition(
                profile_id=builtin.profile_id,
                display_name=builtin.display_name,
                plugin_name=builtin.plugin_name,
                source_kind="package",
                entrypoint=package_ibkr_entrypoint,
                settings_namespace=builtin.settings_namespace,
                environment=builtin.environment,
            )

    alpaca_definition = replace(EXTERNAL_PROFILES["alpaca_paper"],
        environment=str(env.get("BROKER_RUNNER_ALPACA_ENVIRONMENT", "paper")).strip().upper())
    if package_alpaca_entrypoint:
        if package_alpaca_entrypoint != alpaca_definition.entrypoint:
            raise AdapterProfileError(
                "broker_profile_plugin_invalid",
                "Alpaca Paper package entry point does not match the allowlist",
            )
        definitions["alpaca_paper"] = alpaca_definition
    elif "alpaca_paper" in enabled_profile_ids:
        definitions["alpaca_paper"] = alpaca_definition

    ccxt_definition = EXTERNAL_PROFILES["ccxt_crypto"]
    if str(env.get("BROKER_RUNNER_CCXT_CRYPTO_LIVE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        ccxt_definition = replace(ccxt_definition, environment="LIVE")
    if package_ccxt_crypto_entrypoint:
        if package_ccxt_crypto_entrypoint != ccxt_definition.entrypoint:
            raise AdapterProfileError(
                "broker_profile_plugin_invalid",
                "CCXT Crypto package entry point does not match the allowlist",
            )
        definitions["ccxt_crypto"] = ccxt_definition
    elif "ccxt_crypto" in enabled_profile_ids:
        definitions["ccxt_crypto"] = ccxt_definition

    return definitions, {
        "alpaca_paper": package_alpaca_entrypoint,
        "ccxt_crypto": package_ccxt_crypto_entrypoint,
    }


def validate_registry_activation(profile_id, env):
    if profile_id in {
        "alpaca_paper",
        "ccxt_crypto",
    } and str(
        env.get(ASSET_CAPABILITY_GATE_ENV, "false")
    ).strip().lower() not in {"1", "true", "yes", "on"}:
        raise AdapterProfileError(
            "broker_asset_capability_gate_required",
            f"{ASSET_CAPABILITY_GATE_ENV} must be enabled for external asset adapters",
        )
