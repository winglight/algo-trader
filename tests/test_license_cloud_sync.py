from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.common import license_state
from src.common.license_state import LocalLicenseManager
from src.server.routes import license as license_routes
from src.server.security import AuthenticatedUser, get_current_user


def test_local_license_syncs_environment_and_runtime_lease_from_cloud(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_ENABLE_LOCAL_LICENSE", "1")
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_CLOUD_GATEWAY_URL", "http://cloud-gateway.test")
    monkeypatch.setenv("ATI_CLOUD_SESSION_TOKEN", "session-token")
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    calls: list[tuple[str, str, Mapping[str, Any] | None]] = []

    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(hours=6)).isoformat()
    offline_deadline = (now + timedelta(days=7)).isoformat()

    def fake_cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        calls.append((method, path, json_payload))
        assert base_url == "http://cloud-gateway.test"
        assert session_token == "session-token"
        if path == "/cloud/me/local-environments":
            return {
                "environment": {
                    "id": "env_cloud",
                    "tenantId": "tenant_cloud",
                    "userId": "user_cloud",
                    "status": "active",
                }
            }
        if path == "/cloud/license/runtime-lease":
            return {
                "lease": {
                    "id": "lease_cloud",
                    "environmentId": "env_cloud",
                    "tenantId": "tenant_cloud",
                    "userId": "user_cloud",
                    "status": "active",
                    "allowedServices": ["core", "market_data", "orders", "risk", "strategy", "agents"],
                    "entitlements": {"local_trading.enabled": True, "agents.enabled": True},
                    "createdAt": now.isoformat(),
                    "expiresAt": expires_at,
                    "offlineHardDeadlineAt": offline_deadline,
                }
            }
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    state = manager.sync_with_cloud(username="local-user")

    assert [path for _, path, _ in calls] == [
        "/cloud/me/local-environments",
        "/cloud/license/runtime-lease",
    ]
    assert state["license_state"] == "active"
    assert state["environment_id"] == "env_cloud"
    assert state["runtime_lease"]["cloud_lease_id"] == "lease_cloud"
    assert "api" in state["allowed_services"]
    assert "agents" in state["allowed_services"]
    assert state["cloud_authorization"]["gateway_url"] == "http://cloud-gateway.test"
    assert state["cloud_authorization"]["session_token"] is None
    assert state["cloud_authorization"]["session_token_present"] is True

    raw_state = manager.load_state()
    assert raw_state["cloud_authorization"]["session_token"] == "session-token"


