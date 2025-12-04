from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Iterator, Tuple

import pytest
from fastapi.testclient import TestClient

from src.orders.models import OrderSide
from src.risk.models import LossLimit, PositionLimit, RiskRule
from src.risk.repository import RiskRuleRepository
from src.risk.engine import OrderEvaluationContext, PositionRiskContext
from src.risk_service import create_app, RiskServiceSettings
from src.risk_service.resources import RiskServiceResources
from src.risk_service.schemas import RiskRulePayload
from src.risk_service.service import RiskService
from tests.risk.conftest import DummyPublisher
from src.server.discovery import ServiceInstance


class DummyDiscovery:
    """In-memory service discovery stub returning predefined instances."""

    def __init__(self, instances: dict[str, ServiceInstance]) -> None:
        self._instances = instances

    async def get_service(self, name: str) -> ServiceInstance | None:
        return self._instances.get(name)


def test_risk_service_app_configures_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, risk_settings_factory
) -> None:
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_FORMAT", "%(message)s")
    monkeypatch.setenv("LOG_JSON", "0")

    app = create_app(settings=risk_settings_factory())

    resources = app.state.resources
    assert resources.logging_config is not None

    config = resources.logging_config
    assert config.module_name == "risk_service"
    assert Path(config.log_dir) == tmp_path / "risk_service"
    assert config.formatter_kwargs == {"fmt": "%(message)s"}


@pytest.fixture
async def risk_service(
    dummy_publisher: DummyPublisher,
    risk_repository: RiskRuleRepository,
    risk_settings_factory,
) -> RiskService:
    service = RiskService(
        settings=risk_settings_factory(),
        publisher=dummy_publisher,
        repository=risk_repository,
    )
    await service.startup()
    try:
        yield service
    finally:
        await service.shutdown()


@pytest.mark.anyio("asyncio")
async def test_risk_service_rule_crud(risk_service: RiskService) -> None:
    rule = RiskRule(
        id="max-position",
        symbol=None,
        position_limit=PositionLimit(max_net=10),
        loss_limit=LossLimit(max_unrealized=1000),
    )

    stored_rule = await risk_service.upsert_rule(rule)
    stored = await risk_service.get_rule(stored_rule.id)
    assert stored is not None
    assert stored.position_limit.max_net == 10

    rules = await risk_service.list_rules()
    assert any(r.db_id == stored_rule.db_id for r in rules)

    await risk_service.remove_rule(stored_rule.id)
    assert await risk_service.get_rule(stored_rule.id) is None


@pytest.mark.anyio("asyncio")
async def test_risk_service_allows_updating_rule_with_numeric_identifier(
    risk_service: RiskService,
) -> None:
    created = await risk_service.upsert_rule(
        RiskRulePayload(symbol="MNQ", enabled=True).to_domain()
    )
    assert created.db_id is not None

    updated = await risk_service.upsert_rule(
        RiskRulePayload(
            id=str(created.db_id),
            symbol="MNQ",
            enabled=False,
        ).to_domain()
    )

    assert updated.db_id == created.db_id
    assert updated.enabled is False


@pytest.mark.anyio("asyncio")
async def test_risk_service_evaluation_records_events(
    dummy_publisher: DummyPublisher,
    risk_repository: RiskRuleRepository,
    risk_settings_factory,
) -> None:
    settings = risk_settings_factory()
    service = RiskService(
        settings=settings, publisher=dummy_publisher, repository=risk_repository
    )
    await service.startup()
    await service.upsert_rule(
        RiskRule(
            id="limit",
            symbol="AAPL",
            position_limit=PositionLimit(max_net=5),
        )
    )

    decision = await service.evaluate_order(
        OrderEvaluationContext(
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=10,
            current_position=0,
        )
    )
    assert not decision.permitted
    assert len(dummy_publisher.messages) >= 2
    assert dummy_publisher.messages[0][0] == settings.alerts_channel
    assert dummy_publisher.messages[1][0] == settings.metrics_channel

    snapshot = await service.performance_snapshot()
    assert snapshot.total_events == 1
    assert snapshot.events_by_level["critical"] == 1


