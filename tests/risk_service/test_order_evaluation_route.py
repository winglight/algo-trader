from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.common.orders import OrderSide
from src.risk_service.routes.evaluation import evaluate_order
from src.risk_service.schemas import OrderEvaluationPayload


class _RiskServiceStub:
    def __init__(self) -> None:
        self.resolve_calls: list[str] = []
        self.evaluate_calls = 0

    async def resolve_current_position(self, symbol: str) -> float | None:
        self.resolve_calls.append(symbol)
        return 0.0

    async def evaluate_order(self, _context):
        self.evaluate_calls += 1
        raise AssertionError("evaluate_order should not be called while global halt is active")


class _GlobalRuntimeStub:
    async def describe_halt_status(self) -> dict[str, object]:
        return {
            "daily_halt": True,
            "halt_until": "2026-03-11T00:00:00+00:00",
        }


@pytest.mark.asyncio
async def test_evaluate_order_returns_blocked_response_when_global_halt_active() -> None:
    risk_service = _RiskServiceStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                global_runtime=_GlobalRuntimeStub(),
            )
        )
    )
    payload = OrderEvaluationPayload(symbol="MES", side=OrderSide.BUY, quantity=1.0)

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert response.reason == "risk_global_halt"
    assert len(response.events) == 1
    assert response.events[0].id == "global_halt:daily"
    assert "Global halt is active" in response.events[0].message
    assert risk_service.resolve_calls == ["MES"]
    assert risk_service.evaluate_calls == 0
