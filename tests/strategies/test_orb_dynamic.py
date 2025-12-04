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
server_market_data.MarketDataServiceResponseError = type(
    "MarketDataServiceResponseError", (Exception,), {}
)
server_market_data.MarketDataServiceUnavailable = type(
    "MarketDataServiceUnavailable", (Exception,), {}
)
server_market_data.MarketDataSubscriptionStartRequest = object
server_market_data.MarketDataSubscriptionStopRequest = object
server_module.market_data = server_market_data
sys.modules["src.server.market_data"] = server_market_data


# Clean up stubbed server modules to avoid leaking into other tests
try:
    del sys.modules["src.server.market_data"]
except Exception:
    pass
try:
    del sys.modules["src.server"]
except Exception:
    pass


def test_dynamic_orb_on_candle_uses_position_provider() -> None:
    from src.strategies.orb_dynamic import DynamicORBStrategy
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


def test_stage_volume_ratio_zero_volume() -> None:
    from src.strategies.orb_dynamic import ORBStageState
    stage = ORBStageState(name="ORB5", minutes=5, candles_required=1)
    stage.total_volume = 0.0
    stage.candles_processed = 2

    changed = stage.update_indicators(atr=None, avg_volume=125.0)

    assert changed
    assert stage.volume_ratio == 0.0


def test_publish_stage_update_reports_zero_volume_ratio() -> None:
    from src.strategies.orb_dynamic import DynamicORBStrategy
    strategy = DynamicORBStrategy()

    telemetry_calls: list[tuple[str, dict[str, object]]] = []

    strategy._telemetry_log = lambda *args, **kwargs: None  # type: ignore[assignment]

    def fake_update_phase_metrics(
        phase: str, metrics: dict[str, object], **extra: object
    ) -> None:
        combined = dict(metrics)
        combined.update(extra)
        telemetry_calls.append((phase, combined))

    strategy._telemetry_update_phase_metrics = fake_update_phase_metrics  # type: ignore[assignment]

    stage = strategy._stage_cache["ORB5"]
    stage.total_volume = 0.0
    stage.candles_processed = stage.candles_required
    stage.completed_at = datetime(2024, 1, 2, 9, 35, tzinfo=timezone.utc)

    stage_changed = stage.update_indicators(atr=None, avg_volume=150.0)

    assert stage_changed
    assert stage.volume_ratio == 0.0

    strategy._publish_stage_update(
        stage,
        datetime(2024, 1, 2, 9, 40, tzinfo=timezone.utc),
        position_open=False,
    )

    assert telemetry_calls
    phase, snapshot = telemetry_calls[-1]
    assert phase == strategy._PHASE_AGGREGATION
    assert snapshot[f"{stage.name}.volume_ratio"] == 0.0
    assert snapshot["stage"] == stage.name
    assert snapshot["pipeline_status"] == "awaiting_breakout"
    assert "stage_cache" in snapshot
    stage_cache_entry = snapshot["stage_cache"][0]
    assert stage_cache_entry["stage"] == stage.name
    assert stage_cache_entry["candles_processed"] == stage.candles_processed
    assert stage.last_metrics == snapshot


