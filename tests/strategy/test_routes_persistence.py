import asyncio
from typing import Any, Mapping
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.orders.models import OrderSide
from src.risk.strategy_manager import StrategyOrderRequest
from src.server.market_data import MarketDataServiceUnavailable
from src.strategy.base import BaseStrategy
from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import StrategyServiceResources
from src.strategy.repository import (
    STRATEGIES_SCHEMA,
    STRATEGY_RISK_SETTINGS_SCHEMA,
    StrategyRepository,
    StrategyRiskSettingsRepository,
)
from src.strategy.routes import include_routes

from tests.orders.schema import orders_schema_sql


class _ManualScannerStrategy(BaseStrategy):
    def __init__(self, name: str, identifier: str) -> None:
        super().__init__(
            name=name,
            description=name,
            enabled=True,
            active=True,
            identifier=identifier,
        )
        self.scanner_spec = {"instrument": "STK"}
        self._run_scan = AsyncMock()

    async def run_scan(
        self,
        *,
        reason: str | None = None,
        triggered_at: object | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        await self._run_scan(
            reason=reason,
            triggered_at=triggered_at,
            metadata=metadata,
        )

    def describe(self) -> dict[str, Any]:
        payload = super().describe()
        payload.setdefault("scanner", {"status": "ok"})
        return payload


def test_strategy_routes_persist_configuration() -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async def _prepare() -> None:
        async with session_factory() as session:
            await session.execute(STRATEGIES_SCHEMA)
            await session.execute(STRATEGY_RISK_SETTINGS_SCHEMA)
            await session.execute(orders_schema_sql())

    asyncio.run(_prepare())

    repository = StrategyRepository(session_factory)
    risk_repository = StrategyRiskSettingsRepository(session_factory)
    resources = StrategyServiceResources(
        repository=repository, risk_repository=risk_repository
    )
    resources.initialise()
    runner = resources.create_runner()

    app = FastAPI()
    include_routes(app)

    app.state.strategy_manager = resources.manager
    app.state.strategy_registry = resources.registry
    app.state.strategy_runner = runner
    app.state.strategy_performance = resources.performance_service
    app.state.strategy_metrics_scheduler = resources.metrics_scheduler
    app.state.strategy_repository = repository
    app.state.strategy_risk_repository = risk_repository
    app.state.strategy_resources = resources

    client = TestClient(app)
    create_payload = {
        "strategy_type": "dom_momentum",
        "title": "DOM Persisted",
        "symbol": "MNQ",
        "instrument": "MNQ",
        "enabled": True,
        "parameters": {"pressure_threshold": 120.0, "order_quantity": 2.0},
        "file_path": "strategies/custom/dom_persisted.py",
    }

    def _fetch_config(record_id: int) -> StrategyConfigModel:
        record = asyncio.run(repository.get_record(record_id))
        assert record is not None
        config = record.to_config()
        assert isinstance(config.id, int)
        assert config.id > 0
        return config

    with client:
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        created_payload = created.json()
        record_id = created_payload["strategy"]["id"]

        stored = _fetch_config(record_id)
        assert isinstance(stored.id, int)
        assert stored.parameters["pressure_threshold"] == 120.0
        assert stored.parameters["symbol"] == "MNQ"
        assert stored.file_path == "strategies/custom/dom_persisted.py"

        update_payload = {
            **create_payload,
            "symbol": "ES",
            "instrument": "ES",
            "parameters": {"pressure_threshold": 150.0, "order_quantity": 3.0},
            "file_path": "strategies/custom/dom_persisted_updated.py",
        }

        updated = client.put(f"/strategies/{record_id}", json=update_payload)
        assert updated.status_code == 200

        stored_after_full_update = _fetch_config(record_id)
        persisted_id = stored_after_full_update.id
        assert stored_after_full_update.parameters["pressure_threshold"] == 150.0
        assert stored_after_full_update.parameters["symbol"] == "ES"
        assert stored_after_full_update.file_path == "strategies/custom/dom_persisted_updated.py"

        update = client.post(
            f"/strategies/{record_id}/parameters",
            json={"parameters": {"order_quantity": 5.0}},
        )
        assert update.status_code == 200

        stored_after_update = _fetch_config(record_id)
        persisted_id = stored_after_update.id
        assert stored_after_update.parameters["order_quantity"] == 5.0

        detail = client.get(f"/strategies/{record_id}")
        assert detail.status_code == 200
        detail_payload = detail.json()
        config_payload = detail_payload["config"]
        assert config_payload["name"] == "DOM Persisted"
        assert isinstance(config_payload["id"], int)
        assert config_payload["id"] == persisted_id
        assert detail_payload["runtime"]["trigger_count"] == stored_after_update.trigger_count
        assert detail_payload["risk"] is None
        assert detail_payload["config"]["file_path"] == "strategies/custom/dom_persisted_updated.py"

        empty_risk = client.get(f"/strategies/{record_id}/risk-settings")
        assert empty_risk.status_code == 200
        assert empty_risk.json()["risk_settings"] is None

        risk_payload = {
            "max_position": 10,
            "forbid_pyramiding": True,
            "loss_threshold": 1500.0,
            "loss_duration_minutes": 20,
            "notify_on_breach": False,
        }

        saved_risk = client.post(
            f"/strategies/{record_id}/risk-settings", json=risk_payload
        )
        assert saved_risk.status_code == 200
        saved_risk_payload = saved_risk.json()["risk_settings"]
        assert isinstance(saved_risk_payload["id"], int)
        assert saved_risk_payload["strategy_id"] == persisted_id
        assert saved_risk_payload["max_position"] == 10
        assert saved_risk_payload["forbid_pyramiding"] is True

        risk_manager = resources.risk_manager
        assert risk_manager is not None
        blocking_decision = risk_manager.assess_order(
            persisted_id,
            StrategyOrderRequest(
                symbol="ES",
                side=OrderSide.BUY,
                quantity=15.0,
                current_position=0.0,
            ),
        )
        assert not blocking_decision.permitted
        assert any(
            violation.code == "max_trade_quantity"
            for violation in blocking_decision.violations
        )
        permitted_decision = risk_manager.assess_order(
            persisted_id,
            StrategyOrderRequest(
                symbol="ES",
                side=OrderSide.BUY,
                quantity=5.0,
                current_position=0.0,
            ),
        )
        assert permitted_decision.permitted

        fetched_risk = client.get(f"/strategies/{record_id}/risk-settings")
        assert fetched_risk.status_code == 200
        fetched_payload = fetched_risk.json()["risk_settings"]
        assert fetched_payload["strategy_id"] == persisted_id
        assert fetched_payload["loss_duration_minutes"] == 20

        schedule_payload = {
            "skip_weekends": False,
            "windows": [{"start": "09:00:00", "end": "10:00:00"}],
        }
        schedule = client.post(
            f"/strategies/{record_id}/schedule",
            json=schedule_payload,
        )
        assert schedule.status_code == 200

        stored_after_schedule = _fetch_config(record_id)
        persisted_id = stored_after_schedule.id
        assert stored_after_schedule.schedule is not None
        assert stored_after_schedule.schedule.skip_weekends is False
        assert stored_after_schedule.schedule.windows[0].start == "09:00:00"

        summary_payload = {
            "primary_symbol": "NQZ4",
            "data_source": "dxfeed",
            "trigger_count": 8,
            "last_triggered_at": "2024-05-01T09:30:00Z",
            "strategy_origin": "external",
        }

        summary_update = client.post(
            f"/strategies/{record_id}/summary", json=summary_payload
        )
        assert summary_update.status_code == 200
        summary_body = summary_update.json()["summary"]
        assert summary_body["primary_symbol"] == "NQZ4"
        assert summary_body["data_source"] == "dxfeed"
        assert summary_body["trigger_count"] == 8
        assert summary_body["strategy_origin"] == "external"
        assert summary_body["last_triggered_at"] == "2024-05-01T09:30:00+00:00"

        stored_after_summary = _fetch_config(record_id)
        persisted_id = stored_after_summary.id
        assert stored_after_summary.primary_symbol == "NQZ4"
        assert stored_after_summary.data_source == "dxfeed"
        assert stored_after_summary.trigger_count == 8
        assert stored_after_summary.file_path == "strategies/custom/dom_persisted_updated.py"

        runtime_response = client.get(
            f"/strategies/{record_id}/runtime", params={"refresh": "true"}
        )
        assert runtime_response.status_code == 200
        runtime_payload = runtime_response.json()
        assert runtime_payload["trigger_count"] == 8
        assert "summary" in runtime_payload["snapshot"]

        performance_response = client.get(
            f"/strategies/{record_id}/performance", params={"period": "day"}
        )
        assert performance_response.status_code == 200
        performance_body = performance_response.json()
        assert "charts" in performance_body
        assert "calendar" in performance_body

        candles_response = client.get(
            f"/strategies/{record_id}/candles", params={"interval": "5m"}
        )
        assert candles_response.status_code == 200
        candles_body = candles_response.json()
        assert candles_body["symbol"] == "NQZ4"
        candle_payload = candles_body["candles"]
        assert candle_payload["interval"] == "5m"
        assert candle_payload["symbol"] == "NQZ4"
        assert "dom" not in candle_payload
        assert "trend" not in candle_payload

        performance_service = resources.performance_service
        assert performance_service is not None
        original_get_candles = performance_service.get_candles
        performance_service.get_candles = AsyncMock(
            side_effect=MarketDataServiceUnavailable("market data unavailable")
        )
        try:
            unavailable = client.get(f"/strategies/{record_id}/candles")
            assert unavailable.status_code == 503
        finally:
            performance_service.get_candles = original_get_candles

        detail_after_updates = client.get(f"/strategies/{record_id}")
        assert detail_after_updates.status_code == 200
        detail_after_payload = detail_after_updates.json()
        assert detail_after_payload["config"]["id"] == persisted_id
        assert detail_after_payload["risk"]["max_position"] == 10
        assert detail_after_payload["runtime"]["trigger_count"] == 8

        delete = client.delete(f"/strategies/{record_id}")
        assert delete.status_code == 200
        assert asyncio.run(repository.get_record(record_id)) is None

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(engine.dispose())


def test_get_runtime_refresh_triggers_manual_scan() -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async def _prepare() -> None:
        async with session_factory() as session:
            await session.execute(STRATEGIES_SCHEMA)

    asyncio.run(_prepare())

    repository = StrategyRepository(session_factory)
    resources = StrategyServiceResources(repository=repository)
    resources.initialise()
    runner = resources.create_runner()

    class _Scheduler:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def run_now(self, strategy_id: str, *, reason: str = "manual") -> None:
            self.calls.append((strategy_id, reason))

    scheduler = _Scheduler()
    strategy = _ManualScannerStrategy("Manual Scanner", "scanner-refresh")
    resources.manager.register(strategy)
    strategy.set_dependencies(scanner_scheduler=scheduler)
    strategy.start()

    config = StrategyConfigModel(
        strategy_type="manual_scanner",
        title=strategy.name,
        enabled=True,
        parameters={},
    )

    record = asyncio.run(repository.save(config))
    resources.record_strategy_identity(strategy.name, record.id, config=record.to_config())

    app = FastAPI()
    include_routes(app)

    app.state.strategy_manager = resources.manager
    app.state.strategy_registry = resources.registry
    app.state.strategy_runner = runner
    app.state.strategy_performance = resources.performance_service
    app.state.strategy_metrics_scheduler = resources.metrics_scheduler
    app.state.strategy_repository = repository
    app.state.strategy_resources = resources
    app.state.scanner_scheduler = scheduler
    app.state.strategy_runner_status = {"ready": True}

    client = TestClient(app)

    with client:
        response = client.get(
            f"/strategies/{record.id}/runtime",
            params={"refresh": "true"},
        )
        assert response.status_code == 200

    assert scheduler.calls == [(str(record.id), "manual")]
    assert strategy._run_scan.await_count == 0

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(engine.dispose())
