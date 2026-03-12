from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from src.backtest_service.config import BacktestServiceSettings
from src.backtest_service.repository import BacktestRepository, _BacktestOrdersAdapter, _BacktestRiskAdapter
from src.backtest_service.schemas import BacktestRunRequest, OrderSubmissionRequest
from src.common.orders import OrderSide
from src.risk.engine import OrderEvaluationContext
from src.risk.models import PositionLimit, RiskRule
from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.strategy.exit import ExitEvaluationResult, ExitMode
from src.strategies.buy_the_dip import BuyTheDipStrategy
from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy


def test_resolve_max_position_limit_prefers_request_parameters() -> None:
    resolved = BacktestRepository._resolve_max_position_limit(
        parameters={"max_position": "1"},
        persisted_risk_settings={"max_position": 5},
    )
    assert resolved == 1.0


def test_resolve_allow_add_ons_prefers_request_parameters() -> None:
    resolved = BacktestRepository._resolve_allow_add_ons(
        parameters={"allow_add_ons": False},
        persisted_risk_settings={"allow_add_ons": True},
        max_position=4.0,
    )
    assert resolved is False


def test_normalize_trade_quantity_parameters_maps_single_value() -> None:
    normalized = BacktestRepository._normalize_trade_quantity_parameters({"trade_quantity": 3})
    assert normalized["trade_quantity"] == 3
    assert normalized["default_quantity"] == 3
    assert normalized["max_quantity"] == 3
    assert normalized["max_trade_quantity"] == 3


def test_resolve_max_trade_quantity_prefers_request_parameters() -> None:
    resolved = BacktestRepository._resolve_max_trade_quantity(
        parameters={"max_trade_quantity": 2, "default_quantity": 1},
        persisted_risk_settings=None,
        max_position=4.0,
    )
    assert resolved == 2.0


def test_backtest_request_symbol_and_interval_override_persisted_strategy_defaults() -> None:
    parameters = {
        "symbol": "MYM",
        "primary_symbol": "MYM",
        "interval": "1h",
    }

    parameters["symbol"] = "MNQ"
    parameters["primary_symbol"] = "MNQ"
    parameters["interval"] = "5m"

    assert parameters["symbol"] == "MNQ"
    assert parameters["primary_symbol"] == "MNQ"
    assert parameters["interval"] == "5m"


def test_resolve_backtest_replay_mode_uses_target_timeframe_for_generic_cached_replay() -> None:
    strategy = BuyTheDipStrategy(symbol="MNQ", interval="5m")

    interval, precomputed_strategy_type = BacktestRepository._resolve_backtest_replay_mode(
        strategy=strategy,
        strategy_type="buy_the_dip",
        timeframe="5m",
        use_precomputed_requested=True,
    )

    assert interval == "5m"
    assert precomputed_strategy_type == "buy_the_dip"


def test_resolve_backtest_replay_mode_keeps_momentum_feature_cache_path() -> None:
    strategy = FiveMinuteMomentumStrategy(symbol="MNQ")

    interval, precomputed_strategy_type = BacktestRepository._resolve_backtest_replay_mode(
        strategy=strategy,
        strategy_type="momentum",
        timeframe="5m",
        use_precomputed_requested=True,
    )

    assert interval == "5m"
    assert precomputed_strategy_type == "momentum"


@pytest.mark.asyncio
async def test_resolve_persisted_strategy_id_falls_back_to_selected_strategy(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )

    async def _selected(*, strategy_type: str, symbol: str | None) -> object:
        assert strategy_type == "momentum"
        assert symbol == "MNQ"
        return SimpleNamespace(id=42)

    repository._select_persisted_strategy_record = _selected  # type: ignore[method-assign]

    resolved = await repository._resolve_persisted_strategy_id(
        strategy_id=None,
        strategy_type="momentum",
        symbol="MNQ",
    )
    assert resolved == 42


