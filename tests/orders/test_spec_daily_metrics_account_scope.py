"""Regression for BUG-325: current SPEC cards must not aggregate old accounts."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.orders.repository import OrderRepository
from src.orders.routes import orders as routes
from tests.orders.performance_fixtures import shared_close


class Repository(OrderRepository):
    def __init__(self, rows):
        super().__init__(lambda: None)
        self.rows = rows
        self.calls = 0

    async def fetch_all(self, sql, params=()):
        assert "order_fills f LEFT JOIN orders" in sql
        self.calls += 1
        return self.rows


def account_rows():
    rows = shared_close()
    now = datetime.now(timezone.utc)
    for row in rows:
        row["account"] = "CURRENT_TEST_ACCOUNT"
        row["fill_time"] = now
    old = [dict(row, account="HISTORICAL_TEST_ACCOUNT") for row in rows]
    other_adapter = [dict(row, fill_adapter_id="other_adapter", adapter_id="other_adapter") for row in rows]
    return [*old, *other_adapter, *rows]


def current_scope():
    return SimpleNamespace(adapter_id="ib", account="CURRENT_TEST_ACCOUNT", profile_id="paper-connection", broker_account_id="logical-current")


@pytest.mark.parametrize("selected_profile", ["ib", "paper-connection"])
def test_current_cards_use_verified_scope_despite_historical_accounts(selected_profile):
    repository = Repository(account_rows())
    scope_reads = []
    async def provider():
        scope_reads.append(True)
        return current_scope()
    repository.performance_account_scope_provider = provider
    # The active connection profile is deliberately not the adapter type.
    async def profile_provider():
        return selected_profile
    repository.performance_adapter_provider = profile_provider
    app = FastAPI()
    app.state.order_repository = repository
    app.include_router(routes.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/orders/spec-daily-metrics", params=[("deployment_ids", 1), ("deployment_ids", 2)])
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["dailyPnl"] for item in items] == [197.5, 96.5]
    assert [item["dailyTrades"] for item in items] == [1, 0]
    assert all(item["quality"]["status"] == "COMPLETE" for item in items)
    assert repository.calls == 1 and len(scope_reads) == 2
    assert "CURRENT_TEST_ACCOUNT" not in response.text
    assert "HISTORICAL_TEST_ACCOUNT" not in response.text


def summary(*, account="CURRENT_TEST_ACCOUNT", adapter="ib", profile="paper-connection", logical="logical-current", verified="true"):
    return [SimpleNamespace(account=account, tag=tag, value=value) for tag, value in {
        "NetLiquidation": "100", "BrokerAdapterId": adapter,
        "BrokerProfileId": profile, "BrokerAccountId": logical,
        "BrokerAccountIdentityVerified": verified,
    }.items()]


def app_with_broker(*, rows=None, summaries=None, error=None):
    from src.orders.performance_service import active_account_scope_provider
    repository = Repository(account_rows() if rows is None else rows)
    state = SimpleNamespace(reads=0, closed=0, replies=summaries or [summary()], error=error)
    class Broker:
        async def get_account_summary(self, account):
            assert account is None
            state.reads += 1
            if state.error:
                raise state.error
            return state.replies[min(state.reads - 1, len(state.replies) - 1)]
        async def close(self):
            state.closed += 1
    repository.performance_account_scope_provider = active_account_scope_provider(Broker)
    app = FastAPI()
    app.state.order_repository = repository
    app.include_router(routes.router)
    return app, repository, state


def request_cards(app, ids=(1, 2)):
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.get("/orders/spec-daily-metrics", params=[("deployment_ids", i) for i in ids])


def test_actual_verified_provider_preserves_pnl_fees_and_one_frozen_ledger():
    app, repository, state = app_with_broker()
    response = request_cards(app, ids=(*range(1, 28), 1))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 27
    assert [item["dailyPnl"] for item in items[:2]] == [197.5, 96.5]
    assert [item["dailyTrades"] for item in items[:2]] == [1, 0]
    assert len({item["ledgerRevision"] for item in items}) == 1
    assert repository.calls == 1 and state.reads == state.closed == 2
    assert "ACCOUNT" not in response.text


@pytest.mark.parametrize("changed", [
    summary(account="NEXT_TEST_ACCOUNT"), summary(profile="next-profile"),
    summary(logical="logical-next"), summary(adapter="another_adapter"),
])
def test_account_or_binding_change_discards_entire_read(changed):
    app, repository, state = app_with_broker(summaries=[summary(), changed])
    response = request_cards(app)
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "ACCOUNT_SCOPE_CHANGED", "reason": "LEDGER_SCOPE_CHANGED",
                                         "message": "ACCOUNT_SCOPE_CHANGED: LEDGER_SCOPE_CHANGED"}}
    assert repository.calls == 1 and state.reads == state.closed == 2
    assert "TEST_ACCOUNT" not in response.text


@pytest.mark.parametrize("unverified", [
    [], None, {}, "invalid summary",
    summary(verified="false"), summary(verified=" true "),
    summary(logical=""), summary(profile=""),
    [*summary(), SimpleNamespace(account="OTHER_TEST_ACCOUNT", tag="NetLiquidation", value="200")],
    [*summary(), SimpleNamespace(account="CURRENT_TEST_ACCOUNT", tag="BrokerAdapterId", value="another_adapter")],
    summary(account="\tCURRENT_TEST_ACCOUNT\t"),
])
def test_unverified_current_binding_never_queries_history_or_returns_zero(unverified):
    app, repository, state = app_with_broker(summaries=[unverified])
    response = request_cards(app)
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": {"code": "ACCOUNT_SCOPE_UNVERIFIED"}}
    assert repository.calls == 0 and state.reads == state.closed == 1
    assert "TEST_ACCOUNT" not in response.text


def test_broker_error_is_controlled_and_redacted():
    app, repository, state = app_with_broker(error=RuntimeError("CURRENT_TEST_ACCOUNT unavailable"))
    response = request_cards(app)
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "ACCOUNT_SCOPE_UNAVAILABLE"}}
    assert repository.calls == 0 and state.closed == 1
    assert "TEST_ACCOUNT" not in response.text


def test_unavailable_current_provider_does_not_fall_back_to_old_account():
    from src.orders.performance_service import active_account_scope_provider
    app, repository, _ = app_with_broker()
    repository.performance_account_scope_provider = active_account_scope_provider(None)
    response = request_cards(app)
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "ACCOUNT_SCOPE_UNAVAILABLE"}}
    assert repository.calls == 0


def test_identity_read_timeout_is_bounded_and_closes_client(monkeypatch):
    from src.orders import performance_service
    state = SimpleNamespace(closed=0)
    class SlowBroker:
        async def get_account_summary(self, account):
            await asyncio.sleep(30)
        async def close(self):
            state.closed += 1
    app, repository, _ = app_with_broker()
    repository.performance_account_scope_provider = performance_service.active_account_scope_provider(SlowBroker)
    monkeypatch.setattr(performance_service, "MANIFEST_TIMEOUT_SECONDS", 0.01)
    response = request_cards(app)
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "ACCOUNT_SCOPE_UNAVAILABLE", "reason": "PROVIDER_TIMEOUT",
                                         "message": "ACCOUNT_SCOPE_UNAVAILABLE: PROVIDER_TIMEOUT"}}
    assert repository.calls == 0 and state.closed == 1


def test_empty_deployment_request_skips_broker_and_database():
    app, repository, state = app_with_broker(error=RuntimeError("unavailable"))
    response = request_cards(app, ids=())
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert repository.calls == state.reads == state.closed == 0


def test_missing_fees_stay_unknown_not_zero_after_scope_resolution():
    rows = account_rows()
    rows[-1]["execution_commission"] = None
    app, _, _ = app_with_broker(rows=rows)
    response = request_cards(app)
    assert response.status_code == 200
    assert all(item["dailyPnl"] is None for item in response.json()["items"])
    assert all(item["quality"]["status"] == "INCOMPLETE" for item in response.json()["items"])


def test_unconfigured_repository_still_rejects_ambiguous_scope_without_500():
    app, repository, _ = app_with_broker()
    del repository.performance_account_scope_provider
    response = request_cards(app)
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "AMBIGUOUS_ACCOUNT_SCOPE"}}


def test_realtime_card_publisher_uses_same_scoped_repository():
    from src.orders.config import OrdersServiceSettings
    from src.orders.service import OrderExecutionService
    app, repository, state = app_with_broker()
    published = []
    class Publisher:
        async def publish(self, channel, payload):
            published.append(payload)
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings(), publisher=Publisher())
    record = SimpleNamespace(id=123, deployment_id=1, entry_order_links=[])
    asyncio.run(service._publish_spec_daily_metrics(record, datetime.now(timezone.utc)))
    assert len(published) == 1
    assert published[0]["dailyPnl"] == 197.5
    assert published[0]["dailyTrades"] == 1
    assert state.reads == state.closed == 2
    assert "TEST_ACCOUNT" not in str(published)


def test_current_identity_repr_does_not_expose_actual_account():
    from src.orders.performance_service import active_account_scope_provider
    class Broker:
        async def get_account_summary(self, account):
            return summary()
        async def close(self):
            pass
    scope = asyncio.run(active_account_scope_provider(Broker)())
    assert scope.adapter_id == "ib" and scope.profile_id == "paper-connection"
    assert scope.account == "CURRENT_TEST_ACCOUNT"
    assert scope.account not in repr(scope)


def test_application_lifespan_installs_verified_provider_for_card_route(monkeypatch):
    from src.orders import application
    from src.orders.config import OrdersServiceSettings
    from src.orders.resources import OrdersServiceResources
    repository = Repository(account_rows())
    async def noop(*args, **kwargs):
        return None
    for name in ("ensure_sim_persistence_columns", "ensure_broker_neutral_columns",
                 "ensure_trade_attribution_columns", "ensure_option_contract_columns",
                 "validate_adapter_schema"):
        monkeypatch.setattr(repository, name, noop)
    class Service:
        def __init__(self, *args, **kwargs):
            pass
        startup = noop
        shutdown = noop
        backfill_missing_trade_attributions = noop
    class Broker:
        async def get_account_summary(self, account):
            return summary()
        async def close(self):
            pass
    async def persisted_scope(self, *, internal_token):
        assert internal_token == "test-admin"
        return {"schemaVersion": "performance-account-scope.v1", "adapterId": "ib",
                "profileId": "paper-connection", "brokerAccountId": "logical-current",
                "profileRevision": 1, "account": "CURRENT_TEST_ACCOUNT"}
    Broker.get_performance_account_scope = persisted_scope
    monkeypatch.setattr(application, "OrderExecutionService", Service)
    monkeypatch.setattr(application, "load_orders_example_defaults", lambda: {})
    monkeypatch.setattr(application.os, "environ", {"BROKER_RUNNER_ADMIN_TOKEN": "test-admin"})
    monkeypatch.setattr(application, "build_audit_reporter_from_env", lambda *a, **kw: None)
    app = application.create_app(
        settings=OrdersServiceSettings(service_registry_enabled=False),
        resources=OrdersServiceResources(repository=repository, ib_client_factory=Broker),
    )
    response = request_cards(app)
    assert response.status_code == 200, response.text
    assert [item["dailyPnl"] for item in response.json()["items"]] == [197.5, 96.5]
    assert callable(repository.performance_account_scope_provider)


@pytest.mark.parametrize("verified,expected_status", [("true", 200), ("false", 409)])
def test_sdk_and_frontend_proxy_preserve_metrics_and_controlled_scope_error(monkeypatch, verified, expected_status):
    import httpx
    from ati_shared_sdk.common.http_security import get_current_user
    from ati_shared_sdk.common.orders_api import OrderServiceClient
    from src.server.routes import orders as proxy
    downstream, _, _ = app_with_broker(summaries=[summary(verified=verified)])
    @downstream.get("/healthz")
    def health():
        return {"status": "ok"}
    app = FastAPI()
    app.include_router(proxy.router)
    app.dependency_overrides[get_current_user] = lambda: object()
    orders_client = OrderServiceClient("http://orders", transport=httpx.ASGITransport(app=downstream))
    app.state.orders_client = orders_client
    monkeypatch.setattr(proxy, "require_service_license", lambda *args, **kwargs: None)
    try:
        response = request_cards(app)
        assert response.status_code == expected_status, response.text
        if verified == "true":
            assert [item["dailyPnl"] for item in response.json()["items"]] == [197.5, 96.5]
        else:
            assert response.json() == {"detail": {"code": "ACCOUNT_SCOPE_UNVERIFIED"}}
        assert "TEST_ACCOUNT" not in response.text
    finally:
        asyncio.run(orders_client.aclose())


@pytest.mark.parametrize("missing_account", [None, ""])
def test_unknown_account_fill_preserves_sdk_incomplete_fact_gate(missing_account):
    rows = account_rows()
    rows.append(dict(rows[-3], id=999, adapter_execution_id="unknown-account",
                     account=missing_account, execution_price=500))
    app, _, _ = app_with_broker(rows=rows)
    response = request_cards(app)
    assert response.status_code == 200
    first, second = response.json()["items"]
    assert first["dailyPnl"] is None
    assert first["quality"]["status"] == "INCOMPLETE"
    assert {i["code"] for i in first["quality"]["issues"]} == {"INCOMPLETE_EXECUTION_FACT"}
    assert second["dailyPnl"] == 96.5


@pytest.mark.parametrize("blank_account", [" ", "\t", "\n"])
def test_blank_historical_account_is_not_attributed_to_current_account(blank_account):
    rows = account_rows()
    rows.append(dict(rows[-3], id=999, adapter_execution_id="blank-account",
                     account=blank_account, execution_price=500))
    app, _, _ = app_with_broker(rows=rows)
    response = request_cards(app)
    assert response.status_code == 200
    # Nonempty, mismatching account identity is excluded before replay. It must
    # never be rewritten to the selected account, added as PnL, or matched to it.
    assert [item["dailyPnl"] for item in response.json()["items"]] == [197.5, 96.5]


@pytest.mark.parametrize("failure", ["unverified", "changed", "unavailable"])
def test_realtime_publisher_does_not_publish_fake_zero_when_scope_fails(failure):
    from src.orders.config import OrdersServiceSettings
    from src.orders.service import OrderExecutionService
    kwargs = {
        "unverified": {"summaries": [summary(verified="false")]},
        "changed": {"summaries": [summary(), summary(account="NEXT_TEST_ACCOUNT")]},
        "unavailable": {"error": RuntimeError("unavailable")},
    }[failure]
    _, repository, _ = app_with_broker(**kwargs)
    published = []
    class Publisher:
        async def publish(self, channel, payload):
            published.append(payload)
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings(), publisher=Publisher())
    record = SimpleNamespace(id=123, deployment_id=1, entry_order_links=[])
    asyncio.run(service._publish_spec_daily_metrics(record, datetime.now(timezone.utc)))
    assert published == []


def test_identical_duplicate_identity_tags_are_safe_but_conflicting_tags_are_not():
    trusted = summary()
    app, _, _ = app_with_broker(summaries=[trusted + trusted])
    assert request_cards(app).status_code == 200
    conflicting = trusted + [SimpleNamespace(account="CURRENT_TEST_ACCOUNT", tag="BrokerProfileId", value="other-profile")]
    app, repository, _ = app_with_broker(summaries=[conflicting])
    response = request_cards(app)
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "ACCOUNT_SCOPE_UNVERIFIED"}}
    assert repository.calls == 0
