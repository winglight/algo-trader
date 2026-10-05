from fastapi.testclient import TestClient

from src.broker_runner.application import create_app
from src.broker_runner.settings import BrokerRunnerSettings


def test_runner_registers_options_routes_but_cannot_bypass_unconfigured_registry(monkeypatch):
    monkeypatch.delenv("ATI_OPTIONS_SERVICE_TOKENS", raising=False)
    app = create_app(BrokerRunnerSettings(profile_registry_enabled=False, service_registry_enabled=False))
    # No lifespan: no broker connections or external services in this check.
    client = TestClient(app)
    assert any(route.path == "/broker/options/v1/context" for route in app.routes)
    response = client.post("/broker/options/v1/context", json={})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_AUTH_UNCONFIGURED"
