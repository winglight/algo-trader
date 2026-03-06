import pytest
import httpx

from src.server.risk import (
    OrderEvaluationRequest,
    RiskServiceClient,
    RiskServiceUnavailable,
)


@pytest.mark.asyncio
async def test_risk_client_retries_order_evaluation_on_request_error() -> None:
    attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise httpx.ConnectError("connect failed", request=request)
        return httpx.Response(
            200,
            json={"permitted": True, "reason": None, "events": []},
        )

    client = RiskServiceClient(
        "http://risk-service:8103",
        transport=httpx.MockTransport(_handler),
        evaluation_retry_attempts=2,
        retry_backoff=0.0,
        retry_max_backoff=0.0,
    )
    payload = OrderEvaluationRequest(symbol="MES", side="BUY", quantity=1.0)

    result = await client.evaluate_order(payload)

    assert result.permitted is True
    assert attempts == 3
    await client.aclose()


@pytest.mark.asyncio
async def test_risk_client_raises_after_retry_exhausted() -> None:
    attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connect failed", request=request)

    client = RiskServiceClient(
        "http://risk-service:8103",
        transport=httpx.MockTransport(_handler),
        evaluation_retry_attempts=2,
        retry_backoff=0.0,
        retry_max_backoff=0.0,
    )
    payload = OrderEvaluationRequest(symbol="MES", side="BUY", quantity=1.0)

    with pytest.raises(RiskServiceUnavailable):
        await client.evaluate_order(payload)

    assert attempts == 3
    await client.aclose()


@pytest.mark.asyncio
async def test_risk_client_allows_degraded_health_for_order_evaluation() -> None:
    attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "degraded"})
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            200,
            json={"permitted": True, "reason": None, "events": []},
        )

    client = RiskServiceClient(
        "http://risk-service:8103",
        transport=httpx.MockTransport(_handler),
        retry_backoff=0.0,
        retry_max_backoff=0.0,
    )
    payload = OrderEvaluationRequest(symbol="MNQ", side="BUY", quantity=1.0)

    result = await client.evaluate_order(payload)

    assert result.permitted is True
    assert attempts == 1
    await client.aclose()
