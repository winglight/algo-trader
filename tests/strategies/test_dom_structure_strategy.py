from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.strategy.exit import ExitConfig, ExitMode
from src.strategies.dom_structure_strategy import DomStructureStrategy


@pytest.mark.asyncio
async def test_opposite_signal_emits_close_position_when_managed_exit_enabled() -> None:
    strategy = DomStructureStrategy(name="Dom1", symbol="M2K")
    strategy.active = True
    strategy.exit_config = ExitConfig(mode=ExitMode.FIXED_RR, risk_amount=1.0, rr_ratio=2.0)
    strategy._adaptive_threshold = SimpleNamespace(
        volatility_scale=1.0,
        volatility=0.1,
        classify_regime=lambda **_: "normal",
    )
    strategy._telemetry_record_snapshot = lambda *_args, **_kwargs: None
    strategy._telemetry_record_threshold_hit = lambda *_args, **_kwargs: None
    strategy._telemetry_record_signal = lambda *_args, **_kwargs: None
    strategy._telemetry_status = lambda *_args, **_kwargs: None
    strategy._telemetry_log = lambda *_args, **_kwargs: None
    strategy._check_and_execute_exit_dom = lambda *_args, **_kwargs: None
    strategy._extract_mid_price = lambda *_args, **_kwargs: 100.0
    strategy._compute_imbalance = lambda *_args, **_kwargs: (5.0, 10.0, 5.0)
    strategy._compute_spread = lambda *_args, **_kwargs: 0.25
    strategy._update_structure = lambda *_args, **_kwargs: None
    strategy._structure_extremes = lambda: (99.0, 101.0)
    strategy._detect_zone = lambda *_args, **_kwargs: "support"
    strategy._trend_score = lambda *_args, **_kwargs: 1.0
    strategy._compute_momentum = lambda *_args, **_kwargs: 0.5
    strategy._update_metrics = lambda *_args, **_kwargs: {
        "obi": 0.65,
        "ofi": 7.0,
        "stacking_intensity_buy": 20.0,
        "imbalance_ratio": 0.5,
        "fake_breakout_prob": 0.1,
    }
    strategy._evaluate_conditions = lambda **_kwargs: {"one": True, "two": True, "three": True}
    strategy._resolve_regime_settings = lambda *_args, **_kwargs: {
        "required_hits": 3,
        "cooldown_seconds": 15.0,
        "default_quantity": 1.0,
    }
    strategy._compute_quantity_scale = lambda *_args, **_kwargs: 1.0
    strategy._compute_cooldown_scale = lambda *_args, **_kwargs: 1.0
    strategy._resolve_side = lambda *_args, **_kwargs: "BUY"

    async def current_position() -> float:
        return -1.0

    async def unexpected_risk_check(*_args, **_kwargs) -> tuple[bool, str | None]:
        raise AssertionError("opposite-side close should bypass entry risk checks")

    async def dispatch_signal(*_args, **_kwargs) -> None:
        return None

    strategy.current_position = current_position
    strategy._passes_risk = unexpected_risk_check
    strategy._dispatch_signal_event = dispatch_signal

    snapshot = SimpleNamespace(
        symbol="M2K",
        received_at=datetime(2026, 3, 2, 4, 6, 11, tzinfo=timezone.utc),
        metadata={},
    )

    await strategy._on_dom_snapshot(snapshot)

    assert len(strategy._signals) == 1
    signal = strategy._signals[0]
    assert signal.side == "BUY"
    assert signal.metadata["close_position"] is True
    assert signal.metadata["exit_intent"] == "reverse_signal"
