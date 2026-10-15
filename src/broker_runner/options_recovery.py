"""Select recovery operations from the active adapter's declared protocol."""
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_backfill import OptionRecoveryPolicy
from ati_shared_sdk.common.options.errors import require


def recovery_policy(adapter, target):
    manifest = adapter.manifest()
    require(manifest.provider_id == target.broker and manifest.environment == target.environment,
            "EXECUTION_TARGET_CHANGED", "Recovery adapter differs from the verified account scope.")
    declare = getattr(adapter, "option_recovery_policy", None)
    policy = declare() if callable(declare) else OptionRecoveryPolicy("NONE")
    require(type(policy) is OptionRecoveryPolicy, "BROKER_OPTIONS_RESPONSE_INVALID", "Invalid adapter recovery policy.")
    return option_from_payload(OptionRecoveryPolicy, dataclass_to_payload(policy))