def test_publish_stage_update_skips_indicator_only_logs() -> None:
    from src.strategies.orb_dynamic import DynamicORBStrategy
    strategy = DynamicORBStrategy()

    log_calls: list[dict[str, object]] = []
    telemetry_calls: list[tuple[str, dict[str, object]]] = []

    def fake_log(
        message: str,
        *,
        phase: str,
        deduplicate: bool,
        details: dict[str, object],
    ) -> None:
        log_calls.append({"message": message, "details": dict(details)})

    def fake_update_phase_metrics(
        phase: str, metrics: dict[str, object], **extra: object
    ) -> None:
        combined = dict(metrics)
        combined.update(extra)
        telemetry_calls.append((phase, combined))

    strategy._telemetry_log = fake_log  # type: ignore[assignment]
    strategy._telemetry_update_phase_metrics = fake_update_phase_metrics  # type: ignore[assignment]

    stage = strategy._stage_cache["ORB5"]
    stage.range_high = 410.0
    stage.range_low = 405.0
    stage.candles_processed = stage.candles_required
    stage.completed_at = datetime(2024, 1, 2, 9, 35, tzinfo=timezone.utc)
    stage.breakout_up = 1
    stage.atr_ratio = 1.0
    stage.volume_ratio = 1.0

    strategy._publish_stage_update(
        stage,
        datetime(2024, 1, 2, 9, 40, tzinfo=timezone.utc),
        position_open=False,
    )

    assert len(log_calls) == 1
    assert telemetry_calls
    first_log = log_calls[0]
    assert first_log["details"]["status_code"] == "stage_completed"
    assert first_log["details"]["cause_code"].endswith("_complete")

    stage.atr_ratio = 1.2
    stage.volume_ratio = 1.1

    strategy._publish_stage_update(
        stage,
        datetime(2024, 1, 2, 9, 45, tzinfo=timezone.utc),
        position_open=False,
    )

    assert len(log_calls) == 1
    assert len(telemetry_calls) == 2

    stage.breakout_up += 1

    strategy._publish_stage_update(
        stage,
        datetime(2024, 1, 2, 9, 50, tzinfo=timezone.utc),
        position_open=False,
    )

    assert len(log_calls) == 2
    assert log_calls[-1]["details"]["breakouts_up"] == stage.breakout_up
    assert log_calls[-1]["details"]["status_code"] == "breakout_up"
    assert log_calls[-1]["details"]["cause_code"].endswith("breakout_up")


def test_publish_stage_update_includes_stage_cache_snapshot() -> None:
    from src.strategies.orb_dynamic import DynamicORBStrategy
    strategy = DynamicORBStrategy()

    telemetry_calls: list[tuple[str, dict[str, object]]] = []

    def fake_update_phase_metrics(
        phase: str, metrics: dict[str, object], **extra: object
    ) -> None:
        combined = dict(metrics)
        combined.update(extra)
        telemetry_calls.append((phase, combined))

    strategy._telemetry_update_phase_metrics = fake_update_phase_metrics  # type: ignore[assignment]

    stage = strategy._stage_cache["ORB15"]
    stage.enabled = False
    stage.candles_processed = stage.candles_required
    stage.completed_at = datetime(2024, 1, 2, 9, 40, tzinfo=timezone.utc)

    strategy._publish_stage_update(
        stage,
        datetime(2024, 1, 2, 9, 45, tzinfo=timezone.utc),
        position_open=False,
    )

    assert telemetry_calls
    phase, metrics = telemetry_calls[-1]
    assert phase == strategy._PHASE_AGGREGATION
    stage_cache = metrics["stage_cache"]
    assert isinstance(stage_cache, list)
    orb15_entry = next(entry for entry in stage_cache if entry.get("stage") == "ORB15")
    assert orb15_entry["enabled"] is False
    assert orb15_entry["minutes"] == stage.minutes


def test_publish_stage_update_logs_on_position_change() -> None:
    from src.strategies.orb_dynamic import DynamicORBStrategy
    strategy = DynamicORBStrategy()

    log_calls: list[dict[str, object]] = []

    def fake_log(
        message: str,
        *,
        phase: str,
        deduplicate: bool,
        details: dict[str, object],
    ) -> None:
        log_calls.append({"message": message, "details": dict(details)})

    strategy._telemetry_log = fake_log  # type: ignore[assignment]

    stage = strategy._stage_cache["ORB5"]
    stage.range_high = 410.0
    stage.range_low = 405.0
    stage.candles_processed = stage.candles_required
    stage.completed_at = datetime(2024, 1, 2, 9, 35, tzinfo=timezone.utc)
    stage.atr_ratio = 1.0
    stage.volume_ratio = 1.0

    strategy._publish_stage_update(
        stage,
        datetime(2024, 1, 2, 9, 40, tzinfo=timezone.utc),
        position_open=False,
    )

    assert len(log_calls) == 1
    assert stage.last_position_open is False

    strategy._publish_stage_update(
        stage,
        datetime(2024, 1, 2, 9, 45, tzinfo=timezone.utc),
        position_open=True,
    )

    assert len(log_calls) == 2
    assert stage.last_position_open is True

    strategy._publish_stage_update(
        stage,
        datetime(2024, 1, 2, 9, 50, tzinfo=timezone.utc),
        position_open=True,
    )

    assert len(log_calls) == 2
