"""Native profile configuration hooks; core account management is provider-neutral."""
from typing import Mapping, Any
import re
from src.broker_runner.account_errors import BrokerAccountManagementError
from src.broker_runner.account_models import EquitySource


def creation_environment(adapter_type, config, payload):
    expected_environment = {
        "sim": "SIMULATED",
        "projectx_topstep": "PROP_FIRM",
    }.get(adapter_type.adapter_type, str(payload.get("environment") or "PAPER").strip().upper())
    if adapter_type.adapter_type == "alpaca_paper":
        expected_environment = str(config.get("alpaca_environment", "paper")).upper()
    if adapter_type.adapter_type == "ccxt_crypto":
        expected_environment = okx_environment(config)
    requested_environment = str(
        payload.get("environment") or expected_environment
    ).strip().upper()
    if requested_environment not in {"SIMULATED", "PAPER", "LIVE", "PROP_FIRM"}:
        raise BrokerAccountManagementError("BROKER_PROFILE_ENVIRONMENT_INVALID", "Invalid account environment.", status_code=422)
    if requested_environment != expected_environment:
        raise BrokerAccountManagementError(
            "BROKER_PROFILE_ENVIRONMENT_INVALID",
            f"{adapter_type.adapter_type} requires {expected_environment} environment.",
            status_code=422,
        )
    if adapter_type.adapter_type == "projectx_topstep" and (
        bool(config.get("provider_api_activation_enabled"))
        or str(config.get("execution_mode") or "") == "provider_api"
    ):
        raise BrokerAccountManagementError(
            "BROKER_PROVIDER_API_DISARMED",
            "ProjectX provider_api cannot be armed by profile creation.",
            status_code=422,
        )
    return expected_environment


def allows_deployment_edits(adapter_type):
    return adapter_type == "ibkr_paper"


def normalize_update_config(profile, config, *, changed):
    if profile.adapter_type == "alpaca_paper" and str(config.get("alpaca_environment", "paper")).upper() != profile.environment:
        raise BrokerAccountManagementError(
            "BROKER_PROFILE_ENVIRONMENT_INVALID",
            "Trading environment is fixed to this account profile; create a separate profile for another environment.",
            status_code=422,
        )
    if profile.adapter_type == "ccxt_crypto" and okx_environment(config) != profile.environment:
        raise BrokerAccountManagementError(
            "BROKER_PROFILE_ENVIRONMENT_INVALID",
            "Create a separate OKX profile for another connection environment.",
            status_code=422,
        )
    if profile.adapter_type == "ibkr_paper" and changed:
        config = {**dict(profile.config), **validate_statement_config(config)}
    if profile.adapter_type == "projectx_topstep" and (
        bool(config.get("provider_api_activation_enabled"))
        or str(config.get("execution_mode") or "") == "provider_api"
    ):
        raise BrokerAccountManagementError(
            "BROKER_PROVIDER_API_DISARMED",
            "ProjectX provider_api requires its dedicated activation flow.",
            status_code=422,
        )
    return config


def okx_environment(config):
    sandbox, live = config.get("sandbox", True), config.get("live", False)
    if type(sandbox) is not bool or type(live) is not bool or sandbox == live:
        raise BrokerAccountManagementError(
            "BROKER_PROFILE_ENVIRONMENT_INVALID",
            "Select either OKX Demo or OKX production.",
            status_code=422,
        )
    return "LIVE" if live else "PAPER"


def normalize_update_secrets(adapter_type, secrets):
    if adapter_type == "ibkr_paper":
        token = (secrets or {}).get("ib_flex_token")
        if not isinstance(token, str) or not token.strip():
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_SECRET_INVALID", "Flex token must be a nonempty string.",
                status_code=422,
            )
        secrets = {"ib_flex_token": token.strip()}
    return secrets


