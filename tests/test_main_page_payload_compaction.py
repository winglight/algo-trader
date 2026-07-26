from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.server.orders import OrderListResponse, OrderRecordPayload
from src.server.risk import (
    ExitSummaryResponse,
    ExitSymbolSummary,
    RiskEventsResponse,
    RiskPerformanceSummary,
    RiskRuleListResponse,
    RiskRulePayload,
)
from src.server.routes import orders as orders_routes
from src.server.routes import risk as risk_routes
from src.server.security import AuthenticatedUser, get_current_user
from src.strategy.routes import _compact_strategy_payload
from src.strategy_spec_service.schemas import StrategySpecDeploymentListItem


@pytest.fixture(autouse=True)
def _allow_compaction_route_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orders_routes, "require_service_license", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(risk_routes, "require_service_license", lambda *_args, **_kwargs: None)


def _user() -> AuthenticatedUser:
    now = datetime.now(timezone.utc)
    return AuthenticatedUser(
        username="tester",
        roles=(),
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
    )


def test_gateway_order_list_omits_notes() -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)
    app.dependency_overrides[get_current_user] = _user

    class _OrdersClient:
        async def list_orders(self, _params):
            return OrderListResponse(
                items=[
                    OrderRecordPayload(
                        id=1,
                        adapter_id="ib",
                        symbol="MNQ",
                        status="Filled",
                        notes="large detail-only notes",
                    )
                ],
                total=1,
                page=1,
                page_size=100,
                has_next=False,
            )

    app.state.orders_client = _OrdersClient()

    response = TestClient(app).get("/orders", params={"page": 1, "page_size": 100})

    assert response.status_code == 200
    assert "notes" not in response.json()["items"][0]


def test_gateway_risk_overview_omits_rule_notes() -> None:
    app = FastAPI()
    app.include_router(risk_routes.router)
    app.dependency_overrides[get_current_user] = _user

    class _RiskClient:
        async def list_rules(self):
            return RiskRuleListResponse(
                items=[
                    RiskRulePayload(
                        id="rule-1",
                        symbol="MNQ",
                        notes="large detail-only notes",
                    ),
                    RiskRulePayload(
                        id="legacy-global",
                        symbol=None,
                        enabled=False,
                        rule_type="fixed",
                        notes="old global risk rule",
                    ),
                    RiskRulePayload(
                        id="template-1",
                        symbol=None,
                        enabled=False,
                        rule_type="exit_template",
                        notes="exit template",
                    ),
                ]
            )

        async def metrics_summary(self):
            return RiskPerformanceSummary(
                total_events=0,
                events_by_level={},
                actions={},
            )

        async def list_events(self, *, limit):
            return RiskEventsResponse(items=[])

    app.state.risk_client = _RiskClient()

    response = TestClient(app).get("/risk/overview", params={"limit": 30})

    assert response.status_code == 200
    items = response.json()["rules"]["items"]
    assert [item["id"] for item in items] == ["rule-1", "template-1"]
    assert "notes" not in items[0]


def test_gateway_risk_rule_list_only_returns_list_fields() -> None:
    app = FastAPI()
    app.include_router(risk_routes.router)
    app.dependency_overrides[get_current_user] = _user

    class _RiskClient:
        async def list_rules(self):
            return RiskRuleListResponse(
                items=[
                    RiskRulePayload(
                        id="rule-1",
                        symbol="MNQ",
                        enabled=True,
                        stop_loss_offset=12,
                        take_profit_offset=24,
                        rule_type="fixed",
                        notes="used by the dashboard rule presentation",
                        stop_loss_price=19000,
                        take_profit_price=19100,
                        price_scale=0.01,
                        price_scale_source="broker",
                        max_loss_percent=0.02,
                        auto_trailing=True,
                    )
                ]
            )

    app.state.risk_client = _RiskClient()

    response = TestClient(app).get("/risk/rules")

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["id"] == "rule-1"
    assert item["stop_loss_offset"] == 12
    assert item["notes"] == "used by the dashboard rule presentation"
    assert {
        "stop_loss_price",
        "take_profit_price",
        "price_scale",
        "price_scale_source",
        "max_loss_percent",
        "auto_trailing",
    }.isdisjoint(item)


def test_gateway_exit_summary_omits_dashboard_hidden_fields() -> None:
    app = FastAPI()
    app.include_router(risk_routes.router)
    app.dependency_overrides[get_current_user] = _user

    class _RiskClient:
        async def exit_summary(self, **_kwargs):
            return ExitSummaryResponse(
                items=[
                    ExitSymbolSummary(
                        symbol="MNQ",
                        settings={
                            "rule_id": "rule-1",
                            "enabled": True,
                            "position_limit": {"max_net": 2},
                            "rules": [{"rule_id": "rule-1"}],
                        },
                        runtime={
                            "contract_id": 123,
                            "atr_value": 10.5,
                            "market_price": 20000,
                            "daily_atr": 300,
                        },
                        stats={
                            "strategy_signals_processed": 3,
                            "triggered_orders": 1,
                            "risk_events": 9,
                        },
                        orderRunnerExitProtection={"latest": [{"large": "payload"}]},
                    )
                ],
                logs=[{"large": "log"}],
                orders=[{"large": "order"}],
                intents=[],
                timestamp="2026-07-26T00:00:00+00:00",
            )

    app.state.risk_client = _RiskClient()

    response = TestClient(app).get("/risk/exit/summary", params={"limit": 80})

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"items", "timestamp"}
    item = payload["items"][0]
    assert item == {
        "symbol": "MNQ",
        "settings": {"rule_id": "rule-1", "enabled": True},
        "runtime": {"contract_id": 123, "atr_value": 10.5},
        "stats": {
            "strategy_signals_processed": 3,
            "triggered_orders": 1,
        },
    }


