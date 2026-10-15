from dataclasses import replace
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_reads import select_option_feed
from tests.broker_sdk.test_options_contract import capability
from algo_trader_broker_sdk.options import OptionScope


def test_adapter_declares_feed_without_any_provider_or_environment_mapping():
    scope = OptionScope("options/1.0", "a"*64, "profile", 1, "account", "live")
    native = replace(capability(scope, "IMPLEMENTED"), adapter_id="third-adapter", feeds=("custom-a", "custom-b"), default_feed="custom-b", history_feeds=("custom-history",), default_history_feed="custom-history")
    assert select_option_feed(native) == "custom-b"
    assert select_option_feed(native, history=True) == "custom-history"
    assert select_option_feed(native, "custom-a") == "custom-a"
    with pytest.raises(OptionDomainError, match="DATA_ENTITLEMENT_DENIED"):
        select_option_feed(native, "unknown")
    with pytest.raises(OptionDomainError, match="OPTION_FEED_REQUIRED"):
        select_option_feed(replace(native, default_feed=None))
    assert select_option_feed(replace(native, feeds=("custom-b",), default_feed=None)) == "custom-b"
