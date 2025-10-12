from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from src.dom import (
    DomCacheManager,
    DomDepthUpdate,
    DomLevel,
    DomOptimizationOrchestrator,
    DomParameterTuner,
    DomService,
)


class DummyDepthSubscriber:
    async def subscribe(self, symbol, callback):  # pragma: no cover - behaviour unused
        return None

    async def unsubscribe(self, symbol):  # pragma: no cover - behaviour unused
        return None


def _make_update(symbol: str, timestamp: datetime, metrics: dict[str, float | int | bool]) -> DomDepthUpdate:
    level_bid = DomLevel(price=Decimal("100.0"), size=Decimal("10"))
    level_ask = DomLevel(price=Decimal("100.5"), size=Decimal("10"))
    return DomDepthUpdate(
        symbol=symbol,
        bids=(level_bid,),
        asks=(level_ask,),
        received_at=timestamp,
        metadata={"metrics": metrics},
    )


def _build_service(tmp_path) -> tuple[DomService, DomCacheManager]:
    cache = DomCacheManager(base_dir=tmp_path)
    service = DomService(
        depth_subscriber=DummyDepthSubscriber(),
        cache=cache,
        parameter_tuner=DomParameterTuner(),
    )
    return service, cache


def test_run_optimization_applies_thresholds(tmp_path) -> None:
    service, cache = _build_service(tmp_path)
    orchestrator = DomOptimizationOrchestrator(service, cache=cache, auto_start=False)

    base_thresholds = service.get_tuner_base_thresholds()
    default_long_obi = base_thresholds["long"]["obi"]

    now = datetime.now(timezone.utc)
    cache.apply_update(
        _make_update(
            "ES",
            now,
            {
                "signal_type": "long",
                "outcome": 1,
                "obi5": 0.7,
                "ofi": 12.0,
            },
        )
    )
    cache.apply_update(
        _make_update(
            "ES",
            now + timedelta(seconds=10),
            {
                "signal_type": "long",
                "outcome": 0,
                "obi5": 0.65,
                "ofi": 6.0,
            },
        )
    )
    cache.apply_update(
        _make_update(
            "ES",
            now + timedelta(seconds=20),
            {
                "signal_type": "long",
                "outcome": 0,
                "obi5": 0.66,
                "ofi": 11.0,
            },
        )
    )

    result = orchestrator.run_optimization(
        "ES",
        apply_updates=True,
        min_signals=1,
        obi_candidates=[0.6, 0.7],
        ofi_candidates=[5.0, 10.0],
    )

    updated_thresholds = service.get_tuner_base_thresholds()
    assert result["applied"] is True
    assert updated_thresholds["long"]["obi"] >= max(default_long_obi, 0.7)
    assert result["evaluated_records"] == 3
    orchestrator.shutdown()


def test_run_optimization_skips_when_minimum_not_met(tmp_path) -> None:
    service, cache = _build_service(tmp_path)
    orchestrator = DomOptimizationOrchestrator(service, cache=cache, auto_start=False)

    original_thresholds = service.get_tuner_base_thresholds()

    now = datetime.now(timezone.utc)
    cache.apply_update(
        _make_update(
            "ES",
            now,
            {
                "signal_type": "long",
                "outcome": 1,
                "obi5": 0.72,
                "ofi": 11.0,
            },
        )
    )

    result = orchestrator.run_optimization(
        "ES",
        apply_updates=True,
        min_signals=3,
        obi_candidates=[0.6, 0.7],
        ofi_candidates=[5.0, 10.0],
    )

    assert result["applied"] is False
    assert service.get_tuner_base_thresholds() == original_thresholds
    orchestrator.shutdown()


def test_schedule_configuration_and_execution(tmp_path) -> None:
    service, cache = _build_service(tmp_path)
    orchestrator = DomOptimizationOrchestrator(service, cache=cache, auto_start=False)

    now = datetime.now(timezone.utc)
    cache.apply_update(
        _make_update(
            "ES",
            now,
            {
                "signal_type": "long",
                "outcome": 1,
                "obi5": 0.75,
                "ofi": 15.0,
            },
        )
    )
    cache.apply_update(
        _make_update(
            "ES",
            now + timedelta(seconds=15),
            {
                "signal_type": "long",
                "outcome": 1,
                "obi5": 0.78,
                "ofi": 17.0,
            },
        )
    )

    status = orchestrator.configure_schedule(
        enabled=True,
        interval_minutes=1,
        symbol="ES",
        lookback_minutes=5,
        min_signals=1,
    )

    assert status["schedule"]["enabled"] is True
    assert status["plan"]["symbol"] == "ES"

    next_run_iso = status["next_run_at"]
    assert next_run_iso is not None
    next_run = datetime.fromisoformat(next_run_iso)

    result = orchestrator.run_scheduled_once(
        reference_time=next_run + timedelta(minutes=1)
    )

    assert result is not None
    assert result["symbol"] == "ES"
    assert orchestrator.get_status()["last_result"]["symbol"] == "ES"
    orchestrator.shutdown()