@pytest.mark.anyio("asyncio")
async def test_risk_service_disables_rules_when_position_flat(
    risk_repository: RiskRuleRepository,
    risk_settings_factory,
) -> None:
    service = RiskService(
        settings=risk_settings_factory(),
        repository=risk_repository,
    )
    stored_rule = await service.upsert_rule(
        RiskRule(
            id="flat-disable",
            symbol="MNQ",
            stop_loss_price=10.0,
        )
    )

    context = PositionRiskContext(
        symbol="MNQ",
        quantity=0.0,
        avg_cost=100.0,
        market_price=100.0,
    )
    events = await service.evaluate_position(context)

    assert events == ()
    lookup_id = stored_rule.id
    if stored_rule.db_id is not None:
        lookup_id = str(stored_rule.db_id)

    stored = await service.get_rule(lookup_id)
    assert stored is not None
    assert not stored.enabled


@pytest.fixture
def risk_client(
    dummy_publisher: DummyPublisher,
    risk_repository_sync: RiskRuleRepository,
    risk_settings_factory,
) -> Iterator[Tuple[TestClient, DummyPublisher, RiskServiceSettings]]:
    settings = risk_settings_factory()
    resources = RiskServiceResources(
        publisher=dummy_publisher,
        repository=risk_repository_sync,
    )
    app = create_app(settings, resources)
    with TestClient(app) as client:
        yield client, dummy_publisher, settings


def test_risk_service_endpoints_flow(
    risk_client: tuple[TestClient, DummyPublisher, RiskServiceSettings]
) -> None:
    client, publisher, settings = risk_client

    rule_payload = {
        "id": "rule-1",
        "symbol": "AAPL",
        "enabled": True,
        "position_limit": {"max_net": 5},
        "stop_loss_offset": 1.5,
    }

    response = client.post("/risk/rules", json=rule_payload)
    assert response.status_code == 201
    created_rule = response.json()["rule"]

    duplicate_payload = dict(rule_payload, id="rule-duplicate")
    response = client.post("/risk/rules", json=duplicate_payload)
    assert response.status_code == 409
    assert "already assigned" in response.json()["detail"]

    auto_id_payload = {
        "symbol": "MSFT",
        "enabled": True,
        "position_limit": {"max_net": 2},
    }

    response = client.post("/risk/rules", json=auto_id_payload)
    assert response.status_code == 201
    generated_rule = response.json()["rule"]
    assert generated_rule["id"]
    assert generated_rule["symbol"] == "MSFT"

    response = client.get("/risk/rules")
    assert response.status_code == 200
    items = response.json()["items"]
    symbols = {item.get("symbol") for item in items}
    assert {"AAPL", "MSFT"} <= symbols

    decision_payload = {
        "symbol": "AAPL",
        "side": OrderSide.BUY.value,
        "quantity": 10,
        "current_position": 0,
    }

    response = client.post("/risk/evaluate/order", json=decision_payload)
    assert response.status_code == 200
    body = response.json()
    assert body["permitted"] is False
    assert body["events"]

    position_payload = {
        "symbol": "AAPL",
        "quantity": 2,
        "avg_cost": 100.0,
        "market_price": 98.0,
    }

    response = client.post("/risk/evaluate/position", json=position_payload)
    assert response.status_code == 200
    position_events = response.json()["events"]
    assert position_events
    assert position_events[0]["actions"][0]["action"] == "close_position"
    assert position_events[0]["actions"][0]["quantity"] > 0

    dust_payload = {
        "symbol": "AAPL",
        "quantity": 5e-5,
        "avg_cost": 100.0,
        "market_price": 95.0,
    }

    dust_response = client.post("/risk/evaluate/position", json=dust_payload)
    assert dust_response.status_code == 200
    assert dust_response.json()["events"] == []

    response = client.get("/risk/events")
    assert response.status_code == 200
    events = response.json()["items"]
    assert len(events) == 2
    assert {event["id"] for event in events}

    response = client.get(
        f"/risk/rules/{created_rule['id']}/events",
        params={"limit": 10, "action": "close_position"},
    )
    assert response.status_code == 200
    rule_events = response.json()["items"]
    assert len(rule_events) == 1
    assert rule_events[0]["id"] == created_rule["id"]
    assert rule_events[0]["actions"][0]["action"] == "close_position"

    invalid_action = client.get(
        f"/risk/rules/{created_rule['id']}/events", params={"action": "invalid"}
    )
    assert invalid_action.status_code == 422

    response = client.get("/risk/metrics")
    assert response.status_code == 200
    metrics = response.json()
    assert metrics["total_events"] == 2
    assert metrics["actions"]["block_order"] == 1
    assert metrics["actions"]["close_position"] == 1
    assert metrics["rules"][created_rule["id"]]["id"] == created_rule["id"]
    assert metrics["rules"][created_rule["id"]]["events"] == 2

    counts = Counter(channel for channel, _ in publisher.messages)
    assert counts[settings.alerts_channel] == 2
    assert counts[settings.metrics_channel] == 2


