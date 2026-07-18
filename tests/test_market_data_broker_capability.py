from ati_shared_sdk.common.broker import BrokerCapabilityError, BrokerConnectionError
from src.market_data.service import _is_non_retryable_broker_capability


def test_adapter_capability_rejection_is_not_retryable():
    assert _is_non_retryable_broker_capability(
        BrokerCapabilityError(
            "Alpaca does not support futures",
            code="alpaca_futures_trading_not_supported",
        )
    )
    assert _is_non_retryable_broker_capability(
        BrokerCapabilityError(
            "Alpaca only streams one-minute bars",
            code="alpaca_live_bar_size_not_supported",
        )
    )


def test_connection_failure_remains_retryable():
    assert not _is_non_retryable_broker_capability(
        BrokerConnectionError("temporary websocket disconnect")
    )
