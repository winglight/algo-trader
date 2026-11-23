"""Read-only identity observation, separate from the selected execution account.

TWS account IDs prove identity, not PAPER/LIVE. Environment is a user-confirmed
mapping on a registered account, never inferred from an adapter name or port.
"""
from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.options.errors import require


def execution_account_environment(profile_environment: str, account: Mapping[str, Any],
                                  ib_account_mode: str | None) -> str:
    """A switched IB session uses the confirmed ledger for its selected mode."""
    if ib_account_mode is None:
        return profile_environment
    environment = ib_account_mode.upper()
    require(account.get("environment_source") == "USER_CONFIRMED" and account.get("environment") == environment,
            "BROKER_ACCOUNT_ENVIRONMENT_MISMATCH", "Confirm the connected IB account for the selected mode.")
    return environment


def observe_registered_account(
    accounts: Sequence[Mapping[str, Any]], actual_accounts: Sequence[str]
) -> dict[str, Any]:
    actual = {str(value).strip() for value in actual_accounts if str(value).strip()}
    result: dict[str, Any] = {
        "status": "UNKNOWN", "account_id": None, "environment": "UNKNOWN",
        "environment_source": "UNKNOWN",
    }
    if len(actual) != 1:
        return result
    matches = [account for account in accounts
               if not account.get("deleted_at")
               and account.get("broker_account_ref") in actual]
    if len(matches) != 1:
        return result
    account = matches[0]
    result.update(status="REGISTERED", account_id=str(account["id"]))
    if (account.get("environment_source") == "USER_CONFIRMED"
            and account.get("environment") in {"PAPER", "LIVE"}):
        result.update(environment=account["environment"],
                      environment_source="USER_CONFIRMED")
    return result



def account_identity_status(account: Mapping[str, Any]) -> str:
    """Classify stored identity, never infer identity from a masked suffix.

    Legacy encrypted rows remain separate ledgers. They are history records,
    not evidence of another currently identifiable broker account.
    """
    native = account.get("broker_account_ref")
    return ("AVAILABLE" if isinstance(native, str) and native and native == native.strip()
            else "HISTORY_UNVERIFIED")
