from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.server.risk import RiskServiceResponseError, RiskServiceUnavailable
from src.server.routes.risk import _require_active_broker_account, list_exit_templates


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
async def test_list_exit_templates_returns_empty_on_risk_unavailable() -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(risk_client=_UnavailableRiskClient()))
    )

    payload = await list_exit_templates(request=request, user=SimpleNamespace())

    assert payload == {"items": []}


@pytest.mark.asyncio
async def test_list_exit_templates_returns_empty_on_upstream_5xx() -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(risk_client=_ErrorRiskClient()))
    )

    payload = await list_exit_templates(request=request, user=SimpleNamespace())

    assert payload == {"items": []}


@pytest.mark.asyncio
async def test_global_risk_routes_only_accept_current_broker_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(broker_switch_orchestrator=_BrokerOrchestrator())
        )
    )

    assert (
        await _require_active_broker_account(request, "broker-account-current")
        == "broker-account-current"
    )
    with pytest.raises(HTTPException) as exc_info:
        await _require_active_broker_account(request, "broker-account-other")

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "risk_settings_current_account_only"
