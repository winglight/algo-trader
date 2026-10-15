from dataclasses import FrozenInstanceError

import pytest

from algo_trader_broker_sdk import BrokerContractError
from algo_trader_broker_sdk.options import OptionScope
from algo_trader_broker_sdk.options_events import OptionRawEvent


SCOPE = OptionScope("options/1.0", "a" * 64, "profile", 1, "account", "paper")


def test_raw_event_is_immutable_preserves_bytes_and_does_not_print_payload():
    event = OptionRawEvent(SCOPE, "ALPACA_TRADE_UPDATES", b'original-sensitive-native-bytes', "prefix::native-id")
    assert event.raw_payload == b'original-sensitive-native-bytes'
    assert "sensitive" not in repr(event)
    assert event.native_event_id == "prefix::native-id"
    assert event.delivery == 'READ'
    assert OptionRawEvent(SCOPE, 'opaque', b'original', delivery='PUSH').delivery == 'PUSH'
    with pytest.raises(FrozenInstanceError): event.scope = SCOPE


@pytest.mark.parametrize("changes", [
    {"scope": {}}, {"raw_payload": "text"}, {"raw_payload": b""},
    {"raw_payload": bytearray(b"mutable")}, {"raw_payload": b"x" * (8 * 1024 * 1024 + 1)},
    {"source": " "}, {"source": "source "}, {"source": "x" * 129},
    {"native_event_id": ""}, {"native_event_id": 1}, {"native_event_id": "x" * 129},
    {'delivery':'UNKNOWN'}, {'delivery':True}, {'delivery':[]},
])
def test_raw_event_rejects_unbounded_or_ambiguous_input(changes):
    fields = dict(scope=SCOPE, source="ALPACA_TRADE_UPDATES", raw_payload=b"raw", native_event_id=None)
    with pytest.raises(BrokerContractError): OptionRawEvent(**{**fields, **changes})