def test_exit_page_uses_aggregate_count_and_compact_payloads() -> None:
    app = FastAPI()
    app.include_router(risk_routes.router)
    app.dependency_overrides[get_current_user] = _user
    captured_order_params: list[dict[str, object]] = []

    class _RiskClient:
        async def exit_page_overview(self, **_kwargs):
            return {
                "items": [{"symbol": "MNQ", "settings": {}, "runtime": {}, "stats": {}}],
                "metrics": {"triggered_orders": 999},
                "signal_sources": {},
                "spec": {"spec_version": "risk-spec/v0"},
                "timestamp": "2026-07-26T00:00:00+00:00",
            }

        async def list_exit_logs(self, **kwargs):
            assert kwargs["page"] == 2
            assert kwargs["page_size"] == 10
            return {
                "items": [{"timestamp": "2026-07-26T01:00:00+00:00", "event": "blocked"}],
                "total": 11,
                "page": 2,
                "page_size": 10,
                "has_next": False,
            }

    class _OrdersClient:
        async def list_orders(self, params):
            captured_order_params.append(dict(params))
            return OrderListResponse(
                items=[],
                total=7,
                page=int(params["page"]),
                page_size=int(params["page_size"]),
                has_next=False,
            )

    app.state.risk_client = _RiskClient()
    app.state.orders_client = _OrdersClient()
    client = TestClient(app)

    overview = client.get("/risk/exit/page-overview")
    logs = client.get("/risk/exit/logs", params={"page": 2, "page_size": 10})

    assert overview.status_code == 200
    assert overview.json()["metrics"]["triggered_orders"] == 7
    assert overview.json()["spec"]["guardrails_loaded"] is False
    assert captured_order_params == [
        {
            "page": 1,
            "page_size": 1,
            "position_effect": ["CLOSE", "REDUCE", "REVERSE"],
        }
    ]
    assert logs.status_code == 200
    assert logs.json()["page_size"] == 10
    assert len(logs.json()["items"]) == 1


def test_exit_orders_endpoint_filters_in_database_and_returns_only_page_fields() -> None:
    app = FastAPI()
    app.include_router(risk_routes.router)
    app.dependency_overrides[get_current_user] = _user
    captured: dict[str, object] = {}

    class _OrdersClient:
        async def list_orders(self, params):
            captured.update(params)
            return OrderListResponse(
                items=[
                    OrderRecordPayload(
                        id=42,
                        adapter_id="ib",
                        adapter_metadata={
                            "reason": "take_profit",
                            "large_hidden_blob": "x" * 1000,
                        },
                        symbol="MNQ",
                        status="Filled",
                        quantity=1,
                        order_source="risk",
                        strategy_name="breakout",
                        rule_id="exit:mnq",
                        position_effect="CLOSE",
                    )
                ],
                total=1,
                page=1,
                page_size=10,
                has_next=False,
            )

    app.state.orders_client = _OrdersClient()
    response = TestClient(app).get("/risk/exit/orders", params={"page_size": 10})

    assert response.status_code == 200
    assert captured["position_effect"] == ["CLOSE", "REDUCE", "REVERSE"]
    item = response.json()["items"][0]
    assert item["order_id"] == 42
    assert item["reason"] == "take_profit"
    assert "adapter_metadata" not in item
    assert "large_hidden_blob" not in response.text


def test_compact_strategy_payload_omits_parameters() -> None:
    payload = {
        "id": 7,
        "name": "mnq-candle",
        "parameters": [
            {"name": "symbol", "value": "MNQ"},
            {"name": "slow_lookback", "value": 200},
        ],
        "metrics": {"trades": 3},
    }

    compact = _compact_strategy_payload(payload, sections={"metrics"})

    assert compact["id"] == 7
    assert "parameters" not in compact
    assert compact["metrics"] == {"trades": 3}


def test_spec_deployment_list_item_omits_card_hidden_fields() -> None:
    item = StrategySpecDeploymentListItem.model_validate(
        {
            "deployment_id": 8,
            "package_id": 2,
            "version_id": 3,
            "package_key": "spec.mnq",
            "package_name": "MNQ Spec",
            "deployment_version": 1,
            "version_no": 4,
            "version_label": "v4",
            "runtime_profile_key": "live",
            "status": "running",
            "subscription_bindings": [{"subscriptionId": "MNQ|bar_5m"}],
            "runtime_log_groups": {"items": [{"message": "too large for cards"}]},
            "runtimeLogGroups": {"items": [{"message": "too large for cards"}]},
        }
    )

    payload = item.model_dump(mode="json", by_alias=True)

    assert payload["deploymentId"] == 8
    assert "subscriptionBindings" not in payload
    assert "runtimeLogGroups" not in payload
