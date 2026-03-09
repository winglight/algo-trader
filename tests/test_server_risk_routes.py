from types import SimpleNamespace

import pytest

from src.server.risk import RiskServiceResponseError, RiskServiceUnavailable
from src.server.routes.risk import list_exit_templates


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