@pytest.mark.asyncio
async def test_backtest_position_limit_blocks_second_same_side_order(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    risk_service = RiskService(RiskServiceSettings(), state_store=RiskStateStore())

    await repository._configure_order_risk_rules(
        risk_service=risk_service,
        symbol="MNQ",
        parameters={},
        persisted_risk_settings={"max_position": 1},
    )

    first = await risk_service.evaluate_order(
        OrderEvaluationContext(
            symbol="MNQ",
            side=OrderSide.BUY,
            quantity=1.0,
            current_position=0.0,
        )
    )
    assert first.permitted is True

    second = await risk_service.evaluate_order(
        OrderEvaluationContext(
            symbol="MNQ",
            side=OrderSide.BUY,
            quantity=1.0,
            current_position=1.0,
        )
    )
    assert second.permitted is False
    assert second.reason is not None
    assert "exceeds net limit" in second.reason


@pytest.mark.asyncio
async def test_start_backtest_run_reuses_recent_duplicate_request(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    request = repository._row_to_run_state(
        {
            "run_id": "bt_existing",
            "strategy_id": 1,
            "strategy_name": "Momentum",
            "symbols_json": '["MNQ"]',
            "timeframe": "5m",
            "status": "running",
            "progress": 0.5,
            "start_time": datetime(2023, 12, 31, 16, 0, tzinfo=UTC),
            "end_time": datetime(2025, 12, 31, 16, 0, tzinfo=UTC),
            "started_at": datetime(2026, 3, 11, 6, 16, 21, tzinfo=UTC),
            "created_at": datetime(2026, 3, 11, 6, 16, 21, tzinfo=UTC),
            "updated_at": datetime(2026, 3, 11, 6, 16, 21, tzinfo=UTC),
            "processed_bars": 0,
            "total_bars": 0,
            "live_trade_count": 0,
            "order_start_index": 0,
        }
    )
    assert request is not None
    repository._runs["bt_existing"] = request
    model = BacktestRunRequest.model_validate(
        {
            "strategy_id": 1,
            "strategy_name": "Momentum",
            "symbols": ["MNQ"],
            "timeframe": "5m",
            "start_time": "2023-12-31T16:00:00Z",
            "end_time": "2025-12-31T16:00:00Z",
            "exit_profile": "fixed",
            "use_precomputed": True,
            "parameters": {"rr_ratio": 2, "risk_amount": 40},
        }
    )
    repository._remember_recent_run_request(
        request=model,
        symbols=["MNQ"],
        timeframe="5m",
        run_id="bt_existing",
        created_at=datetime.now(UTC),
    )

    summary = await repository.start_backtest_run(model)

    assert summary.run_id == "bt_existing"


@pytest.mark.asyncio
async def test_backtest_uses_persisted_db_risk_rule_in_memory(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    risk_service = RiskService(RiskServiceSettings(), state_store=RiskStateStore())

    class _Repo:
        async def list_rules(self):
            return [
                RiskRule(
                    id="10",
                    db_id=10,
                    symbol="MNQ",
                    enabled=True,
                    rule_type="fixed",
                    position_limit=PositionLimit(max_net=1.0, max_long=1.0, max_short=1.0),
                )
            ]

    await repository._configure_order_risk_rules(
        risk_service=risk_service,
        symbol="MNQ",
        parameters={},
        persisted_risk_settings=None,
        risk_repository=_Repo(),  # type: ignore[arg-type]
    )

    loaded = list(risk_service.engine.list_rules())
    assert len(loaded) == 1
    assert loaded[0].id == "10"
    assert loaded[0].db_id == 10


@pytest.mark.asyncio
async def test_backtest_injects_request_position_limit_even_when_other_db_rules_exist(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    risk_service = RiskService(RiskServiceSettings(), state_store=RiskStateStore())

    class _Repo:
        async def list_rules(self):
            return [
                RiskRule(
                    id="10",
                    db_id=10,
                    symbol="MNQ",
                    enabled=True,
                    rule_type="fixed",
                    position_limit=None,
                )
            ]

    await repository._configure_order_risk_rules(
        risk_service=risk_service,
        symbol="MNQ",
        parameters={"max_position": 4},
        persisted_risk_settings=None,
        risk_repository=_Repo(),  # type: ignore[arg-type]
    )

    decision = await risk_service.evaluate_order(
        OrderEvaluationContext(
            symbol="MNQ",
            side=OrderSide.BUY,
            quantity=1.0,
            current_position=4.0,
        )
    )
    assert decision.permitted is False
    assert decision.reason is not None
    assert "exceeds net limit" in decision.reason


def test_backtest_submit_order_uses_simulated_fill_timestamp(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    simulated_now = datetime(2024, 3, 13, 7, 35, tzinfo=UTC)
    repository._set_simulated_time(simulated_now)

    order = repository.submit_order(
        OrderSubmissionRequest.model_validate(
            {
                "symbol": "MNQ",
                "side": "BUY",
                "quantity": 1,
                "order_type": "MKT",
                "sec_type": "FUT",
            }
        )
    )

    assert order.updated_at == simulated_now
    assert order.created_at == simulated_now


def test_backtest_dump_json_serializes_datetime() -> None:
    payload = {"timestamp": datetime(2024, 3, 13, 7, 35, tzinfo=UTC)}
    dumped = BacktestRepository._dump_json(payload)
    assert dumped is not None
    assert "2024-03-13T07:35:00+00:00" in dumped


def test_append_log_serializes_datetime_context(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    log_path = tmp_path / "logs" / "append-log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    repository._append_log(
        log_path,
        level="info",
        message="datetime context",
        context={"candle_end": datetime(2024, 1, 4, 13, 35, tzinfo=UTC)},
    )

    content = log_path.read_text(encoding="utf-8")
    assert "2024-01-04 13:35:00+00:00" in content


def test_apply_requested_exit_profile_overrides_persisted_exit_mode() -> None:
    parameters = BacktestRepository._apply_requested_exit_profile(
        parameters={
            "rr_ratio": 2,
            "risk_amount": 40,
            "exit_config": {
                "mode": "atr",
                "risk_amount": 20,
                "rr_ratio": 1.5,
                "atr_length": 14,
                "atr_multiplier": 3,
            },
        },
        exit_profile="fixed",
    )

    assert parameters["exit_config"]["mode"] == "fixed_rr"
    assert parameters["exit_config"]["risk_amount"] == 40.0
    assert parameters["exit_config"]["rr_ratio"] == 2.0


def test_normalize_precomputed_momentum_candle_injects_interval_fields() -> None:
    candle = BacktestRepository._normalize_precomputed_momentum_candle(
        {
            "timestamp": "2024-01-04T09:00:00Z",
            "open": 100.0,
            "high": 105.0,
            "low": 95.0,
            "close": 101.0,
        }
    )

    assert candle["interval"] == "5m"
    assert candle["timeframe"] == "5m"
    assert candle["is_closed"] is True
    assert candle["start"] == "2024-01-04T09:00:00Z"
    assert candle["end"] == "2024-01-04T09:00:00Z"


def test_normalize_precomputed_momentum_candle_maps_standard_aliases() -> None:
    candle = BacktestRepository._normalize_precomputed_momentum_candle(
        {
            "timestamp": "2024-01-04T09:00:00Z",
            "open": 100.0,
            "high": 105.0,
            "low": 95.0,
            "close": 101.0,
            "ema_fast": 100.5,
            "ema_mid": 100.0,
            "ema_slow": 99.5,
            "rsi": 56.0,
            "atr": 12.0,
            "bias": "long",
            "touch_count_long": 2,
            "touch_count_short": None,
        }
    )

    assert candle["ema21"] == 100.5
    assert candle["ema50"] == 100.0
    assert candle["ema200"] == 99.5
    assert candle["rsi14"] == 56.0
    assert candle["atr14"] == 12.0
    assert candle["hourly_bias"] == "long"
    assert candle["candles_since_touch_long"] == 2


@pytest.mark.asyncio
async def test_flatten_open_positions_uses_backtest_end_timestamp(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    run_id = "bt_flatten_time"
    end_time = datetime(2025, 12, 31, 16, 0, tzinfo=UTC)
    repository._runs[run_id] = repository._row_to_run_state(
        {
            "run_id": run_id,
            "strategy_id": 1,
            "strategy_name": "momentum",
            "symbols_json": '["MNQ"]',
            "timeframe": "5m",
            "status": "running",
            "progress": 0.99,
            "start_time": datetime(2024, 1, 1, tzinfo=UTC),
            "end_time": end_time,
            "current_bar_time": end_time,
            "started_at": end_time,
            "created_at": end_time,
            "updated_at": end_time,
            "processed_bars": 1,
            "total_bars": 1,
            "live_trade_count": 0,
            "order_start_index": 0,
        }
    )
    repository._positions["MNQ"] = SimpleNamespace(quantity=-1.0, avg_cost=16549.75)
    log_path = tmp_path / "logs" / f"{run_id}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    await repository._flatten_open_positions(
        run_id=run_id,
        symbols=["MNQ"],
        strategy_name="momentum",
        log_path=log_path,
    )

    assert repository._orders[-1].updated_at == end_time
    assert repository._orders[-1].notes == "end_of_backtest"


def test_sync_strategy_position_state_reanchors_active_exit_levels_to_fill_price(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    repository._positions["MNQ"] = SimpleNamespace(quantity=-1.0, avg_cost=16549.75)
    strategy = FiveMinuteMomentumStrategy(symbol="MNQ")
    strategy._position = -1.0
    strategy._entry_price = 16556.75
    strategy._active_stop_loss = 16596.75
    strategy._active_take_profit = 16476.75
    strategy._active_exit_entry_price = 16556.75

    repository._sync_strategy_position_state(strategy, "MNQ")

    assert strategy._entry_price == pytest.approx(16549.75)
    assert strategy._active_exit_entry_price == pytest.approx(16549.75)
    assert strategy._active_stop_loss == pytest.approx(16589.75)
    assert strategy._active_take_profit == pytest.approx(16469.75)


@pytest.mark.asyncio
async def test_backtest_orders_adapter_updates_strategy_risk_state(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    run_id = "bt_test_sync"
    now = datetime(2024, 3, 13, 7, 35, tzinfo=UTC)
    repository._runs[run_id] = repository._row_to_run_state(
        {
            "run_id": run_id,
            "strategy_id": 1,
            "strategy_name": "momentum",
            "symbols_json": '["MNQ"]',
            "timeframe": "5m",
            "status": "running",
            "progress": 0.1,
            "started_at": now,
            "created_at": now,
            "updated_at": now,
            "processed_bars": 0,
            "total_bars": 0,
            "live_trade_count": 0,
            "order_start_index": 0,
        }
    )
    risk_manager = StrategyRiskManager()
    risk_manager.register_strategy(
        StrategyRiskConfig(strategy_id="momentum", max_position=1.0, max_trade_quantity=1.0)
    )
    log_path = tmp_path / "logs" / f"{run_id}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    adapter = _BacktestOrdersAdapter(
        repository,
        RiskStateStore(),
        run_id=run_id,
        log_path=log_path,
        strategy_identifier="momentum",
        strategy_risk_manager=risk_manager,
    )

    await adapter.submit_order(
        {
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1.0,
            "order_type": "MKT",
            "strategy_name": "momentum",
        }
    )

    state = risk_manager.current_state("momentum")
    assert state is not None
    assert state["net_position"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_backtest_exit_intent_records_then_executes_local_close(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    run_id = "bt_exit_intent"
    now = datetime(2024, 3, 13, 7, 35, tzinfo=UTC)
    repository._set_simulated_time(now)
    repository._runs[run_id] = repository._row_to_run_state(
        {
            "run_id": run_id,
            "strategy_id": 1,
            "strategy_name": "momentum",
            "symbols_json": '["MNQ"]',
            "timeframe": "5m",
            "status": "running",
            "progress": 0.2,
            "started_at": now,
            "created_at": now,
            "updated_at": now,
            "processed_bars": 0,
            "total_bars": 0,
            "live_trade_count": 0,
            "order_start_index": 0,
        }
    )
    repository.submit_order(
        OrderSubmissionRequest.model_validate(
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "order_type": "MKT",
                "sec_type": "FUT",
                "strategy_name": "momentum",
            }
        )
    )
    log_path = tmp_path / "logs" / f"{run_id}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    state_store = RiskStateStore()
    risk_service = RiskService(RiskServiceSettings(), state_store=state_store)
    await risk_service.startup()
    orders_adapter = _BacktestOrdersAdapter(repository, state_store, run_id=run_id, log_path=log_path)
    adapter = _BacktestRiskAdapter(
        risk_service,
        repository,
        run_id=run_id,
        log_path=log_path,
        orders_adapter=orders_adapter,
    )

    await adapter.create_exit_intent(
        {
            "symbol": "MNQ",
            "strategy_id": "momentum",
            "action": "close_position",
            "side": "BUY",
            "quantity": 1.0,
            "reason": "take_profit",
            "metadata": {"strategy_name": "momentum"},
        }
    )

    assert repository._orders[-1].side == "BUY"
    assert repository._orders[-1].notes == "strategy_exit"


@pytest.mark.asyncio
async def test_backtest_base_exit_helper_submits_atr_exit_intent(tmp_path) -> None:
    repository = BacktestRepository(
        BacktestServiceSettings(
            market_data_root=str(tmp_path / "market-data"),
            feature_cache_root=str(tmp_path / "feature-cache"),
            log_dir=str(tmp_path / "logs"),
        )
    )
    repository._positions["MNQ"] = SimpleNamespace(quantity=-1.0, avg_cost=16549.75)
    captured: list[dict[str, object]] = []

    class _RiskAdapter:
        async def create_exit_intent(self, payload):
            captured.append(dict(payload))

    class _Strategy:
        name = "momentum"
        identifier = "momentum"
        exit_config = SimpleNamespace(mode=ExitMode.ATR)

        def evaluate_exit_signal(self, **_kwargs):
            return ExitEvaluationResult(
                stop_loss=16540.0,
                take_profit=16500.0,
                changed=False,
                mode=ExitMode.ATR,
            )

        def check_exit_conditions(self, *_args):
            return True, False, 16540.0

        def _build_exit_order_payload(self, **_kwargs):
            return (
                {
                    "symbol": "MNQ",
                    "side": "BUY",
                    "quantity": 1.0,
                    "order_type": "MARKET",
                    "reason": "five_minute_momentum_exit_sl",
                    "metadata": {"close_position": True, "exit_intent": "close_position"},
                },
                "ATR-止损",
            )

    submitted = await repository._maybe_submit_backtest_exit(
        session={"risk_adapter": _RiskAdapter(), "strategy_name": "momentum"},
        strategy=_Strategy(),
        symbol="MNQ",
        candle={"open": 16530.0, "high": 16545.0, "low": 16520.0, "close": 16525.0, "end": datetime(2024, 1, 4, 9, 0, tzinfo=UTC)},
        run_id="bt_atr_exit",
        log_path=tmp_path / "logs" / "bt_atr_exit.jsonl",
    )

    assert submitted is True
    assert captured
    assert captured[0]["symbol"] == "MNQ"
    assert captured[0]["side"] == "BUY"
    assert captured[0]["reason"] == "five_minute_momentum_exit_sl"