def validate_statement_config(config: Mapping[str, Any]) -> dict[str, str]:
    allowed = {"ib_flex_query_id", "ib_flex_accounts"}
    query = config.get("ib_flex_query_id", "")
    accounts = config.get("ib_flex_accounts", "")
    if (set(config) - allowed or not isinstance(query, str)
            or not isinstance(accounts, str)):
        raise BrokerAccountManagementError(
            "BROKER_PROFILE_CONFIG_INVALID", "Only Flex query and account settings are editable.",
            status_code=422,
        )
    query = query.strip()
    values = [item.strip() for item in accounts.split(",") if item.strip()]
    if (bool(query) != bool(values) or (query and not re.fullmatch(r"[0-9]{1,32}", query))
            or len(values) > 100
            or any(not re.fullmatch(r"[A-Za-z0-9-]{1,64}", value) for value in values)):
        raise BrokerAccountManagementError(
            "BROKER_PROFILE_CONFIG_INVALID", "Provide a numeric Flex Query ID and account allowlist together.",
            status_code=422,
        )
    return {"ib_flex_query_id": query, "ib_flex_accounts": ",".join(dict.fromkeys(values))}



def require_statement_profile(adapter_type):
    if adapter_type != "ibkr_paper":
        raise BrokerAccountManagementError("IB_FLEX_PROFILE_REQUIRED", "Flex requires an IB profile.")


def apply_statement_configuration(adapter, config, secrets):
    adapter.configure_option_flex({**config, **secrets})


def account_equity_source(adapter_type):
    return EquitySource.SIMULATED if adapter_type == "sim" else EquitySource.BROKER


def augment_profile_settings(adapter_type, profile_id, config, secrets, settings, state_root):
    # Fee assumptions belong to Runner, never to the native connection settings.
    settings.pop("ib_options_fees", None)
    settings.pop("options_fee_source", None)
    if adapter_type == "ibkr_paper" and "ib_flex_query_id" in config:
        # Once managed in the credential store, clearing a token must not
        # silently restore an old deployment environment credential.
        settings["ib_flex_token"] = secrets.get("ib_flex_token", "")
    # State paths are derived, never accepted from web configuration.  A
    # different profile therefore cannot reuse another account's state.
    if adapter_type == "projectx_topstep":
        allowed_roots = settings.get("allowed_roots")
        if isinstance(allowed_roots, str):
            settings["allowed_roots"] = tuple(
                item.strip().upper()
                for item in allowed_roots.split(",")
                if item.strip()
            )
        root = state_root / profile_id
        settings.update(
            dry_run_state_path=str(root / "dry-run-state.json"),
            provider_risk_state_path=str(root / "provider-risk-state.json"),
            provider_pending_state_path=str(root / "provider-pending-state.json"),
            profile_id=profile_id,
        )
        if settings.get("provider_api_activation_enabled"):
            settings["confirmed_account"] = settings.get("account")
    return settings


def deployment_profile_settings(settings, env):
    return {"ibkr_paper": settings.profile_settings("ibkr_paper", env)}


def execution_mode_environment(profile_id, env, mode):
    from .registry_catalog import BUILTIN_PROFILES, EXTERNAL_PROFILES
    from src.broker_runner.profile_models import AdapterProfileError
    definition = {**BUILTIN_PROFILES, **EXTERNAL_PROFILES}.get(profile_id)
    if definition is None:
        raise AdapterProfileError("broker_execution_mode_profile_unsupported", "No native profile namespace is registered for this execution mode.")
    env[definition.settings_namespace + "EXECUTION_MODE"] = mode
    return env


def validate_mode_activation(adapter, confirmation):
    from src.broker_runner.profile_models import AdapterProfileError
    validator = getattr(adapter, "validate_mode_activation", None)
    if callable(validator):
        validator(confirmation)
        return
    if adapter.manifest().adapter_id != "projectx_topstep":
        raise AdapterProfileError("broker_provider_activation_scope_invalid", "Native adapter does not expose an activation validator.")
    status_getter = getattr(adapter, "provider_status", None)
    if not callable(status_getter):
        raise AdapterProfileError("broker_provider_activation_scope_invalid", "Native adapter does not expose activation status.")
    provider_status = dict(status_getter())
    expected_confirmation = {
        "account": provider_status.get("account"),
        "contractId": provider_status.get("contractId"),
        "templateHash": provider_status.get("templateHash"),
        "quantity": 1,
        "localDeviceId": provider_status.get("localDeviceId"),
        "confirm": True,
    }
    if dict(confirmation or {}) != expected_confirmation:
        raise AdapterProfileError("broker_provider_activation_scope_invalid", "provider_api activation confirmation does not exactly match the configured scope")
    if provider_status.get("armed") is not False or provider_status.get("killSwitch") is not True:
        raise AdapterProfileError("broker_provider_activation_state_invalid", "provider_api candidate must start disarmed with its kill switch engaged")