def test_local_license_renews_and_heartbeats_cloud_runtime_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_ENABLE_LOCAL_LICENSE", "1")
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_CLOUD_GATEWAY_URL", "http://cloud-gateway.test")
    monkeypatch.delenv("ATI_CLOUD_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    paths: list[str] = []

    def fake_cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        paths.append(path)
        assert session_token == "stored-session-token"
        if path.endswith("/renew"):
            return {
                "lease": {
                    "id": "lease_cloud",
                    "environmentId": "env_cloud",
                    "tenantId": "tenant_cloud",
                    "userId": "user_cloud",
                    "status": "active",
                    "allowedServices": ["core", "studio"],
                    "entitlements": {"local_trading.enabled": True, "studio.enabled": True},
                    "createdAt": "2026-06-01T00:00:00+00:00",
                    "expiresAt": "2026-06-01T07:00:00+00:00",
                    "offlineHardDeadlineAt": "2026-06-08T00:00:00+00:00",
                    "renewedAt": "2026-06-01T01:00:00+00:00",
                }
            }
        if path.endswith("/heartbeat"):
            return {
                "lease": {
                    "id": "lease_cloud",
                    "environmentId": "env_cloud",
                    "tenantId": "tenant_cloud",
                    "userId": "user_cloud",
                    "status": "active",
                    "allowedServices": ["core", "studio"],
                    "entitlements": {"local_trading.enabled": True, "studio.enabled": True},
                    "createdAt": "2026-06-01T00:00:00+00:00",
                    "expiresAt": "2026-06-01T07:00:00+00:00",
                    "offlineHardDeadlineAt": "2026-06-08T00:00:00+00:00",
                    "lastHeartbeatAt": "2026-06-01T01:30:00+00:00",
                }
            }
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.save_state(
        {
            **license_state._default_state(),
            "license_state": "active",
            "environment_id": "env_cloud",
            "runtime_lease": {
                "cloud_lease_id": "lease_cloud",
                "tenant_id": "tenant_cloud",
                "user_id": "user_cloud",
                "expires_at": "2026-06-01T06:00:00+00:00",
                "offline_hard_deadline_at": "2026-06-08T00:00:00+00:00",
            },
            "cloud_authorization": {
                "enabled": True,
                "gateway_url": "http://cloud-gateway.test",
                "environment_id": "env_cloud",
                "runtime_lease_id": "lease_cloud",
                "session_token": "stored-session-token",
            },
        }
    )

    renewed = manager.renew_runtime_lease()
    assert renewed["runtime_lease"]["renewed_at"] == "2026-06-01T01:00:00+00:00"
    assert "strategy_studio" in renewed["allowed_services"]

    heartbeat = manager.heartbeat_runtime_lease()
    assert heartbeat["runtime_lease"]["last_heartbeat_at"] == "2026-06-01T01:30:00+00:00"
    assert paths == [
        "/cloud/license/runtime-lease/lease_cloud/renew",
        "/cloud/license/runtime-lease/lease_cloud/heartbeat",
    ]


def test_license_cloud_sync_route_binds_environment_and_fetches_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_ENABLE_LOCAL_LICENSE", "1")
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    def fake_cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        assert base_url == "http://cloud-gateway.test"
        assert session_token == "session-token"
        if path == "/cloud/me/local-environments":
            return {
                "environment": {
                    "id": "env_route",
                    "tenantId": "tenant_route",
                    "userId": "user_route",
                    "status": "active",
                }
            }
        if path == "/cloud/license/runtime-lease":
            return {
                "lease": {
                    "id": "lease_route",
                    "environmentId": "env_route",
                    "tenantId": "tenant_route",
                    "userId": "user_route",
                    "status": "active",
                    "allowedServices": ["core", "market_data"],
                    "entitlements": {"local_trading.enabled": True},
                    "createdAt": "2026-06-01T00:00:00+00:00",
                    "expiresAt": "2026-06-01T06:00:00+00:00",
                    "offlineHardDeadlineAt": "2026-06-08T00:00:00+00:00",
                }
            }
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    app = FastAPI()
    manager = LocalLicenseManager(tmp_path / "license_state.json")
    app.state.license_manager = manager
    app.include_router(license_routes.router)

    def user() -> AuthenticatedUser:
        now = datetime.now(timezone.utc)
        return AuthenticatedUser(
            username="tester",
            roles=(),
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
        )

    app.dependency_overrides[get_current_user] = user
    response = TestClient(app).post(
        "/license/cloud/sync",
        json={
            "cloud_session_token": "session-token",
            "cloud_gateway_url": "http://cloud-gateway.test",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["environment_id"] == "env_route"
    assert payload["runtime_lease"]["cloud_lease_id"] == "lease_route"
    assert "market_data" in payload["allowed_services"]
    assert payload["cloud_authorization"]["session_token"] is None
    assert payload["cloud_authorization"]["session_token_present"] is True


def test_local_license_fetches_bound_cloud_account_summary(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_ENABLE_LOCAL_LICENSE", "1")
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    def fake_cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        assert base_url == "https://ati-gateway.broyustudio.com"
        assert session_token == "stored-session-token"
        assert json_payload is None
        if path == "/auth/me":
            return {
                "user": {
                    "id": "user_cloud",
                    "email": "cloud@example.com",
                    "displayName": "Cloud User",
                }
            }
        if path == "/cloud/me/credits":
            return {
                "balance": 1234,
                "purchased": 2000,
                "spent": 766,
            }
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.save_state(
        {
            **license_state._default_state(),
            "license_state": "active",
            "environment_id": "env_cloud",
            "cloud_authorization": {
                "enabled": True,
                "gateway_url": "https://ati-gateway.broyustudio.com",
                "environment_id": "env_cloud",
                "runtime_lease_id": "lease_cloud",
                "session_token": "stored-session-token",
            },
        }
    )

    summary = manager.fetch_cloud_account_summary()
    assert summary["user"]["display_name"] == "Cloud User"
    assert summary["credits"]["balance"] == 1234
    assert summary["gateway_url"] == "https://ati-gateway.broyustudio.com"


def test_service_registration_requires_active_runtime_lease_for_non_bootstrap_services(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_ENABLE_LOCAL_LICENSE", "1")
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.save_state(
        {
            **license_state._default_state(),
            "license_state": "unbound",
            "allowed_services": ["api", "frontend", "service-watchdog", "orders"],
            "runtime_lease": None,
        }
    )

    assert manager.is_service_allowed("api", purpose="registration") is True
    assert manager.is_service_allowed("orders", purpose="registration") is False

    active = manager.load_state()
    active["license_state"] = "active"
    future_now = datetime.now(timezone.utc)
    active["runtime_lease"] = {
        "cloud_lease_id": "lease_cloud",
        "expires_at": (future_now + timedelta(hours=6)).isoformat(),
        "offline_hard_deadline_at": (future_now + timedelta(days=7)).isoformat(),
    }
    manager.save_state(active)
    assert manager.is_service_allowed("orders", purpose="registration") is True

    grace = manager.load_state()
    grace["license_state"] = "grace_offline"
    manager.save_state(grace)
    assert manager.is_service_allowed("orders", purpose="registration") is False


def test_legacy_license_state_without_install_timestamps_expires_from_persisted_history(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_ENABLE_LOCAL_LICENSE", "1")
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    legacy_created_at = "2026-05-08T03:25:59.434276+00:00"
    legacy_updated_at = "2026-05-08T03:25:59.458941+00:00"
    manager.path.write_text(
        """
{
  "license_state": "trialing",
  "environment_id": "env_legacy",
  "install_id": "inst_legacy",
  "machine_fingerprint_hash": "sha256:legacy",
  "activation_required": false,
  "activation_session_id": "act_legacy",
  "last_online_at": "2026-05-08T03:25:59.458878+00:00",
  "updated_at": "2026-05-08T03:25:59.458941+00:00",
  "subscription": {
    "status": "trialing",
    "plan_code": "pro",
    "billing_interval": "monthly",
    "trial_days": 7,
    "trial_ends_at": "2026-05-15T03:25:59.436463+00:00",
    "current_period_end": null,
    "auto_convert_to_billing_interval": "monthly"
  },
  "runtime_lease": null,
  "allowed_services": ["api", "frontend", "service-watchdog", "orders"],
  "activation_sessions": {
    "act_legacy": {
      "id": "act_legacy",
      "selected_plan_code": "pro",
      "selected_billing_interval": "monthly",
      "status": "completed",
      "return_url": "/onboarding",
      "created_at": "2026-05-08T03:25:59.434276+00:00",
      "expires_at": "2026-05-08T04:25:59.434282+00:00",
      "checkout_completed_at": "2026-05-08T03:25:59.436463+00:00",
      "completed_at": "2026-05-08T03:25:59.448204+00:00"
    }
  }
}
""".strip(),
        encoding="utf-8",
    )

    state = manager.snapshot()

    assert state["installed_at"] == legacy_created_at
    assert state["binding_grace_expires_at"] == "2026-05-09T03:25:59.434276+00:00"
    assert state["updated_at"] == legacy_updated_at
    assert state["activation_required"] is True
    assert manager.is_service_allowed("orders") is False
    assert manager.is_service_allowed("api") is True
