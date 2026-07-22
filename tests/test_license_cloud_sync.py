from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common import license_state
from ati_shared_sdk.common.license_state import LocalLicenseManager
from src.server.routes import license as license_routes
from src.server.security import AuthenticatedUser, get_current_user


def test_expired_license_keeps_login_shell_and_projects_membership_reason(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))
    manager = LocalLicenseManager(tmp_path / "license_state.json")
    state = manager.load_state()
    state.update(
        {
            "license_state": "expired_hard",
            "activation_required": True,
            "environment_id": "env_expired",
            "runtime_lease": {
                "cloud_lease_id": "lease_expired",
                "expires_at": "2026-07-20T00:00:00+00:00",
                "offline_hard_deadline_at": "2026-07-21T00:00:00+00:00",
            },
        }
    )
    manager.save_state(state)

    snapshot = manager.snapshot()

    assert snapshot["onboarding_reason"] == "membership_expired"
    assert manager.is_service_allowed("api") is True
    assert manager.is_service_allowed("frontend") is True
    assert manager.is_service_allowed("orders") is False


def test_expired_unbound_trial_projects_trial_ended_reason(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))
    manager = LocalLicenseManager(tmp_path / "license_state.json")
    state = manager.load_state()
    state.update(
        {
            "license_state": "trialing",
            "activation_required": True,
            "environment_id": None,
            "installed_at": "2019-12-30T00:00:00+00:00",
            "binding_grace_expires_at": "2019-12-31T00:00:00+00:00",
            "runtime_lease": None,
            "subscription": {
                **dict(state.get("subscription") or {}),
                "status": "trialing",
                "trial_ends_at": "2020-01-01T00:00:00+00:00",
            },
        }
    )
    manager.save_state(state)
    manager.set_boot_install_anchor(
        {
            "install_id": state["install_id"],
            "installed_at": "2019-12-30T00:00:00+00:00",
            "binding_grace_expires_at": "2019-12-31T00:00:00+00:00",
        }
    )

    assert manager.snapshot()["onboarding_reason"] == "trial_ended"


def test_unbound_membership_projects_cloud_membership_unbound_reason(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))
    manager = LocalLicenseManager(tmp_path / "license_state.json")
    state = manager.load_state()
    state.update(
        {
            "license_state": "unbound",
            "activation_required": True,
            "environment_id": None,
            "installed_at": "2019-12-30T00:00:00+00:00",
            "binding_grace_expires_at": "2019-12-31T00:00:00+00:00",
            "runtime_lease": None,
            "subscription": {
                **dict(state.get("subscription") or {}),
                "status": "inactive",
                "trial_ends_at": None,
            },
        }
    )
    manager.save_state(state)
    manager.set_boot_install_anchor(
        {
            "install_id": state["install_id"],
            "installed_at": "2019-12-30T00:00:00+00:00",
            "binding_grace_expires_at": "2019-12-31T00:00:00+00:00",
        }
    )

    assert manager.snapshot()["onboarding_reason"] == "cloud_membership_unbound"


