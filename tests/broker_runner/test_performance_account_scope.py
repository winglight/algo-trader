"""Persisted reporting scope remains readable when the broker is offline."""

import asyncio
from copy import copy
from types import SimpleNamespace, MethodType
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from fastapi import FastAPI, HTTPException
from ati_shared_sdk.common.orders_api import OrderServiceClient
from src.orders.routes.orders import router

from ati_shared_sdk.common.broker import BrokerRunnerClient
from src.orders.performance_service import persisted_account_scope_provider
from src.orders.performance_service import PerformanceScopeError
from src.orders.daily_metrics_cache import DailyMetricsCache, BindingVersion
from src.orders.repository import OrderRepository
from src.strategy_spec_service.service import StrategySpecService
from tests.orders.performance_fixtures import FactsRepository, shared_close
from tests.broker_runner.test_runtime_account_identity import runtime as runtime_fixture  # noqa: F401


@pytest.fixture
def bound_runtime(runtime_fixture):  # noqa: F811
    runtime = runtime_fixture
    runtime.profile.revision = 1
    # Obsolete encrypted/hash columns cannot affect a readable account anymore.
    runtime.accounts["logical-paper"]["broker_account_ref_enc"] = b"broken-legacy-ciphertext"
    runtime.accounts["logical-paper"]["broker_account_ref_hash"] = "obsolete-keyed-hash"
    async def disconnected(*args):
        raise RuntimeError("Broker disconnected, must not request balances")

    runtime.adapter.get_account_summary = disconnected
    return runtime


@pytest.mark.parametrize("account_status", ["unverified", "pending", "active", "verified", None])
@pytest.mark.parametrize("profile_enabled", [True, False])
def test_real_runner_sdk_orders_spec_chain_never_requests_balances(bound_runtime, monkeypatch, profile_enabled, account_status):
    runtime = bound_runtime
    with TestClient(runtime.app) as scope_client:
        # Execution enablement must not gate persisted account identity or today's metrics.
        runtime.profile.enabled = profile_enabled
        runtime.accounts["logical-paper"]["status"] = account_status
        scope = scope_client.get("/broker/account/performance-scope", headers={"X-Broker-Admin-Token": "test-admin"})
        assert scope.status_code == 200
        assert scope.json()["account"] == "PAPER-TEST"

        async def run():
            async def ensure_client(self):
                if self._client is None:
                    self._client = httpx.AsyncClient(
                        base_url="http://broker", transport=httpx.ASGITransport(app=runtime.app)
                    )
                return self._client

            monkeypatch.setattr(BrokerRunnerClient, "_ensure_client", ensure_client)
            rows = shared_close()
            for row in rows:
                row.update(
                    account="PAPER-TEST",
                    adapter_id="ibkr_paper",
                    fill_adapter_id="ibkr_paper",
                    fill_time=datetime.now(timezone.utc),
                )
            rows += [dict(row, account="OLD-TEST") for row in rows]
            repo = FactsRepository(rows)
            repo.list_spec_deployment_daily_metrics = MethodType(
                OrderRepository.list_spec_deployment_daily_metrics, repo
            )
            repo.performance_account_scope_provider = persisted_account_scope_provider(
                lambda: BrokerRunnerClient(SimpleNamespace()), internal_token="test-admin"
            )
            async def binding():
                return BindingVersion("ibkr_paper", "ibkr_paper", runtime.profile.current_broker_account_id,
                                      runtime.profile.revision)
            repo.daily_metrics_cache = DailyMetricsCache(repo, binding)
            await repo.daily_metrics_cache.refresh()
            orders_app = FastAPI()
            orders_app.state.order_repository = repo
            orders_app.include_router(router)

            @orders_app.get("/healthz")
            async def health():
                return {"status": "ok"}

            client = OrderServiceClient(
                "http://orders", transport=httpx.ASGITransport(app=orders_app)
            )
            try:
                result = await StrategySpecService(
                    repository=repo, orders_client=client
                ).list_deployment_performance()
                assert [item.net_pnl for item in result.items] == [197.5, 96.5]
                daily = await client.get_spec_daily_metrics([1, 2])
                assert [item["dailyPnl"] for item in daily["items"]] == [197.5, 96.5]
                runtime.accounts["logical-paper"].pop("broker_account_ref")
                with pytest.raises(HTTPException) as error:
                    await StrategySpecService(repository=repo, orders_client=client).list_deployment_performance()
                assert error.value.status_code == 503
                assert error.value.detail == {
                    "code": "ACCOUNT_SCOPE_UNAVAILABLE", "reason": "ACCOUNT_VALUE_INVALID",
                    "message": "ACCOUNT_SCOPE_UNAVAILABLE: ACCOUNT_VALUE_INVALID",
                }
                with pytest.raises(PerformanceScopeError):
                    await repo.daily_metrics_cache.refresh()
                async with httpx.AsyncClient(base_url="http://orders", transport=httpx.ASGITransport(app=orders_app)) as api:
                    response = await api.get("/orders/spec-daily-metrics", params={"deployment_ids": 1})
                assert response.status_code == 503
                assert response.json()["detail"] == error.value.detail
                assert "PAPER-TEST" not in response.text
            finally:
                await client.aclose()

        asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        "unbound",
        "wrong-profile",
        "deleted",
        "empty-account",
        "invalid-type",
        "padded-account",
    ],
)
def test_invalid_persisted_binding_never_returns_previous_account(bound_runtime, change):
    runtime = bound_runtime
    with TestClient(runtime.app, headers={"X-Broker-Admin-Token": "test-admin"}) as client:
        account = runtime.accounts["logical-paper"]
        if change == "unbound":
            runtime.profile.current_broker_account_id = None
        if change == "wrong-profile":
            account["profile_id"] = "other-profile"
        if change == "deleted":
            account["deleted_at"] = "2026-01-01"
        if change == "empty-account":
            account["broker_account_ref"] = ""
        if change == "invalid-type":
            account["broker_account_ref"] = b"invalid"
        if change == "padded-account":
            account["broker_account_ref"] = " PAPER-TEST "
        response = client.get("/broker/account/performance-scope")
        assert response.status_code == 503
        assert "PAPER-TEST" not in response.text
        assert "broker_account_ref" not in response.text


