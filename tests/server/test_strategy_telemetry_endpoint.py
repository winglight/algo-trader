import httpx
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("anyio")

from fastapi.testclient import TestClient

from server import AppResources, AppSettings, create_app
from server.strategy import StrategyServiceClient


@pytest.fixture()
def telemetry_test_client() -> TestClient:
    runtime_payload = {
        "runtime": {
            "config": {"timeframe": "15m"},
            "metadata": {"bar_interval": "15m"},
            "subscriptions": [
                {
                    "symbol": "ES",
                    "subscribed_at": "2024-01-01T00:00:00Z",
                    "refreshed_at": "2024-01-01T00:01:00Z",
                }
            ],
            "telemetry": {
                "signal_events": [
                    {
                        "time": "2024-01-01T00:00:10Z",
                        "signal": "BUY",
                        "risk": {"result": "pass"},
                    }
                ],
                "stages": [
                    {
                        "name": "risk-check",
                        "steps": [
                            {
                                "time": "2024-01-01T00:00:05Z",
                                "metric": 0.7,
                                "threshold": 0.5,
                                "comparison": ">=",
                                "passed": True,
                            }
                        ],
                    }
                ],
            },
        }
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/strategies/telemetry-rich/runtime":
            return httpx.Response(200, json=runtime_payload)
        raise AssertionError(f"Unexpected path {request.url.path}")

    client = StrategyServiceClient(
        "http://strategy-service", transport=httpx.MockTransport(handler)
    )
    settings = AppSettings(
        strategy_service_url="http://strategy-service", allow_anonymous_access=True
    )
    resources = AppResources(strategy_client=client)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as app:
        yield app


def test_strategy_telemetry_pulls_additional_runtime_sources(telemetry_test_client: TestClient) -> None:
    response = telemetry_test_client.get("/strategy/telemetry-rich/telemetry")
    assert response.status_code == 200
    payload = response.json()

    assert payload["subscriptions"][0]["interval"] == "15m"
    assert payload["signals"]
    assert payload["signals"][0]["risk"]["result"] == "pass"
    assert payload["processing_log"]
    assert payload["processing_log"][0]["step"] == "risk-check"