def test_local_license_syncs_environment_and_runtime_lease_from_cloud(
    tmp_path: Path,
    monkeypatch,
) -> None:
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
        runtime_access_token: str | None = None,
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
            now = datetime.now(timezone.utc)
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
        if path == "/cloud/license/runtime-lease/lease_cloud/access-token":
            return {
                "runtimeToken": "runtime-token",
                "runtimeTokenExpiresAt": offline_deadline,
            }
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    state = manager.sync_with_cloud(username="local-user")

    assert [path for _, path, _ in calls] == [
        "/cloud/me/local-environments",
        "/cloud/license/runtime-lease",
        "/cloud/license/runtime-lease/lease_cloud/access-token",
    ]
    assert state["license_state"] == "active"
    assert state["environment_id"] == "env_cloud"
    assert state["runtime_lease"]["cloud_lease_id"] == "lease_cloud"
    assert "api" in state["allowed_services"]
    assert "agents" in state["allowed_services"]
    assert state["cloud_authorization"]["gateway_url"] == "http://cloud-gateway.test"
    assert state["cloud_authorization"]["session_token"] is None
    assert state["cloud_authorization"]["session_token_present"] is True
    assert state["cloud_authorization"]["runtime_access_token"] is None
    assert state["cloud_authorization"]["runtime_access_token_present"] is True

    raw_state = manager.load_state()
    assert raw_state["cloud_authorization"]["session_token"] == "session-token"
    assert raw_state["cloud_authorization"]["runtime_access_token"] == "runtime-token"
    persisted = json.loads(manager.path.read_text(encoding="utf-8"))
    assert persisted["installed_at"] is None if "installed_at" in persisted else True
    assert persisted["binding_grace_expires_at"] is None if "binding_grace_expires_at" in persisted else True


