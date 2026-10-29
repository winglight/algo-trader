"""IB account environment selection, independent of provider execution modes."""
from ati_shared_sdk.common.ib_account_mode import ib_account_mode_store  # shared selection contract


def ib_account_mode_config(config, mode, env):
    if mode not in {"paper", "live"}:
        raise ValueError("IB account mode must be paper or live")
    port = int(env.get(f"BROKER_RUNNER_IB_{mode.upper()}_PORT") or (4004 if mode == "paper" else 4003))
    if not 0 < port < 65536:
        raise ValueError("Invalid configured IB account mode port")
    # A former native account restriction must never follow the connection into
    # the other environment. Native observation binds its own retained ledger.
    return {**config, "ib_environment": mode, "ib_gateway_port": port, "ib_account": ""}
