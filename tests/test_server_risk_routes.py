from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

import pytest
from fastapi import FastAPI, HTTPException

from ati_shared_sdk.common.http_security import get_current_user
from src.server.broker_switch import BrokerAdapterSwitchOrchestrator, HttpBrokerSwitchControl
from src.server.risk import RiskServiceResponseError, RiskServiceUnavailable
from src.server.routes.risk import _require_broker_account, list_exit_templates, router


@pytest.fixture
def licensed_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    # These tests exercise upstream fallback, not the live Redis license state.
    # Direct route calls do not run the application's environment/bootstrap path.
    def require_license(request, service_name, **kwargs):
        assert service_name == "risk"

    monkeypatch.setattr("src.server.routes.risk.require_service_license", require_license)


class _UnavailableRiskClient:
    async def is_ready(self) -> bool:
        return True

    async def list_exit_templates(self):
        raise RiskServiceUnavailable("risk unavailable")


class _ErrorRiskClient:
    async def is_ready(self) -> bool:
        return True

    async def list_exit_templates(self):
        raise RiskServiceResponseError(502, "bad gateway")


class _BrokerControl:
    async def profiles(self):
        return {
            "active_profile_id": "sim_current",
            "profiles": [
                {
                    "profile_id": "sim_current",
                    "current_broker_account_id": "broker-account-current",
                },
                {
                    "profile_id": "sim_other",
                    "current_broker_account_id": "broker-account-other",
                },
            ],
        }


@pytest.mark.asyncio
async def test_list_exit_templates_returns_empty_on_risk_unavailable(licensed_risk) -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(risk_client=_UnavailableRiskClient()))
    )

    payload = await list_exit_templates(request=request, user=SimpleNamespace())

    assert payload == {"items": []}


@pytest.mark.asyncio
async def test_list_exit_templates_returns_empty_on_upstream_5xx(licensed_risk) -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(risk_client=_ErrorRiskClient()))
    )

    payload = await list_exit_templates(request=request, user=SimpleNamespace())

    assert payload == {"items": []}


@pytest.mark.asyncio
async def test_template_fallback_does_not_bypass_license_denial(monkeypatch) -> None:
    monkeypatch.setattr("src.server.license.is_service_licensed", lambda *_: False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(risk_client=_UnavailableRiskClient())))
    with pytest.raises(HTTPException) as error:
        await list_exit_templates(request=request, user=SimpleNamespace())
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_global_risk_routes_accept_any_configured_broker_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                broker_switch_orchestrator=BrokerAdapterSwitchOrchestrator(
                    store=None, control=_BrokerControl()
                )
            )
        )
    )

    assert (
        await _require_broker_account(request, "broker-account-current")
        == "broker-account-current"
    )
    assert (
        await _require_broker_account(request, "broker-account-other")
        == "broker-account-other"
    )
    with pytest.raises(HTTPException) as exc_info:
        await _require_broker_account(request, "broker-account-missing")

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "broker_account_not_found"



@pytest.mark.asyncio
@pytest.mark.parametrize("account_id", ["broker-account-current", "broker-account-other"])
async def test_global_settings_http_uses_real_orchestrator_catalog(
    monkeypatch, licensed_risk, account_id
) -> None:
    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://broker", watchdog_url="http://watchdog", service_urls={}
    )
    control._get = AsyncMock(return_value=await _BrokerControl().profiles())
    # No switch store exists here: catalog reads must not require gate/history reads.
    orchestrator = BrokerAdapterSwitchOrchestrator(store=None, control=control)
    response_payload = {
        "broker_account_id": account_id,
        "settings": {
            "max_drawdown_ratio": 0.04,
            "max_loss_streak_trades": 3,
            "consecutive_loss_days_threshold": 2,
            "halt_duration_days": 1,
        },
    }
    risk_client = SimpleNamespace(get_global_settings=AsyncMock(return_value=response_payload))
    app = FastAPI()
    app.include_router(router)
    app.state.broker_switch_orchestrator = orchestrator
    app.state.risk_client = risk_client
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/risk/global-settings", params={"broker_account_id": account_id})
    assert response.status_code == 200
    assert response.json()["broker_account_id"] == account_id
    assert response.json()["settings"]["max_drawdown_ratio"] == 0.04
    control._get.assert_awaited_once_with("http://broker/broker/profiles")
    risk_client.get_global_settings.assert_awaited_once_with(account_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_global_settings_http_rejects_unknown_or_unavailable_catalog(
    monkeypatch, licensed_risk, failure
) -> None:
    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    control = SimpleNamespace(profiles=AsyncMock(return_value=await _BrokerControl().profiles()))
    if failure:
        control.profiles.side_effect = httpx.ConnectError("broker unavailable")
    app = FastAPI()
    app.include_router(router)
    app.state.broker_switch_orchestrator = BrokerAdapterSwitchOrchestrator(store=None, control=control)
    risk_client = SimpleNamespace(get_global_settings=AsyncMock())
    app.state.risk_client = risk_client
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/risk/global-settings", params={"broker_account_id": "broker-account-missing"}
        )
    assert response.status_code == (503 if failure else 404)
    assert response.json()["detail"] == (
        "broker_account_catalog_unavailable" if failure else "broker_account_not_found"
    )
    risk_client.get_global_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_accepts_nested_broker_account_identity(monkeypatch) -> None:
    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    control = SimpleNamespace(profiles=AsyncMock(return_value={
        "profiles": [{"profile_id": "other", "broker_account": {"id": "nested-account"}}]
    }))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        broker_switch_orchestrator=BrokerAdapterSwitchOrchestrator(store=None, control=control)
    )))
    assert await _require_broker_account(request, "nested-account") == "nested-account"