def test_cloud_sync_enforces_local_license_without_enable_env_flag(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_CLOUD_GATEWAY_URL", "http://cloud-gateway.test")
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    calls: list[str] = []

    def fake_cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str,
        runtime_access_token: str | None = None,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        calls.append(path)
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
            now = datetime.now(timezone.utc)
            return {
                "lease": {
                    "id": "lease_cloud",
                    "environmentId": "env_cloud",
                    "tenantId": "tenant_cloud",
                    "userId": "user_cloud",
                    "status": "active",
                    "allowedServices": ["core", "market_data"],
                    "entitlements": {"local_trading.enabled": True},
                    "createdAt": now.isoformat(),
                    "expiresAt": (now + timedelta(hours=6)).isoformat(),
                    "offlineHardDeadlineAt": (now + timedelta(days=7)).isoformat(),
                }
            }
        if path == "/cloud/license/runtime-lease/lease_cloud/access-token":
            return {
                "runtimeToken": "runtime-token",
                "runtimeTokenExpiresAt": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
            }
        if path == "/cloud/auth/me":
            return {
                "user": {
                    "id": "user_cloud",
                    "email": "cloud@example.com",
                    "displayName": "Cloud User",
                }
            }
        if path == "/cloud/me/credits":
            return {"balance": 1000, "purchased": 0, "spent": 0}
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    snapshot = manager.sync_with_cloud(
        username="local-user",
        base_url="http://cloud-gateway.test",
        session_token="session-token",
    )

    assert calls == [
        "/cloud/me/local-environments",
        "/cloud/license/runtime-lease",
        "/cloud/license/runtime-lease/lease_cloud/access-token",
    ]
    assert snapshot["license_state"] == "active"
    assert snapshot["cloud_authorization"]["enabled"] is True
    assert snapshot["cloud_authorization"]["environment_id"] == "env_cloud"
    assert snapshot["cloud_authorization"]["session_token"] is None
    assert snapshot["cloud_authorization"]["session_token_present"] is True
    assert snapshot["cloud_authorization"]["runtime_access_token"] is None
    assert snapshot["cloud_authorization"]["runtime_access_token_present"] is True

    raw_state = manager.load_state()
    assert raw_state["license_state"] == "active"
    assert raw_state["cloud_authorization"]["enabled"] is True
    summary = manager.fetch_cloud_account_summary()
    assert summary["license_snapshot"]["license_state"] == "active"
    assert summary["local_environment_binding"]["environment_id"] == "env_cloud"
    assert summary["local_environment_binding"]["active"] is True
    persisted = json.loads(manager.path.read_text(encoding="utf-8"))
    assert persisted["cloud_authorization"]["session_token"] == "session-token"
    assert persisted["cloud_authorization"]["runtime_access_token"] == "runtime-token"


def test_valid_local_license_allows_full_local_trading_service_suite(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.save_state(
        {
            **license_state._default_state(),
            "license_state": "active",
            "runtime_lease": {
                "expires_at": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat(),
                "offline_hard_deadline_at": (
                    datetime.now(timezone.utc) + timedelta(days=7)
                ).isoformat(),
            },
            "allowed_services": list(license_state.PRO_ALLOWED_SERVICES),
        }
    )

    for service in [
        "api",
        "broker-runner",
        "account",
        "orders",
        "market-data",
        "risk",
        "strategy",
        "audit-service",
        "simulation-service",
        "strategy-spec-service",
    ]:
        assert manager.is_service_allowed(service), service


def test_local_license_renews_and_heartbeats_cloud_runtime_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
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
        runtime_access_token: str | None = None,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        paths.append(path)
        assert session_token == "stored-session-token"
        assert runtime_access_token is None
        if path.endswith("/renew"):
            return {
                "lease": {
                    "id": "lease_cloud",
                    "environmentId": "env_cloud",
                    "tenantId": "tenant_cloud",
                    "userId": "user_cloud",
                    "status": "active",
                    "allowedServices": ["core", "strategy_spec"],
                    "entitlements": {
                        "local_trading.enabled": True,
                        "local_trading.services": ["strategy_spec"],
                    },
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
                    "allowedServices": ["core", "strategy_spec"],
                    "entitlements": {
                        "local_trading.enabled": True,
                        "local_trading.services": ["strategy_spec"],
                    },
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
                "runtime_access_token": "expired-runtime-token",
                "runtime_access_token_expires_at": "2026-06-01T00:00:00+00:00",
            },
        }
    )

    renewed = manager.renew_runtime_lease()
    assert renewed["runtime_lease"]["renewed_at"] == "2026-06-01T01:00:00+00:00"
    assert "strategy_spec" in renewed["allowed_services"]

    heartbeat = manager.heartbeat_runtime_lease()
    assert heartbeat["runtime_lease"]["last_heartbeat_at"] == "2026-06-01T01:30:00+00:00"
    assert "strategy_spec" in heartbeat["allowed_services"]
    assert paths == [
        "/cloud/license/runtime-lease/lease_cloud/renew",
        "/cloud/license/runtime-lease/lease_cloud/heartbeat",
    ]


def test_local_install_anchor_comes_from_cloud_and_is_not_persisted_to_file(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_CLOUD_GATEWAY_URL", "http://cloud-gateway.test")
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    def fake_cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str | None = None,
        json_payload: Mapping[str, Any] | None = None,
        require_session_token: bool = True,
    ) -> dict[str, Any]:
        assert method == "POST"
        assert path == "/cloud/local-installations/bootstrap"
        assert base_url == "http://cloud-gateway.test"
        assert session_token is None
        assert require_session_token is False
        assert json_payload is not None
        assert json_payload["installId"].startswith("inst_")
        return {
            "installation": {
                "id": "linst_test",
                "installId": json_payload["installId"],
                "fingerprint": json_payload["fingerprint"],
                "createdAt": "2026-06-01T00:00:00+00:00",
            }
        }

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    anchor = manager.sync_install_anchor_with_cloud()
    snapshot = manager.snapshot()
    persisted = json.loads(manager.path.read_text(encoding="utf-8"))

    assert anchor["installed_at"] == "2026-06-01T00:00:00+00:00"
    assert anchor["binding_grace_expires_at"] == "2026-06-02T00:00:00+00:00"
    assert snapshot["installed_at"] == "2026-06-01T00:00:00+00:00"
    assert snapshot["binding_grace_expires_at"] == "2026-06-02T00:00:00+00:00"
    assert snapshot["activation_required"] is True
    assert persisted.get("installed_at") is None
    assert persisted.get("binding_grace_expires_at") is None
    assert persisted["subscription"]["trial_ends_at"] is None


def test_local_install_anchor_cache_uses_boot_scoped_redis_ttl(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.set_boot_install_anchor(
        {
            "install_id": "inst_test",
            "installed_at": "2026-07-05T00:00:00+00:00",
            "binding_grace_expires_at": "2026-07-05T12:00:00+00:00",
        }
    )

    class FakeRedis:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, int]] = []

        async def set(self, key: str, value: str, ex: int) -> bool:
            self.calls.append((key, value, ex))
            return True

    fake_redis = FakeRedis()
    now = datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(license_state, "datetime", FrozenDatetime)

    import asyncio

    result = asyncio.run(
        manager.cache_boot_install_anchor(
            fake_redis,
            boot_id="boot_123",
            boot_started_at=datetime(2026, 7, 5, 9, 0, tzinfo=timezone.utc),
        )
    )

    assert result is True
    assert fake_redis.calls
    key, value, ex = fake_redis.calls[0]
    assert key == "license:boot-install-anchor:boot_123:inst_test"
    assert json.loads(value)["installed_at"] == "2026-07-05T00:00:00+00:00"
    assert ex == 7200


