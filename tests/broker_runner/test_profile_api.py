from __future__ import annotations

from fastapi.testclient import TestClient

from src.broker_runner.application import create_app
from src.broker_runner.settings import BrokerRunnerSettings


def test_legacy_profile_api_projects_only_active_manifest() -> None:
    settings = BrokerRunnerSettings(
        service_registry_enabled=False,
        redis_url=None,
    )

    with TestClient(create_app(settings)) as client:
        response = client.get("/broker/profiles")
        validation = client.post("/broker/profiles/sim/validate")
        streams = client.get("/broker/streams/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["registry_mode"] is False
    assert payload["active_profile_id"] == "sim"
    assert [item["profile_id"] for item in payload["profiles"]] == ["sim"]
    assert "entrypoint" not in payload["profiles"][0]
    assert "native" not in payload["profiles"][0]["capabilities"]
    assert validation.status_code == 409
    assert streams.status_code == 200
    assert streams.json() == {
        "active_stream_count": 0,
        "stream_counts": {},
        "adapter_change_allowed": True,
        "blocker": None,
    }


def test_registry_profile_api_keeps_single_active_adapter(monkeypatch) -> None:
    monkeypatch.delenv("BROKER_RUNNER_ADAPTER_ENTRYPOINT", raising=False)
    settings = BrokerRunnerSettings(
        service_registry_enabled=False,
        redis_url=None,
        profile_registry_enabled=True,
        enabled_adapter_ids=("sim", "ibkr_paper"),
        default_adapter_id="sim",
    )

    with TestClient(create_app(settings)) as client:
        response = client.get("/broker/profiles")
        validation = client.post("/broker/profiles/sim/validate")

    payload = response.json()
    assert response.status_code == 200
    assert payload["registry_mode"] is True
    assert payload["active_profile_id"] == "sim"
    assert sum(bool(item["active"]) for item in payload["profiles"]) == 1
    assert {item["profile_id"] for item in payload["profiles"]} == {
        "sim",
        "ibkr_paper",
    }
    assert validation.status_code == 200
    assert validation.json()["valid"] is True
    assert validation.json()["profile_id"] == "sim"
    assert validation.json()["open_orders"] == []
    assert validation.json()["positions"] == []


def test_broker_admin_api_requires_internal_service_authentication() -> None:
    settings = BrokerRunnerSettings(
        service_registry_enabled=False,
        redis_url=None,
        admin_api_token="internal-secret",
    )

    with TestClient(create_app(settings)) as client:
        missing = client.get("/broker/admin/profiles")
        wrong = client.get(
            "/broker/admin/profiles", headers={"X-Broker-Admin-Token": "wrong"}
        )
        authenticated = client.get(
            "/broker/admin/profiles",
            headers={"X-Broker-Admin-Token": "internal-secret"},
        )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert authenticated.status_code == 503
