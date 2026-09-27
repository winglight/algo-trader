from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.server.risk import RiskServiceResponseError, RiskServiceUnavailable
from src.server.routes.risk import _require_broker_account, list_exit_templates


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


class _BrokerOrchestrator:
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
            state=SimpleNamespace(broker_switch_orchestrator=_BrokerOrchestrator())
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