def test_license_cloud_sync_route_binds_environment_and_fetches_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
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
        if path == "/cloud/license/runtime-lease/lease_route/access-token":
            return {
                "runtimeToken": "runtime-route-token",
                "runtimeTokenExpiresAt": "2026-06-08T00:00:00+00:00",
            }
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    recovery_calls: list[dict[str, Any]] = []

    async def fake_recover(snapshot: dict[str, Any]) -> dict[str, Any]:
        recovery_calls.append(snapshot)
        return {
            "service": "local-runtime",
            "attempted": True,
            "succeeded": True,
            "services": [
                {
                    "service": "market-data",
                    "attempted": True,
                    "succeeded": True,
                }
            ],
        }

    monkeypatch.setattr(
        license_routes,
        "_recover_local_runtime_services_after_cloud_sync",
        fake_recover,
    )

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
    assert payload["runtime_recovery"]["service"] == "local-runtime"
    assert payload["runtime_recovery"]["succeeded"] is True
    assert payload["runtime_recovery"]["services"][0]["service"] == "market-data"
    assert recovery_calls
    assert recovery_calls[0]["environment_id"] == "env_route"


def test_cloud_bind_request_is_created_by_local_backend(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))
    calls: list[tuple[str, str, str, Mapping[str, Any] | None, bool]] = []

    def fake_cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str | None = None,
        runtime_access_token: str | None = None,
        json_payload: Mapping[str, Any] | None = None,
        require_session_token: bool = True,
    ) -> dict[str, Any]:
        calls.append((method, path, base_url, json_payload, require_session_token))
        return {
            "studioUrl": "https://studio.example.test/workflows?bindRequest=one-time-token",
            "expiresAt": "2026-07-14T00:10:00+00:00",
        }

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)
    monkeypatch.setattr(
        license_routes,
        "cloud_gateway_service_url_from_request",
        lambda request: "http://cloud-gateway:8200",
    )
    app = FastAPI()
    app.state.license_manager = LocalLicenseManager(tmp_path / "license_state.json")
    app.include_router(license_routes.router)

    def user() -> AuthenticatedUser:
        now = datetime.now(timezone.utc)
        return AuthenticatedUser(username="tester", roles=(), issued_at=now, expires_at=now + timedelta(minutes=5))

    app.dependency_overrides[get_current_user] = user
    response = TestClient(app).post(
        "/license/cloud/bind-request",
        json={"local_origin": "http://localhost:5173"},
    )

    assert response.status_code == 200
    assert response.json()["studioUrl"].startswith("https://studio.example.test/")
    assert calls[0][0:3] == ("POST", "/cloud/local-bind-requests", "http://cloud-gateway:8200")
    assert calls[0][3] is not None
    assert calls[0][3]["metadata"] == {"localOrigin": "http://localhost:5173"}
    assert calls[0][4] is False