def test_risk_service_prefers_registry_metadata(
    dummy_publisher: DummyPublisher,
    risk_repository_sync: RiskRuleRepository,
    risk_settings_factory,
) -> None:
    discovery = DummyDiscovery(
        {
            "orders": ServiceInstance(
                name="orders",
                url="http://orders.internal:9001",
                metadata={
                    "config": {
                        "rest": {"base_url": "http://orders.internal:9001/api"},
                        "redis": {
                            "channel_prefix": "orders.registry.",
                            "channels": {
                                "status": "orders.registry.status",
                                "fills": "orders.registry.fills",
                            },
                        },
                    }
                },
            ),
            "market-data": ServiceInstance(
                name="market-data",
                url="http://market.internal:9100",
                metadata={
                    "config": {
                        "rest": {"base_url": "http://market.internal:9100/api"},
                        "redis": {
                            "channel_prefix": "market.registry.",
                            "channels": {
                                "ticker": "market.registry.ticker",
                                "dom": "market.registry.dom",
                                "bar": "market.registry.bar",
                            },
                        },
                    }
                },
            ),
        }
    )

    settings = risk_settings_factory(
        orders_rest_base_url=None,
        orders_channel_prefix=None,
        orders_status_channel=None,
        orders_fill_channel=None,
        market_data_rest_base_url=None,
        market_data_channel_prefix=None,
        market_data_dom_channel=None,
        market_data_ticker_channel=None,
        market_data_bar_channel=None,
    )

    resources = RiskServiceResources(
        publisher=dummy_publisher,
        repository=risk_repository_sync,
        service_discovery=discovery,
    )

    app = create_app(settings, resources)
    with TestClient(app) as client:
        resolved_settings = client.app.state.risk_service.settings
        assert resolved_settings.orders_rest_base_url == "http://orders.internal:9001/api"
        assert resolved_settings.orders_status_channel == "orders.registry.status"
        assert resolved_settings.orders_fill_channel == "orders.registry.fills"
        assert resolved_settings.market_data_rest_base_url == "http://market.internal:9100/api"
        assert resolved_settings.market_data_ticker_channel == "market.registry.ticker"
        assert resolved_settings.market_data_dom_channel == "market.registry.dom"

        orders_resolver = client.app.state.orders_service_config_resolver
        market_resolver = client.app.state.market_data_config_resolver
        assert orders_resolver.current.base_url == "http://orders.internal:9001/api"
        assert orders_resolver.current.redis.channel_prefix == "orders.registry."
        assert market_resolver.current.redis.channel_prefix == "market.registry."
        assert market_resolver.current.channel("bar") == "market.registry.bar"
