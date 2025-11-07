import sys
import types
from datetime import datetime, timezone

# Stub optional market data modules to avoid importing the full web stack during tests.
market_data_module = sys.modules.setdefault(
    "src.market_data", types.ModuleType("src.market_data")
)
market_data_module.__path__ = []  # type: ignore[attr-defined]
history_chunks = types.ModuleType("src.market_data.history_chunks")
history_chunks.HistoryReplayConfig = object


def _noop_history_loader(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
    return []


history_chunks.load_history_with_backoff = _noop_history_loader
market_data_module.history_chunks = history_chunks
sys.modules["src.market_data.history_chunks"] = history_chunks
dom_metrics = types.ModuleType("src.market_data.dom_metrics")


class _StubDOMAnalyticsProcessor:  # pragma: no cover - simple stub
    pass


dom_metrics.DOMAnalyticsProcessor = _StubDOMAnalyticsProcessor
market_data_module.dom_metrics = dom_metrics
sys.modules["src.market_data.dom_metrics"] = dom_metrics

server_module = sys.modules.setdefault("src.server", types.ModuleType("src.server"))
server_module.__path__ = []  # type: ignore[attr-defined]
server_market_data = types.ModuleType("src.server.market_data")
server_market_data.MarketDataKlineResponse = object
server_market_data.MarketDataServiceClient = object
server_market_data.MarketDataServiceError = type(
    "MarketDataServiceError", (Exception,), {}
)
server_market_data.MarketDataServiceUnavailable = type(
    "MarketDataServiceUnavailable", (Exception,), {}
)
server_module.market_data = server_market_data
sys.modules["src.server.market_data"] = server_market_data

from src.strategies.orb_dynamic import DynamicORBStrategy


def test_dynamic_orb_on_candle_uses_position_provider() -> None:
    calls: list[str] = []

    def fake_position_provider(symbol: str) -> float:
        calls.append(symbol)
        return 2.5

    strategy = DynamicORBStrategy()
    strategy.set_dependencies(position_provider=fake_position_provider)

    strategy._candles.append(
        {
            "high": 410.0,
            "low": 405.0,
            "close": 408.0,
            "volume": 1_000.0,
        }
    )

    candle = {
        "is_closed": True,
        "close_time": datetime(2024, 1, 2, 9, 35, tzinfo=timezone.utc),
        "high": 412.0,
        "low": 406.0,
        "close": 410.0,
        "volume": 1_200.0,
    }

    strategy.on_candle(candle)

    assert calls == [strategy.symbol]
    stage = strategy._stage_cache["ORB5"]
    assert stage.candles_processed == 1
    assert stage.last_metrics