def test_cloud_sync_recovery_delegates_local_runtime_restart_to_watchdog(monkeypatch) -> None:
    requests: list[tuple[str, Mapping[str, Any]]] = []

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return {"succeeded": True, "service": "broker-runner"}

    class FakeAsyncClient:
        def __init__(self, *, timeout: float) -> None:
            assert timeout == 8.0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, *, json: Mapping[str, Any]):
            requests.append((url, json))
            return FakeResponse()

    monkeypatch.setenv("SERVICE_WATCHDOG_URL", "http://service-watchdog:8110")
    monkeypatch.setattr(license_routes.httpx, "AsyncClient", FakeAsyncClient)

    import asyncio

    result = asyncio.run(
        license_routes._recover_local_runtime_services_after_cloud_sync(
            {
                "allowed_services": [
                    "api",
                    "broker_runner",
                    "account",
                    "simulation",
                    "audit",
                    "strategy_spec",
                ]
            }
        )
    )

    assert result is not None
    assert result["service"] == "local-runtime"
    assert result["attempted"] is True
    assert result["succeeded"] is True
    assert requests == [
        (
            "http://service-watchdog:8110/watchdog/actions/services/broker-runner/restart",
            {
                "reason": "license_cloud_sync_completed",
                "source": "license.cloud.sync",
            },
        ),
        (
            "http://service-watchdog:8110/watchdog/actions/services/account/restart",
            {
                "reason": "license_cloud_sync_completed",
                "source": "license.cloud.sync",
            },
        ),
        (
            "http://service-watchdog:8110/watchdog/actions/services/audit/restart",
            {
                "reason": "license_cloud_sync_completed",
                "source": "license.cloud.sync",
            },
        ),
        (
            "http://service-watchdog:8110/watchdog/actions/services/simulation/restart",
            {
                "reason": "license_cloud_sync_completed",
                "source": "license.cloud.sync",
            },
        ),
        (
            "http://service-watchdog:8110/watchdog/actions/services/strategy-spec/restart",
            {
                "reason": "license_cloud_sync_completed",
                "source": "license.cloud.sync",
            },
        )
    ]
    assert [item["service"] for item in result["services"]] == [
        "broker-runner",
        "account",
        "audit",
        "simulation",
        "strategy-spec",
    ]


def test_cloud_sync_recovery_exposes_watchdog_restart_failure(monkeypatch) -> None:
    class FakeResponse:
        text = ""

        def __init__(self, service: str, status_code: int) -> None:
            self.service = service
            self.status_code = status_code

        def json(self) -> dict[str, Any]:
            if self.status_code == 200:
                return {"succeeded": True, "service": self.service}
            return {
                "succeeded": False,
                "service": self.service,
                "detail": "docker request failed: permission denied",
            }

    class FakeAsyncClient:
        def __init__(self, *, timeout: float) -> None:
            assert timeout == 8.0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, *, json: Mapping[str, Any]):
            if url.endswith("/account/restart"):
                return FakeResponse("account", 503)
            return FakeResponse("broker-runner", 200)

    monkeypatch.setenv("SERVICE_WATCHDOG_URL", "http://service-watchdog:8110")
    monkeypatch.setattr(license_routes.httpx, "AsyncClient", FakeAsyncClient)

    import asyncio

    result = asyncio.run(
        license_routes._recover_local_runtime_services_after_cloud_sync(
            {"allowed_services": ["api", "broker_runner", "account"]}
        )
    )

    assert result is not None
    assert result["attempted"] is True
    assert result["succeeded"] is False
    assert result["reason"] == "watchdog_restart_failed"
    assert result["detail"] == "account: docker request failed: permission denied"
    assert result["services"][0]["service"] == "broker-runner"
    assert result["services"][0]["succeeded"] is True
    assert result["services"][1]["service"] == "account"
    assert result["services"][1]["status_code"] == 503


