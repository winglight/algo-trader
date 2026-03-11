from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from src.backtest_service.config import BacktestServiceSettings
from src.backtest_service.repository import BacktestRepository, _BacktestOrdersAdapter
from src.backtest_service.schemas import OrderSubmissionRequest
from src.common.orders import OrderSide
from src.risk.engine import OrderEvaluationContext
from src.risk.models import PositionLimit, RiskRule
from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore


def test_resolve_max_position_limit_prefers_request_parameters() -> None:
    resolved = BacktestRepository._resolve_max_position_limit(
        parameters={"max_position": "1"},
        persisted_risk_settings={"max_position": 5},
    )
    assert resolved == 1.0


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
