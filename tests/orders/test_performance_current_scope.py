"""BUG326: production SDK wire decoding and SPEC ledger account scoping."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from ati_shared_sdk.common.broker import BrokerRunnerClient
from src.orders.performance_service import persisted_account_scope_provider
from src.strategy_spec_service.service import StrategySpecService
from tests.orders.performance_fixtures import FactsRepository, performance_client, shared_close


def wire_summary(account="CURRENT_TEST_ACCOUNT", verified="true"):
    return {
        "schemaVersion": "performance-account-scope.v1",
        "account": account,
        "adapterId": "ib",
        "profileId": "paper-profile",
        "brokerAccountId": "logical-current",
        "profileRevision": 1 if verified == "true" else None,
    }


def setup(monkeypatch, replies):
    calls = []

    def response(request):
        calls.append(request.url.path)
        assert request.headers.get("X-Broker-Admin-Token") == "test-admin"
        assert request.url.path in {"/broker/account/performance-scope", "/broker/manifest"}
        if request.url.path == "/broker/manifest":
            return httpx.Response(
                200,
                json={"adapter_id": "ib", "profile_id": "paper-profile", "environment": "PAPER"},
            )
        index = sum(p == "/broker/account/performance-scope" for p in calls) - 1
        reply = replies[min(index, len(replies) - 1)]
        return httpx.Response(reply[0], json=reply[1])

    async def ensure_client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url="http://broker", transport=httpx.MockTransport(response)
            )
        return self._client

    monkeypatch.setattr(BrokerRunnerClient, "_ensure_client", ensure_client)

    def factory():
        return BrokerRunnerClient(SimpleNamespace())

    rows = shared_close()
    for row in rows:
        row["account"] = "CURRENT_TEST_ACCOUNT"
    rows += [dict(row, account="HISTORICAL_TEST_ACCOUNT") for row in rows]
    repo = FactsRepository(rows)
    repo.performance_account_scope_provider = persisted_account_scope_provider(
        factory, internal_token="test-admin"
    )
    return repo, calls


@pytest.mark.parametrize("matched", [False, True])
def test_ledger_sdk_roundtrip_filters_history_using_verified_current_binding(monkeypatch, matched):
    async def run():
        repo, calls = setup(monkeypatch, [(200, wire_summary())])
        client = performance_client(repo)
        try:
            ledger = await client.get_performance_ledger(matched_reporting=matched)
            assert float(ledger.snapshot()["metrics"]["netRealizedPnl"]) == 294
            assert calls == ["/broker/account/performance-scope"] * 2
        finally:
            await client.aclose()

    asyncio.run(run())


def test_spec_deployment_summary_uses_same_current_ledger_not_all_accounts(monkeypatch):
    async def run():
        repo, calls = setup(monkeypatch, [(200, wire_summary())])
        client = performance_client(repo)
        try:
            service = StrategySpecService(repository=repo, orders_client=client)
            result = await service.list_deployment_performance()
            assert [item.net_pnl for item in result.items] == [197.5, 96.5]
            assert len(calls) == 2
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "replies,code,status",
    [
        (
            [
                (
                    503,
                    {
                        "detail": {
                            "code": "broker_connection_error",
                            "message": "private account detail",
                        }
                    },
                )
            ],
            "ACCOUNT_SCOPE_UNAVAILABLE",
            503,
        ),
        ([(200, wire_summary(verified="false"))], "ACCOUNT_SCOPE_UNAVAILABLE", 503),
        (
            [(200, wire_summary()), (200, wire_summary(account="NEXT_TEST_ACCOUNT"))],
            "ACCOUNT_SCOPE_CHANGED",
            409,
        ),
        (
            [(200, [wire_summary(), wire_summary(account="OTHER_TEST_ACCOUNT")])],
            "ACCOUNT_SCOPE_UNAVAILABLE",
            503,
        ),
    ],
)
def test_spec_preserves_controlled_scope_errors_without_private_details(
    monkeypatch, replies, code, status
):
    async def run():
        repo, _ = setup(monkeypatch, replies)
        client = performance_client(repo)
        try:
            service = StrategySpecService(repository=repo, orders_client=client)
            with pytest.raises(HTTPException) as error:
                await service.list_deployment_performance()
            assert error.value.status_code == status
            assert error.value.detail["code"] == code
            assert "private" not in str(error.value.detail)
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "mutation",
    [{"profileId": "next-profile"}, {"profileRevision": 2}, {"brokerAccountId": "logical-next"}],
)
def test_same_account_binding_change_during_ledger_read_is_rejected(monkeypatch, mutation):
    async def run():
        before = wire_summary()
        repo, calls = setup(monkeypatch, [(200, before), (200, {**before, **mutation})])
        client = performance_client(repo)
        try:
            service = StrategySpecService(repository=repo, orders_client=client)
            with pytest.raises(HTTPException) as error:
                await service.list_deployment_performance()
            assert error.value.status_code == 409
            assert error.value.detail["code"] == "ACCOUNT_SCOPE_CHANGED"
            assert error.value.detail["reason"] == "LEDGER_SCOPE_CHANGED"
            assert len(repo.calls) == 1 and len(calls) == 2
        finally:
            await client.aclose()

    asyncio.run(run())


def test_unbind_during_ledger_read_discards_old_results(monkeypatch):
    async def run():
        repo, calls = setup(
            monkeypatch,
            [
                (200, wire_summary()),
                (503, {"code": "ACCOUNT_SCOPE_UNAVAILABLE", "message": "Binding removed"}),
            ],
        )
        client = performance_client(repo)
        try:
            with pytest.raises(HTTPException) as error:
                await StrategySpecService(
                    repository=repo, orders_client=client
                ).list_deployment_performance()
            assert error.value.status_code == 503
            assert error.value.detail == "ACCOUNT_SCOPE_UNAVAILABLE"
            assert len(repo.calls) == 1 and len(calls) == 2
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("status,payload,code,reason", [
    (503, {"code":"ACCOUNT_SCOPE_UNAVAILABLE","reason":"ACCOUNT_VALUE_INVALID","message":"PRIVATE-ACCOUNT"},
     "ACCOUNT_SCOPE_UNAVAILABLE","ACCOUNT_VALUE_INVALID"),
    (503, {"detail":{"code":"ACCOUNT_SCOPE_UNAVAILABLE","reason":"DATABASE_UNAVAILABLE","message":"PRIVATE-ACCOUNT"}},
     "ACCOUNT_SCOPE_UNAVAILABLE","DATABASE_UNAVAILABLE"),
    (401, {"detail":{"code":"BROKER_ADMIN_AUTHENTICATION_REQUIRED","message":"PRIVATE-ACCOUNT"}},
     "ACCOUNT_SCOPE_UNAVAILABLE","UPSTREAM_AUTHENTICATION_REQUIRED"),
    (503, {"code":"ACCOUNT_SCOPE_UNAVAILABLE","reason":"PRIVATE-ACCOUNT","message":"PRIVATE-ACCOUNT"},
     "ACCOUNT_SCOPE_UNAVAILABLE",None),
])
def test_sdk_gateway_only_propagates_allowlisted_diagnostic(monkeypatch, status, payload, code, reason):
    async def run():
        repo, _ = setup(monkeypatch, [(status, payload)])
        client = performance_client(repo)
        try:
            with pytest.raises(HTTPException) as raised:
                await StrategySpecService(repository=repo, orders_client=client).list_deployment_performance()
            detail = raised.value.detail
            if reason:
                assert detail == {"code":code,"reason":reason,"message":f"{code}: {reason}"}
            else:
                assert detail == code
            assert "PRIVATE-ACCOUNT" not in str(detail)
        finally:
            await client.aclose()
    asyncio.run(run())