def test_local_license_fetches_bound_cloud_account_summary(
    tmp_path: Path,
    monkeypatch,
) -> None:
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
        if path == "/cloud/auth/me":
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

    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.save_state(
        {
            **license_state._default_state(),
            "license_state": "active",
            "environment_id": "env_cloud",
            "runtime_lease": {
                "sub": "env_cloud",
                "cloud_lease_id": "lease_cloud",
                "user_id": "user_cloud",
                "tenant_id": "tenant_cloud",
                "expires_at": (now + timedelta(hours=6)).isoformat(),
                "offline_hard_deadline_at": (now + timedelta(days=7)).isoformat(),
            },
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


def test_cloud_account_summary_failure_does_not_revoke_active_runtime_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")

    calls: list[str] = []

    def fake_cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str,
        runtime_access_token: str | None = None,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        calls.append(path)
        if path == "/cloud/auth/me":
            raise PermissionError("cloud_request_failed:401:not_authenticated")
        if path == "/cloud/me/credits":
            return {"balance": 0, "purchased": 0, "spent": 0}
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.save_state(
        {
            **license_state._default_state(),
            "license_state": "active",
            "activation_required": False,
            "environment_id": "env_cloud",
            "runtime_lease": {
                "sub": "env_cloud",
                "cloud_lease_id": "lease_cloud",
                "user_id": "user_cloud",
                "tenant_id": "tenant_cloud",
                "expires_at": (now + timedelta(hours=6)).isoformat(),
                "offline_hard_deadline_at": (now + timedelta(days=7)).isoformat(),
            },
            "allowed_services": ["core", "market_data"],
            "cloud_authorization": {
                "enabled": True,
                "gateway_url": "https://ati-gateway.broyustudio.com",
                "environment_id": "env_cloud",
                "runtime_lease_id": "lease_cloud",
                "runtime_access_token": "runtime-token",
            },
        }
    )

    summary = manager.fetch_cloud_account_summary()
    state = manager.load_state()

    assert calls == ["/cloud/auth/me"]
    assert summary["local_environment_binding"]["active"] is True
    assert state["license_state"] == "active"
    assert state["activation_required"] is False
    assert state["runtime_lease"]["cloud_lease_id"] == "lease_cloud"


def test_service_registration_remains_available_for_discovery_when_binding_is_recoverable(
    tmp_path: Path,
    monkeypatch,
) -> None:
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
    assert manager.is_service_allowed("orders", purpose="registration") is True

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
    assert manager.is_service_allowed("orders", purpose="registration") is True

    revoked = manager.load_state()
    revoked["license_state"] = "revoked"
    manager.save_state(revoked)
    assert manager.is_service_allowed("orders", purpose="registration") is False


def test_strategy_spec_license_expands_required_local_dependencies(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.save_state(
        {
            **license_state._default_state(),
            "license_state": "active",
            "allowed_services": ["strategy_spec"],
            "runtime_lease": {
                "cloud_lease_id": "lease_cloud",
                "expires_at": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat(),
                "offline_hard_deadline_at": (
                    datetime.now(timezone.utc) + timedelta(days=7)
                ).isoformat(),
            },
        }
    )

    snapshot = manager.snapshot()
    allowed = set(snapshot["allowed_services"])
    assert {"strategy_spec", "risk", "market_data", "orders", "broker_runner"} <= allowed
    assert manager.is_service_allowed("strategy-spec") is True
    assert manager.is_service_allowed("risk") is True
    assert manager.is_service_allowed("market-data") is True


def test_expired_online_lease_keeps_bound_runtime_available_until_hard_deadline(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))
    manager = LocalLicenseManager(tmp_path / "license_state.json")
    now = datetime.now(timezone.utc)
    manager.save_state(
        {
            **manager.load_state(),
            "license_state": "active",
            "activation_required": False,
            "allowed_services": ["risk"],
            "runtime_lease": {
                "cloud_lease_id": "lease_grace",
                "expires_at": (now - timedelta(minutes=1)).isoformat(),
                "offline_hard_deadline_at": (now + timedelta(days=1)).isoformat(),
            },
        }
    )

    snapshot = manager.snapshot()

    assert snapshot["license_state"] == "grace_offline"
    assert snapshot["activation_required"] is False
    assert manager.is_service_allowed("risk") is True


def test_broker_runner_is_allowed_for_legacy_market_data_license(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    manager.save_state(
        {
            **license_state._default_state(),
            "license_state": "trialing",
            "allowed_services": ["api", "market_data"],
            "runtime_lease": None,
        }
    )

    snapshot = manager.snapshot()

    assert "broker_runner" in snapshot["allowed_services"]
    assert manager.is_service_allowed("broker-runner") is True


def test_legacy_license_state_without_install_timestamps_expires_from_persisted_history(
    tmp_path: Path,
    monkeypatch,
) -> None:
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

def test_default_license_artifacts_migrate_from_legacy_logs_directory_to_redis(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Existing VPS bindings survive the move out of the log directory."""

    monkeypatch.delenv("ATI_LICENSE_STATE_PATH", raising=False)
    monkeypatch.delenv("ATI_LICENSE_INSTALL_SECRET_PATH", raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://license-test")
    monkeypatch.setattr(license_state, "_project_root", lambda: tmp_path)
    license_state._INSTALL_SECRET_CACHE.clear()
    legacy_dir = tmp_path / "logs"
    legacy_dir.mkdir()
    legacy_secret = "persisted-install-secret"
    (legacy_dir / "license_install_secret").write_text(legacy_secret, encoding="utf-8")
    (legacy_dir / "license_state.json").write_text(
        json.dumps(
            {
                "install_id": "inst_existing",
                "license_state": "active",
                "environment_id": "env_existing",
                "runtime_lease": {"cloud_lease_id": "lease_existing"},
                "cloud_authorization": {"enabled": True},
            }
        ),
        encoding="utf-8",
    )

    class _FakeRedis:
        values: dict[str, str] = {}

        def get(self, key: str) -> str | None:
            return self.values.get(key)

        def set(self, key: str, value: str) -> None:
            self.values[key] = value

    redis_client = _FakeRedis()
    monkeypatch.setattr(license_state.redis.Redis, "from_url", lambda *_args, **_kwargs: redis_client)
    manager = LocalLicenseManager.default()
    state = manager.load_state()

    assert manager.path is None
    assert state["install_id"] == "inst_existing"
    assert state["environment_id"] == "env_existing"
    assert state["install_secret"] == legacy_secret
    assert not (tmp_path / "data/license/license_state.json").exists()
    assert not (tmp_path / "data/license/install_secret").exists()
    assert not (legacy_dir / "license_state.json").exists()
    assert not (legacy_dir / "license_install_secret").exists()
    assert manager.snapshot().get("install_secret") is None


def test_default_license_manager_bounds_redis_timeouts_and_coalesces_hot_reads(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Dashboard fan-out must not issue one blocking Redis GET per API request."""

    monkeypatch.setenv("REDIS_URL", "redis://license-test")
    monkeypatch.setenv("LOCAL_LICENSE_REDIS_SOCKET_TIMEOUT_SECONDS", "0.25")
    monkeypatch.setenv("LOCAL_LICENSE_REDIS_CONNECT_TIMEOUT_SECONDS", "0.5")
    monkeypatch.setenv("LOCAL_LICENSE_MEMORY_CACHE_TTL_SECONDS", "10")
    monkeypatch.setattr(license_state, "_project_root", lambda: tmp_path)

    state = license_state._default_state(install_secret="cache-test-secret")
    state["install_secret"] = "cache-test-secret"

    class _FakeRedis:
        def __init__(self) -> None:
            self.get_calls = 0

        def get(self, _key: str) -> str:
            self.get_calls += 1
            return json.dumps(state)

    fake_redis = _FakeRedis()
    captured_options: dict[str, object] = {}

    def _from_url(*_args, **kwargs):
        captured_options.update(kwargs)
        return fake_redis

    monkeypatch.setattr(license_state.redis.Redis, "from_url", _from_url)
    manager = LocalLicenseManager.default()

    assert manager.load_state()["install_id"] == state["install_id"]
    assert manager.load_state()["install_id"] == state["install_id"]
    assert fake_redis.get_calls == 1
    assert captured_options["socket_timeout"] == 0.25
    assert captured_options["socket_connect_timeout"] == 0.5


def test_runtime_lease_cache_refreshes_redis_ttl_after_cloud_update(tmp_path: Path) -> None:
    class _FakeRedis:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, int]] = []

        async def set(self, key: str, value: str, *, ex: int) -> None:
            self.calls.append((key, value, ex))

    manager = LocalLicenseManager(tmp_path / "license_state.json")
    now = datetime.now(timezone.utc)
    manager.save_state(
        {
            **manager.load_state(),
            "install_id": "inst_redis",
            "license_state": "active",
            "environment_id": "env_redis",
            "allowed_services": ["risk"],
            "runtime_lease": {
                "cloud_lease_id": "lease_redis",
                "user_id": "user_admin",
                "tenant_id": "tenant_admin",
                "plan_code": "admin",
                "entitlements": {"local_trading.audit.enabled": True},
                "expires_at": (now + timedelta(hours=1)).isoformat(),
                "offline_hard_deadline_at": (now + timedelta(hours=24)).isoformat(),
            },
        }
    )
    redis = _FakeRedis()

    import asyncio

    assert asyncio.run(manager.cache_runtime_state(redis)) is True
    assert len(redis.calls) == 1
    key, raw_payload, ttl = redis.calls[0]
    assert key == f"license:runtime-state:{manager.load_state()['machine_fingerprint_hash']}"
    assert 0 < ttl <= 3600
    payload = json.loads(raw_payload)
    assert payload["environment_id"] == "env_redis"
    assert payload["allowed_services"] == ["risk", "market_data", "broker_runner"]
    assert payload["entitlements"] == {"local_trading.audit.enabled": True}
    assert "runtime_access_token" not in raw_payload


def test_runtime_lease_cache_recovers_missing_local_state(tmp_path: Path, monkeypatch) -> None:
    class _FakeRedis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        async def set(self, key: str, value: str, *, ex: int) -> None:
            self.values[key] = value

        async def get(self, key: str) -> str | None:
            return self.values.get(key)

    now = datetime.now(timezone.utc)
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(tmp_path / "install_secret"))
    original = LocalLicenseManager(tmp_path / "license_state.json")
    original.save_state(
        {
            **original.load_state(),
            "license_state": "active",
            "environment_id": "env_cached",
            "allowed_services": ["risk"],
            "runtime_lease": {
                "cloud_lease_id": "lease_cached",
                "user_id": "user_admin",
                "tenant_id": "tenant_admin",
                "plan_code": "admin",
                "entitlements": {"local_trading.pnl_calendar.enabled": True},
                "expires_at": (now + timedelta(hours=1)).isoformat(),
                "offline_hard_deadline_at": (now + timedelta(hours=24)).isoformat(),
            },
        }
    )
    redis = _FakeRedis()

    import asyncio

    assert asyncio.run(original.cache_runtime_state(redis)) is True
    original.path.unlink()
    recovered = LocalLicenseManager(original.path)

    assert asyncio.run(recovered.restore_runtime_state_from_cache(redis)) is True
    state = recovered.load_state()
    assert state["environment_id"] == "env_cached"
    assert state["allowed_services"] == ["risk", "market_data", "broker_runner"]
    assert state["runtime_lease"]["entitlements"] == {"local_trading.pnl_calendar.enabled": True}
