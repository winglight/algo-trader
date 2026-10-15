import json

import pytest
import httpx

from src.server.risk import (
    ExitSettingsPayload,
    OrderEvaluationRequest,
    RiskServiceClient,
    RiskServiceUnavailable,
)


@pytest.mark.asyncio
async def test_risk_client_retries_order_evaluation_on_request_error() -> None:
    attempts = 0
    received_payload = None

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        nonlocal attempts, received_payload
        attempts += 1
        if attempts < 3:
            raise httpx.ConnectError("connect failed", request=request)
        received_payload = json.loads(request.content)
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
    payload = OrderEvaluationRequest(
        symbol="MES",
        side="BUY",
        quantity=1.0,
        metadata={"setupState": "ENTRY_READY"},
    )

    result = await client.evaluate_order(payload)

    assert result.permitted is True
    assert attempts == 3
    assert received_payload["metadata"] == {"setupState": "ENTRY_READY"}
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


class _EndpointResolver:
    def __init__(self) -> None:
        self.url = "http://risk-old:8103"
        self.refresh_calls = 0

    async def resolve(self) -> str:
        return self.url

    async def refresh(self, *, force: bool = False) -> str:
        if force:
            self.refresh_calls += 1
            self.url = "http://risk-new:8103"
        return self.url


@pytest.mark.asyncio
async def test_risk_client_forces_refresh_when_resolver_owner_supports_refresh() -> None:
    resolver = _EndpointResolver()

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "risk-old":
            raise httpx.ConnectError("stale endpoint", request=request)
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/risk/evaluate/order":
            return httpx.Response(
                200,
                json={"permitted": True, "reason": None, "events": []},
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = RiskServiceClient(
        "http://risk-old:8103",
        transport=httpx.MockTransport(_handler),
        base_url_resolver=resolver.resolve,
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
        retry_backoff=0.0,
        retry_max_backoff=0.0,
    )

    payload = OrderEvaluationRequest(symbol="MNQ", side="BUY", quantity=1.0)
    result = await client.evaluate_order(payload)

    assert result.permitted is True
    assert resolver.refresh_calls >= 1
    await client.aclose()


@pytest.mark.asyncio
async def test_upsert_exit_settings_uses_extended_timeout() -> None:
    captured: dict[str, object] = {}

    async def _fake_request(method: str, path: str, **kwargs: object) -> dict[str, object]:
        captured["method"] = method
        captured["path"] = path
        captured.update(kwargs)
        return {}

    client = RiskServiceClient("http://risk-service:8103", timeout=5.0)
    client._request = _fake_request  # type: ignore[method-assign]

    await client.upsert_exit_settings(ExitSettingsPayload(symbol="MYM"))

    assert captured["method"] == "POST"
    assert captured["path"] == "/risk/exit/settings"
    assert float(captured["timeout"]) >= 20.0


@pytest.mark.asyncio
async def test_risk_client_does_not_retry_a_degraded_readiness_response() -> None:
    wait_attempts = 0

    async def _flaky_wait_until_ready() -> None:
        nonlocal wait_attempts
        wait_attempts += 1
        if wait_attempts == 1:
            raise RiskServiceUnavailable("Risk service is not ready")

    async def _fake_send_request(
        *,
        method: str,
        path: str,
        params=None,
        json=None,
        headers=None,
        timeout=None,
    ) -> httpx.Response:
        request = httpx.Request(method, f"http://risk-service:8103{path}")
        return httpx.Response(
            200,
            json={"permitted": True, "reason": None, "events": []},
            request=request,
        )

    client = RiskServiceClient(
        "http://risk-service:8103",
        retry_backoff=0.0,
        retry_max_backoff=0.0,
        evaluation_retry_attempts=1,
    )
    client._wait_until_ready = _flaky_wait_until_ready  # type: ignore[method-assign]
    client._send_request = _fake_send_request  # type: ignore[method-assign]

    payload = OrderEvaluationRequest(symbol="MES", side="BUY", quantity=1.0)
    with pytest.raises(RiskServiceUnavailable):
        await client.evaluate_order(payload)
    assert wait_attempts == 1
    result = await client.evaluate_order(payload)

    assert result.permitted is True
    assert wait_attempts == 2
    await client.aclose()