def test_profile_switch_and_unbind_do_not_reuse_cached_scope(bound_runtime):
    runtime = bound_runtime
    with TestClient(runtime.app, headers={"X-Broker-Admin-Token": "test-admin"}) as client:
        assert client.get("/broker/account/performance-scope").status_code == 200
        runtime.app.state.active_profile_id = "other-profile"
        assert client.get("/broker/account/performance-scope").status_code == 503
        runtime.app.state.active_profile_id = "ibkr_paper"
        runtime.profile.current_broker_account_id = None
        assert client.get("/broker/account/performance-scope").status_code == 503


def test_concurrent_profile_revision_change_rejects_scope(bound_runtime):
    runtime = bound_runtime
    with TestClient(runtime.app, headers={"X-Broker-Admin-Token": "test-admin"}) as client:
        repository = runtime.app.state.broker_account_profile_service.repository
        original = repository.get_profile
        reads = []

        async def changing(profile_id):
            value = copy(await original(profile_id))
            reads.append(True)
            if len(reads) == 2:
                value.revision += 1
            return value

        repository.get_profile = changing
        response = client.get("/broker/account/performance-scope")
        assert response.status_code == 409
        assert response.json()["code"] == "ACCOUNT_SCOPE_CHANGED"
        assert response.json()["reason"] == "PROFILE_REVISION_CHANGED"


@pytest.mark.parametrize("token", [None, "wrong-token"])
def test_scope_requires_existing_service_authentication(bound_runtime, token):
    with TestClient(bound_runtime.app) as client:
        headers = {} if token is None else {"X-Broker-Admin-Token": token}
        response = client.get("/broker/account/performance-scope", headers=headers)
        assert response.status_code == 401
        assert "PAPER-TEST" not in response.text


def test_database_unavailable_is_503_not_identity_mismatch(bound_runtime):
    with TestClient(bound_runtime.app, headers={"X-Broker-Admin-Token": "test-admin"}) as client:
        bound_runtime.binding_error = RuntimeError("private database details")
        response = client.get("/broker/account/performance-scope")
        assert response.status_code == 503
        assert response.json()["code"] == "ACCOUNT_SCOPE_UNAVAILABLE"
        assert response.json()["reason"] == "DATABASE_UNAVAILABLE"
        assert "private" not in response.text
