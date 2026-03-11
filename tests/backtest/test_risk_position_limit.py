from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from src.backtest_service.config import BacktestServiceSettings
from src.backtest_service.repository import BacktestRepository, _BacktestOrdersAdapter
from src.backtest_service.schemas import OrderSubmissionRequest
from src.common.orders import OrderSide
from src.risk.engine import OrderEvaluationContext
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
