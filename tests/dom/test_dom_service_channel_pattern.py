from src.strategy.dom_service import RedisDomService
from src.strategy.dom_service import _SymbolState
from src.dom.service import DomSymbolConfig


def test_listen_channel_pattern_derivation():
    s = RedisDomService(pubsub=None, channel="market.dom")
    assert s._base_channel == "market.dom"
    assert s._derive_listen_channel("market.dom") == "market.dom-*"

