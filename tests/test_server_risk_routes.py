from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.risk_api import RiskServiceClient
from fastapi import FastAPI, HTTPException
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


@pytest.mark.asyncio
async def test_list_exit_templates_reports_risk_unavailable(licensed_risk) -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(risk_client=_UnavailableRiskClient()))
    )

    with pytest.raises(HTTPException) as error:
        await list_exit_templates(request=request, user=SimpleNamespace())
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_list_exit_templates_reports_upstream_5xx(licensed_risk) -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(risk_client=_ErrorRiskClient()))
    )

    with pytest.raises(HTTPException) as error:
        await list_exit_templates(request=request, user=SimpleNamespace())
    assert error.value.status_code == 502


@pytest.mark.asyncio
async def test_template_fallback_does_not_bypass_license_denial(monkeypatch) -> None:
    monkeypatch.setattr("src.server.license.is_service_licensed", lambda *_: False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(risk_client=_UnavailableRiskClient())))
    with pytest.raises(HTTPException) as error:
        await list_exit_templates(request=request, user=SimpleNamespace())
    assert error.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("account_id", ["broker-account-current", "broker-account-other"])
async def test_global_settings_uses_single_authenticated_identity_read(monkeypatch, licensed_risk, account_id):
    from src.broker_runner.account_routes import router as admin_router
    from src.broker_runner.account_service import BrokerAccountProfileService

    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    monkeypatch.setenv("BROKER_RUNNER_ADMIN_TOKEN", "test-internal-token")
    repo = SimpleNamespace(account_with_profile=AsyncMock(return_value={
        "id": account_id, "profile_id": "other-profile", "broker_account_ref": "SECRET-CANARY",
    }))
    runner = FastAPI()
    runner.include_router(admin_router)
    runner.state.broker_admin_api_token = "test-internal-token"
    runner.state.broker_account_profile_service = BrokerAccountProfileService(repo)
    risk_client = SimpleNamespace(get_global_settings=AsyncMock(return_value={
        "broker_account_id": account_id,
        "settings": {"max_drawdown_ratio": 0.04, "max_loss_streak_trades": 3,
                     "consecutive_loss_days_threshold": 2, "halt_duration_days": 1},
    }))
    app = FastAPI()
    app.include_router(router)
    app.state.risk_client = risk_client
    app.state.broker_switch_orchestrator = SimpleNamespace(control=SimpleNamespace(broker_runner_url="http://runner"))
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace()
    real_client = httpx.AsyncClient
    transports = []

    def internal_client(**kwargs):
        transports.append(kwargs)
        return real_client(transport=httpx.ASGITransport(app=runner), **kwargs)

    async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://main") as client:
        monkeypatch.setattr(httpx, "AsyncClient", internal_client)
        response = await client.get("/risk/global-settings", params={"broker_account_id": account_id})
    assert response.status_code == 200, response.text
    assert response.json()["broker_account_id"] == account_id
    assert "SECRET-CANARY" not in response.text
    assert len(transports) == 1
    repo.account_with_profile.assert_awaited_once_with(account_id)
    risk_client.get_global_settings.assert_awaited_once_with(account_id)


@pytest.mark.asyncio
async def test_position_limits_cross_the_gateway_and_require_an_admin(monkeypatch, licensed_risk):
    account = "paper-account"
    settings = {"max_drawdown_ratio": .05, "max_loss_streak_trades": 3,
                "consecutive_loss_days_threshold": 2, "halt_duration_days": 1,
                "position_quantity_limits": {"MNQ": 2}}
    identity = {"broker_account_id": account, "profile_id": "ibkr_paper"}
    monkeypatch.setattr("src.server.routes.broker_accounts._proxy", AsyncMock(return_value=(200, identity, {})))
    risk_client = RiskServiceClient("http://risk")
    send = AsyncMock(return_value={"broker_account_id": account, "settings": settings})
    monkeypatch.setattr(risk_client, "_request", send)
    app = FastAPI()
    app.include_router(router)
    app.state.risk_client = risk_client
    user = SimpleNamespace(roles=[])
    app.dependency_overrides[get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://main") as client:
        path = f"/risk/global-settings?broker_account_id={account}"
        assert (await client.post(path, json=settings)).status_code == 403
        send.assert_not_awaited()
        user.roles = ["admin"]
        response = await client.post(path, json=settings)
        assert response.status_code == 200, response.text
    assert response.json()["settings"]["position_quantity_limits"] == {"MNQ": 2}
    send.assert_awaited_once_with("POST", "/risk/global-settings", params={"broker_account_id": account}, json=settings)


@pytest.mark.asyncio
@pytest.mark.parametrize("code,expected", [(401, 401), (403, 403), (404, 404), (500, 503), (503, 503)])
async def test_identity_failure_never_calls_risk(monkeypatch, licensed_risk, code, expected):
    proxy = AsyncMock(side_effect=HTTPException(status_code=code, detail="internal-canary"))
    monkeypatch.setattr("src.server.routes.broker_accounts._proxy", proxy)
    app = FastAPI()
    app.include_router(router)
    risk = SimpleNamespace(get_global_settings=AsyncMock())
    app.state.risk_client = risk
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/risk/global-settings", params={"broker_account_id": "missing"})
    assert response.status_code == expected
    risk.get_global_settings.assert_not_awaited()
    if expected in {404, 503}:
        assert "internal-canary" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [None, {}, [], {"broker_account_id": "different", "profile_id": "p"},
    {"broker_account_id": "account", "profile_id": ""}, {"broker_account_id": "account", "profile_id": 1}])
async def test_invalid_identity_fails_closed(monkeypatch, identity):
    monkeypatch.setattr("src.server.routes.broker_accounts._proxy", AsyncMock(return_value=(200, identity, {})))
    with pytest.raises(HTTPException) as error:
        await _require_broker_account(SimpleNamespace(), "account")
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_identity_encodes_account_path_and_propagates_cancellation(monkeypatch):
    import asyncio
    proxy = AsyncMock(return_value=(200, {"broker_account_id": "a/b?c", "profile_id": "p"}, {}))
    monkeypatch.setattr("src.server.routes.broker_accounts._proxy", proxy)
    request = SimpleNamespace()
    assert await _require_broker_account(request, "a/b?c") == "a/b?c"
    proxy.assert_awaited_once_with(request, "GET", "/broker/admin/accounts/a%2Fb%3Fc/identity")
    proxy.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _require_broker_account(request, "account")


@pytest.mark.asyncio
async def test_identity_timeout_is_bounded_and_sanitized(monkeypatch):
    async def timeout(call, timeout):
        assert timeout == 10.0
        call.close()
        raise TimeoutError()
    monkeypatch.setattr("src.server.routes.broker_accounts._proxy", AsyncMock())
    monkeypatch.setattr("src.server.routes.risk.asyncio.wait_for", timeout)
    with pytest.raises(HTTPException) as error:
        await _require_broker_account(SimpleNamespace(), "account")
    assert error.value.status_code == 503
    assert error.value.detail == "broker_account_catalog_unavailable"
