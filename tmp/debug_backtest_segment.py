from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pyarrow.parquet as pq

from src.backtest_service.config import BacktestServiceSettings
from src.backtest_service.repository import BacktestRepository
from src.backtest_service.schemas import BacktestRunRequest


async def main() -> None:
    repo = BacktestRepository(
        BacktestServiceSettings(
            market_data_root="data/market-data",
            feature_cache_root="data/backtest-cache",
            log_dir="logs/backtest_service",
        )
    )
    request = BacktestRunRequest.model_validate(
        {
            "strategy_name": "Momentum",
            "symbols": ["MNQ"],
            "timeframe": "5m",
            "start_time": "2023-12-31T16:00:00Z",
            "end_time": "2024-01-15T16:00:00Z",
            "exit_profile": "atr",
            "use_precomputed": True,
            "parameters": {"atr_period": 14, "atr_mult": 2, "default_quantity": 1, "allow_add_ons": True},
        }
    )
    session = await repo._build_playback_session(
        run_id="debug_segment",
        request=request,
        symbols=["MNQ"],
        timeframe="5m",
        log_path=Path("logs/backtest_service/debug_segment.jsonl"),
    )
    strategy = session["runner"]._manager.get(session["strategy_name"])
    rows = pq.read_table(
        Path("data/backtest-cache/momentum/MNQ/features_6f7d81958d4a3163944b1e9e.parquet")
    ).to_pylist()
    subset = [
        row
        for row in rows
        if datetime(2024, 1, 4, 8, 50, tzinfo=timezone.utc)
        <= row["end"]
        <= datetime(2024, 1, 15, 16, 0, tzinfo=timezone.utc)
    ]
    print("subset", len(subset))

    checkpoints = {
        "2024-01-04T08:55:00+00:00",
        "2024-01-04T09:00:00+00:00",
        "2024-01-10T14:00:00+00:00",
        "2024-01-12T14:00:00+00:00",
        "2024-01-15T15:55:00+00:00",
    }

    for row in subset:
        candle = repo._normalize_precomputed_momentum_candle(row)
        ts = candle["end"]
        repo._set_simulated_time(ts)
        strategy._five_ema_values[21] = candle.get("ema21")
        strategy._five_ema_values[50] = candle.get("ema50")
        strategy._five_ema_values[200] = candle.get("ema200")
        strategy._candles_since_touch_long = candle.get("candles_since_touch_long")
        strategy._candles_since_touch_short = candle.get("candles_since_touch_short")
        strategy._hourly_bias_value = candle.get("hourly_bias") or strategy._hourly_bias_value
        strategy._maybe_execute_base_exit(candle)
        ema21 = repo._safe_float(candle.get("ema21"))
        ema50 = repo._safe_float(candle.get("ema50"))
        ema200 = repo._safe_float(candle.get("ema200"))
        rsi_value = candle.get("rsi14")
        if candle.get("hourly_bias") == "long":
            strategy._evaluate_long(candle, ema21, ema50, ema200, rsi_value, allow_order=True)
            strategy._evaluate_short(candle, ema21, ema50, ema200, rsi_value, allow_order=False)
        elif candle.get("hourly_bias") == "short":
            strategy._evaluate_short(candle, ema21, ema50, ema200, rsi_value, allow_order=True)
            strategy._evaluate_long(candle, ema21, ema50, ema200, rsi_value, allow_order=False)

        orders = await strategy.generate_orders()
        if orders:
            print("orders", ts.isoformat(), orders)
            for handler in list(getattr(session["runner"], "_order_handlers", [])):
                await handler(strategy, list(orders))
            repo._sync_strategy_position_state(strategy, "MNQ")

        await repo._update_risk_position_state(
            session["risk_service"],
            session["state_store"],
            "MNQ",
            atr_value=None,
        )
        repo._sync_strategy_position_state(strategy, "MNQ")

        if ts.isoformat() in checkpoints:
            print(
                "state",
                ts.isoformat(),
                {
                    "position": getattr(strategy, "_position", None),
                    "entry_price": getattr(strategy, "_entry_price", None),
                    "active_exit_entry_price": getattr(strategy, "_active_exit_entry_price", None),
                    "active_stop_loss": getattr(strategy, "_active_stop_loss", None),
                    "active_take_profit": getattr(strategy, "_active_take_profit", None),
                    "base_exit_dispatched": getattr(strategy, "_base_exit_dispatched", None),
                    "pending_orders": len(list(getattr(strategy, "_pending_orders", []))),
                    "repo_orders": len(repo._orders),
                },
            )

    print("final_orders", [(item.side, item.notes, item.updated_at.isoformat()) for item in repo._orders])


if __name__ == "__main__":
    asyncio.run(main())
