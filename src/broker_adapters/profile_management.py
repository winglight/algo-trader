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
    if profile.adapter_type == "ibkr_paper" and changed:
        config = validate_statement_config(config)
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
