from __future__ import annotations

from fastapi.testclient import TestClient

from src.strategy.resources import StrategyServiceResources
from src.strategy.runner import StrategyRunner
from src.strategy_service.application import create_app
from src.strategy_service.config import StrategyServiceSettings


def test_strategy_runner_initialises_without_market_data_base_url() -> None:
    settings = StrategyServiceSettings(
        service_discovery_enabled=False,
        service_registry_enabled=False,
        orders_service_base_url="http://orders-service:8101",
        market_data_rest_base_url=None,
        account_service_base_url=None,
        risk_service_base_url=None,
    )
    resources = StrategyServiceResources()
    app = create_app(settings=settings, resources=resources)

    with TestClient(app):
        runner = getattr(app.state, "strategy_runner", None)
        status = getattr(app.state, "strategy_runner_status", {})

        assert isinstance(runner, StrategyRunner)
        assert resources.order_executor is not None
        assert status == {"ready": True, "reason": None}
