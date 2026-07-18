from __future__ import annotations

import pytest

from ati_shared_sdk.common.broker.asset_capability import require_broker_capability
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerContractError


CAPABILITIES = {
    "asset_classes": ["STK", "ETF"],
    "order_types": ["MKT", "LMT", "STP", "STP LMT"],
    "time_in_force": ["DAY", "GTC"],
}


def test_capability_accepts_equity_alias_and_normalized_order_type() -> None:
    require_broker_capability(
        CAPABILITIES,
        asset_class="equity",
        order_type="STP_LMT",
        time_in_force="day",
    )


@pytest.mark.parametrize(
    ("asset_class", "order_type", "tif", "code"),
    [
        ("FUT", "MKT", "DAY", "broker_asset_class_not_supported"),
        ("OPT", "MKT", "DAY", "broker_asset_class_not_supported"),
        ("STK", "TRAIL", "DAY", "broker_order_type_not_supported"),
        ("STK", "MKT", "IOC", "broker_time_in_force_not_supported"),
    ],
)
def test_capability_rejects_unsupported_requests(
    asset_class: str, order_type: str, tif: str, code: str
) -> None:
    with pytest.raises(BrokerCapabilityError) as exc:
        require_broker_capability(
            CAPABILITIES,
            asset_class=asset_class,
            order_type=order_type,
            time_in_force=tif,
        )

    assert exc.value.code == code


def test_capability_rejects_missing_asset_instead_of_guessing() -> None:
    with pytest.raises(BrokerContractError):
        require_broker_capability(CAPABILITIES, asset_class="")
