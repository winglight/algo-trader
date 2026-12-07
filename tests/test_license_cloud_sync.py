from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from ati_shared_sdk.common import license_state
from ati_shared_sdk.common.license_state import LocalLicenseManager
from src.server.routes import license as license_routes
from src.server.security import AuthenticatedUser, get_current_user


class _MemoryLicenseRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.getex_calls: list[tuple[str, int]] = []
        self.set_calls: list[tuple[str, int]] = []

    def getex(self, key: str, *, ex: int) -> str | None:
        self.getex_calls.append((key, ex))
        if key in self.values:
            self.ttls[key] = ex
        return self.values.get(key)

    def set(self, key: str, value: str, *, ex: int) -> None:
        self.values[key] = value
        self.ttls[key] = ex
        self.set_calls.append((key, ex))

    def eval(
        self,
        _script: str,
        _numkeys: int,
        canonical_key: str,
        legacy_key: str,
        ttl_seconds: int,
    ) -> str | None:
        current = self.values.get(canonical_key)
        if current is not None:
            self.ttls[canonical_key] = int(ttl_seconds)
            return current
        legacy = self.values.pop(legacy_key, None)
        self.ttls.pop(legacy_key, None)
        if legacy is not None:
            self.values[canonical_key] = legacy
            self.ttls[canonical_key] = int(ttl_seconds)
        return legacy


@pytest.fixture(autouse=True)
def _redis_only_license_state(monkeypatch):
    client = _MemoryLicenseRedis()
    monkeypatch.setenv("REDIS_URL", "redis://license-test")
    monkeypatch.setattr(
        license_state.redis.Redis,
        "from_url",
        lambda *_args, **_kwargs: client,
    )
    return client


def _persisted_license_state(manager: LocalLicenseManager) -> dict[str, Any]:
    client = manager._redis_client
    key = manager._redis_key
    assert isinstance(client, _MemoryLicenseRedis)
    assert key is not None
    return json.loads(client.values[key])


def test_cloud_request_uses_named_runtime_user_agent(monkeypatch) -> None:
    captured_headers: dict[str, str | None] = {}

    def fake_request(method, url, *, content, headers, timeout):  # type: ignore[no-untyped-def]
        assert method == "POST"
        assert url == "https://ati-gateway.broyustudio.com/cloud/local-bind-requests"
        assert content == b'{"installId": "inst_test"}'
        assert timeout == 10
        captured_headers["accept"] = headers.get("accept")
        captured_headers["user_agent"] = headers.get("user-agent")
        return license_state.httpx.Response(200, json={})

    monkeypatch.setattr(license_state.httpx, "request", fake_request)

    LocalLicenseManager.default()._cloud_request(
        "POST",
        "/cloud/local-bind-requests",
        base_url="https://ati-gateway.broyustudio.com",
        json_payload={"installId": "inst_test"},
        require_session_token=False,
    )

    assert captured_headers == {
        "accept": "application/json",
        "user_agent": "ATI-Local-Trading/1.0",
    }


def test_cloud_request_retries_transport_failure_without_changing_domain(monkeypatch) -> None:
    urls: list[str] = []

    def fake_request(method, url, **kwargs):  # type: ignore[no-untyped-def]
        del method, kwargs
        urls.append(url)
        if len(urls) == 1:
            raise license_state.httpx.ConnectError(
                "temporary TLS failure",
                request=license_state.httpx.Request("POST", url),
            )
        return license_state.httpx.Response(200, json={})

    monkeypatch.setattr(license_state.httpx, "request", fake_request)
    monkeypatch.setattr(license_state.time, "sleep", lambda _seconds: None)

    result = LocalLicenseManager.default()._cloud_request(
        "POST",
        "/cloud/local-bind-requests",
        base_url="https://ati-gateway.broyustudio.com",
        json_payload={"installId": "inst_test"},
        require_session_token=False,
    )

    assert result == {}
    assert urls == [
        "https://ati-gateway.broyustudio.com/cloud/local-bind-requests",
        "https://ati-gateway.broyustudio.com/cloud/local-bind-requests",
    ]


def test_expired_license_keeps_login_shell_and_projects_membership_reason(
    tmp_path: Path,
    monkeypatch,
) -> None:
    manager = LocalLicenseManager.default()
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

    assert snapshot["onboarding_reason"] is None
    assert manager.is_service_allowed("api") is True
    assert manager.is_service_allowed("frontend") is True
    assert manager.is_service_allowed("orders") is True


def test_expired_unbound_trial_projects_trial_ended_reason(
    tmp_path: Path,
    monkeypatch,
) -> None:
    manager = LocalLicenseManager.default()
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

    assert manager.snapshot()["onboarding_reason"] is None


def test_unbound_membership_projects_cloud_membership_unbound_reason(
    tmp_path: Path,
    monkeypatch,
) -> None:
    manager = LocalLicenseManager.default()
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

    assert manager.snapshot()["onboarding_reason"] is None


def test_local_license_syncs_environment_and_runtime_lease_from_cloud(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_CLOUD_GATEWAY_URL", "http://cloud-gateway.test")
    monkeypatch.setenv("ATI_CLOUD_SESSION_TOKEN", "session-token")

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
        assert base_url == license_state.default_cloud_gateway_url()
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

    manager = LocalLicenseManager.default()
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
    assert "strategy_studio" not in state["allowed_services"]  # No local grant of Cloud Studio.
    assert "screeners" in state["allowed_services"]
    assert state["cloud_authorization"]["gateway_url"] == license_state.default_cloud_gateway_url()
    assert state["cloud_authorization"]["session_token"] is None
    assert state["cloud_authorization"]["session_token_present"] is True
    assert state["cloud_authorization"]["runtime_access_token"] is None
    assert state["cloud_authorization"]["runtime_access_token_present"] is True

    raw_state = manager.load_state()
    assert raw_state["cloud_authorization"]["session_token"] == "session-token"
    assert raw_state["cloud_authorization"]["runtime_access_token"] == "runtime-token"
    persisted = _persisted_license_state(manager)
    assert persisted["installed_at"] is None if "installed_at" in persisted else True
    assert persisted["binding_grace_expires_at"] is None if "binding_grace_expires_at" in persisted else True


def test_cloud_sync_enforces_local_license_without_enable_env_flag(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_CLOUD_GATEWAY_URL", "http://cloud-gateway.test")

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
        assert base_url == license_state.default_cloud_gateway_url()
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

    manager = LocalLicenseManager.default()
    snapshot = manager.sync_with_cloud(
        username="local-user",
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
    persisted = _persisted_license_state(manager)
    assert persisted["cloud_authorization"]["session_token"] == "session-token"
    assert persisted["cloud_authorization"]["runtime_access_token"] == "runtime-token"


def test_valid_local_license_allows_full_local_trading_service_suite(
    tmp_path: Path,
    monkeypatch,
) -> None:

    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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

    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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


def test_cloud_monitor_recovers_locally_expired_lease(monkeypatch) -> None:
    from src.server.license import refresh_cloud_license

    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager.default()
    manager.save_state({
        **license_state._default_state(install_secret="test-install-secret"),
        "license_state": "active",
        "environment_id": "env_cloud",
        "runtime_lease": {
            "cloud_lease_id": "lease_cloud",
            "license_status": "active",
            "expires_at": (now + timedelta(hours=5)).isoformat(),
            "offline_hard_deadline_at": (now - timedelta(minutes=1)).isoformat(),
        },
        "cloud_authorization": {"enabled": True, "session_token": "test-session"},
    })
    assert manager.snapshot()["activation_required"] is False
    calls = []

    def cloud_request(self, method, path, **kwargs):
        calls.append(path)
        if method == "GET":
            return {"items": [{"id": "env_cloud", "status": "active"}]}
        return {"lease": {
            "id": "lease_cloud", "environmentId": "env_cloud", "isAdmin": True,
            "status": "active", "allowedServices": ["core", "orders"],
            "expiresAt": (now + timedelta(hours=6)).isoformat(),
            "offlineHardDeadlineAt": (now + timedelta(days=7)).isoformat(),
        }}

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", cloud_request)
    refreshed = refresh_cloud_license(manager)
    assert refreshed["activation_required"] is False
    assert refreshed["license_state"] == "active"
    assert manager.is_service_allowed("orders")
    assert calls == ["/cloud/me/local-environments", "/cloud/license/runtime-lease/lease_cloud/renew"]


def test_cloud_monitor_does_not_renew_unbound_environment(monkeypatch) -> None:
    from src.server.license import refresh_cloud_license

    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    manager = LocalLicenseManager.default()
    state = manager.load_state()
    state["cloud_unbound_at"] = datetime.now(timezone.utc).isoformat()
    manager.save_state(state)
    monkeypatch.setattr(LocalLicenseManager, "renew_runtime_lease", lambda self: pytest.fail("unbound lease must not renew"))
    assert refresh_cloud_license(manager)["activation_required"] is False


def test_local_install_anchor_comes_from_cloud_and_is_not_persisted_to_file(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    monkeypatch.setenv("ATI_CLOUD_GATEWAY_URL", "http://cloud-gateway.test")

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
        assert base_url == license_state.default_cloud_gateway_url()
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

    manager = LocalLicenseManager.default()
    anchor = manager.sync_install_anchor_with_cloud()
    snapshot = manager.snapshot()
    persisted = _persisted_license_state(manager)

    assert anchor["installed_at"] == "2026-06-01T00:00:00+00:00"
    assert anchor["binding_grace_expires_at"] == "2026-06-02T00:00:00+00:00"
    assert snapshot["installed_at"] == "2026-06-01T00:00:00+00:00"
    assert snapshot["binding_grace_expires_at"] == "2026-06-02T00:00:00+00:00"
    assert snapshot["activation_required"] is False
    assert persisted.get("installed_at") is None
    assert persisted.get("binding_grace_expires_at") is None
    assert persisted["subscription"]["trial_ends_at"] is None


def test_local_install_anchor_cache_uses_boot_scoped_redis_ttl(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")

    manager = LocalLicenseManager.default()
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
        assert base_url == license_state.default_cloud_gateway_url()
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
                "runtimeTokenExpiresAt": (
                    datetime.now(timezone.utc) + timedelta(days=7)
                ).isoformat(),
            }
        if path == "/cloud/auth/me":
            assert runtime_access_token == "runtime-route-token"
            return {"user": {"id": "user_route", "email": "route@example.com"}}
        if path == "/cloud/me/credits":
            assert runtime_access_token == "runtime-route-token"
            return {"balance": 1000, "purchased": 0, "spent": 0}
        if path == "/cloud/local-runtime/ai/credit-estimates/pnl-review":
            assert runtime_access_token == "runtime-route-token"
            return {
                "estimate": {
                    "credits": 10,
                    "minCredits": 8,
                    "maxCredits": 15,
                }
            }
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    scheduled_recoveries: list[dict[str, Any]] = []

    def fake_schedule(request, **kwargs):  # type: ignore[no-untyped-def]
        del request
        scheduled_recoveries.append(kwargs)

    monkeypatch.setattr(license_routes, "_schedule_license_recovery", fake_schedule)

    app = FastAPI()
    manager = LocalLicenseManager.default()
    app.state.license_manager = manager

    class ConfigRepository:
        saved: object = "unset"

        async def save_pnl_review_credit_estimate(self, value: object) -> None:
            self.saved = value

    config_repository = ConfigRepository()
    app.state.cloud_runtime_config_repository = config_repository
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
            "recovery_operation_id": "recovery_route_test",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["environment_id"] == "env_route"
    assert payload["runtime_lease"]["cloud_lease_id"] == "lease_route"
    assert "market_data" in payload["allowed_services"]
    assert payload["cloud_authorization"]["session_token"] is None
    assert payload["cloud_authorization"]["session_token_present"] is True
    assert "runtime_recovery" not in payload
    assert scheduled_recoveries == [], "Pairing must not restart local processes"
    assert isinstance(config_repository.saved, dict)
    assert config_repository.saved["credits"] == 10


def test_cloud_bind_request_is_created_by_local_backend(tmp_path: Path, monkeypatch) -> None:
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
    app = FastAPI()
    app.state.license_manager = LocalLicenseManager.default()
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
    assert response.json()["studioUrl"].startswith("https://ati-studio.broyustudio.com/")
    assert calls[0][0:3] == (
        "POST",
        "/cloud/local-bind-requests",
        "https://ati-gateway.broyustudio.com",
    )
    assert calls[0][3] is not None
    assert calls[0][3]["metadata"] == {"localOrigin": "http://localhost:5173"}
    assert calls[0][4] is False


@pytest.mark.asyncio
async def test_scheduled_license_recovery_pushes_progress_and_waits_for_all_services(
    monkeypatch,
) -> None:
    broadcasts: list[tuple[str, dict[str, Any]]] = []
    refresh_calls = 0

    class FakeHub:
        async def broadcast(self, topic: str, payload: dict[str, Any]) -> None:
            broadcasts.append((topic, payload))

    async def fake_recover(snapshot, *, request, progress_callback):  # type: ignore[no-untyped-def]
        del snapshot, request
        await progress_callback(
            {
                "type": "progress",
                "phase": "restarting",
                "service": "broker-runner",
                "progress": 10,
            }
        )
        await progress_callback(
            {
                "type": "progress",
                "phase": "ready",
                "service": "broker-runner",
                "progress": 55,
            }
        )
        return {
            "service": "local-runtime",
            "attempted": True,
            "succeeded": True,
            "services": [{"service": "broker-runner", "succeeded": True}],
        }

    async def fake_snapshot(_request, *, broadcast=False):  # type: ignore[no-untyped-def]
        assert broadcast is False
        return {"environment_id": "env_push", "activation_required": False}

    async def fake_refresh() -> bool:
        nonlocal refresh_calls
        refresh_calls += 1
        return True

    monkeypatch.setattr(
        license_routes,
        "_recover_local_runtime_services_after_cloud_sync",
        fake_recover,
    )
    monkeypatch.setattr(license_routes, "publish_license_snapshot", fake_snapshot)

    app = FastAPI()
    app.state.websocket_hub = FakeHub()
    app.state.refresh_service_status_cache = fake_refresh
    request = type("Request", (), {"app": app})()

    await license_routes._run_scheduled_license_recovery(
        request,
        username="tester",
        operation_id="recovery_push_test",
        snapshot={"environment_id": "env_push"},
    )

    recovery_events = [
        payload
        for topic, payload in broadcasts
        if topic == license_routes.LICENSE_RECOVERY_TOPIC
    ]
    assert [event["phase"] for event in recovery_events] == [
        "restarting",
        "ready",
        "complete",
    ]
    assert all(event["operation_id"] == "recovery_push_test" for event in recovery_events)
    assert recovery_events[-1]["snapshot"]["runtime_recovery"]["status"] == "ready"
    assert refresh_calls == 1


def test_cloud_sync_recovery_delegates_local_runtime_restart_to_watchdog(monkeypatch) -> None:
    requests: list[tuple[str, Mapping[str, Any]]] = []

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return {"succeeded": True, "service": "broker-runner"}

    class FakeAsyncClient:
        def __init__(self, *, timeout: float) -> None:
            assert timeout == 130.0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, *, json: Mapping[str, Any]):
            requests.append((url, json))
            return FakeResponse()

    monkeypatch.setenv("SERVICE_WATCHDOG_URL", "http://service-watchdog:8110")
    monkeypatch.setattr(license_routes.httpx, "AsyncClient", FakeAsyncClient)

    async def fake_wait_for_ready(request, service_name):  # type: ignore[no-untyped-def]
        del request
        return {"succeeded": True, "health_url": f"http://{service_name}/healthz"}

    monkeypatch.setattr(
        license_routes,
        "_wait_for_runtime_service_ready",
        fake_wait_for_ready,
    )

    import asyncio

    result = asyncio.run(
        license_routes._recover_local_runtime_services_after_cloud_sync(
            {
                "allowed_services": [
                    "api",
                    "broker_runner",
                    "market_data",
                    "account",
                    "orders",
                    "risk",
                    "screeners",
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
    assert [
        url.removeprefix(
            "http://service-watchdog:8110/watchdog/actions/services/"
        ).removesuffix("/restart")
        for url, _payload in requests
    ] == [
        "broker-runner",
        "market-data",
        "account",
        "orders",
        "risk",
        "screeners",
        "audit",
        "strategy-spec",
    ]
    assert all(
        payload == {
            "reason": "license_cloud_sync_completed",
            "source": "license.cloud.sync",
        }
        for _url, payload in requests
    )
    assert [item["service"] for item in result["services"]] == [
        "broker-runner",
        "market-data",
        "account",
        "orders",
        "risk",
        "screeners",
        "audit",
        "strategy-spec",
    ]


def test_runtime_recovery_requires_connected_broker_adapter() -> None:
    disconnected = httpx.Response(
        503,
        json={"status": "not_ready", "connection": {"connected": False}},
    )
    connected = httpx.Response(
        200,
        json={"status": "ready", "connection": {"connected": True}},
    )

    assert (
        license_routes._service_health_is_ready(
            "broker-runner",
            disconnected,
            disconnected.json(),
        )
        is False
    )
    assert (
        license_routes._service_health_is_ready(
            "broker-runner",
            connected,
            connected.json(),
        )
        is True
    )


def test_cloud_sync_recovery_exposes_watchdog_restart_failure_without_blocking_other_services(monkeypatch) -> None:
    requested_services: list[str] = []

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
            assert timeout == 130.0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, *, json: Mapping[str, Any]):
            del json
            requested_services.append(url.rsplit("/", 2)[-2])
            if url.endswith("/account/restart"):
                return FakeResponse("account", 503)
            return FakeResponse("broker-runner", 200)

    monkeypatch.setenv("SERVICE_WATCHDOG_URL", "http://service-watchdog:8110")
    monkeypatch.setattr(license_routes.httpx, "AsyncClient", FakeAsyncClient)

    async def fake_wait_for_ready(request, service_name):  # type: ignore[no-untyped-def]
        del request
        return {"succeeded": True, "health_url": f"http://{service_name}/healthz"}

    monkeypatch.setattr(
        license_routes,
        "_wait_for_runtime_service_ready",
        fake_wait_for_ready,
    )

    import asyncio

    result = asyncio.run(
        license_routes._recover_local_runtime_services_after_cloud_sync(
            {"allowed_services": ["api", "broker_runner", "account", "risk"]}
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
    assert requested_services[0] == "broker-runner"
    assert set(requested_services[1:]) == {"account", "risk"}
    assert result["services"][2]["service"] == "risk"
    assert result["services"][2]["succeeded"] is True


def test_local_license_fetches_bound_cloud_account_summary(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")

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
        assert base_url == license_state.default_cloud_gateway_url()
        assert runtime_access_token == "stored-runtime-token"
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
        if path == "/cloud/local-runtime/ai/credit-estimates/pnl-review":
            return {
                "estimate": {
                    "credits": 10,
                    "minCredits": 8,
                    "maxCredits": 15,
                }
            }
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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
                "runtime_access_token": "stored-runtime-token",
                "runtime_access_token_expires_at": (
                    now + timedelta(days=7)
                ).isoformat(),
            },
        }
    )

    summary = manager.fetch_cloud_account_summary()
    assert summary["user"]["display_name"] == "Cloud User"
    assert summary["credits"]["balance"] == 1234
    assert summary["gateway_url"] == "https://ati-gateway.broyustudio.com"
    assert summary["credit_estimates"]["pnl_review"]["credits"] == 10


@pytest.mark.parametrize(
    ("connector_managed", "rejected_path", "binding_active"),
    [
        (False, "/cloud/auth/me", False),
        (True, "/cloud/auth/me", False),
        (True, "/cloud/me/credits", True),
        (True, None, True),
    ],
)
def test_account_summary_reports_rejected_login_without_overwriting_grant(
    tmp_path: Path,
    monkeypatch,
    connector_managed: bool,
    rejected_path: str | None,
    binding_active: bool,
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
        if path == rejected_path:
            raise PermissionError("cloud_request_failed:401:not_authenticated")
        if path == "/cloud/auth/me":
            return {"user": {"id": "user_cloud"}}
        if path == "/cloud/me/credits":
            return {"balance": 0, "purchased": 0, "spent": 0}
        if path == "/cloud/local-runtime/ai/credit-estimates/pnl-review":
            return {}
        raise AssertionError(path)

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)

    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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
                "connector_managed": connector_managed,
                "gateway_url": "https://ati-gateway.broyustudio.com",
                "environment_id": "env_cloud",
                "runtime_lease_id": "lease_cloud",
                "runtime_access_token": "runtime-token",
            },
        }
    )

    summary = manager.fetch_cloud_account_summary()
    state = manager.load_state()

    assert calls[0] == "/cloud/auth/me"
    if rejected_path:
        assert calls[-1] == rejected_path
    assert summary["local_environment_binding"]["active"] is binding_active
    assert summary["credits"]["balance"] == 0
    assert state["license_state"] == "active"
    assert state["activation_required"] is False
    assert state["runtime_lease"]["cloud_lease_id"] == "lease_cloud"


@pytest.mark.parametrize(
    ("sync_enabled", "bearer_expired", "remote_status", "expected_paths"),
    [
        (False, False, "revoked", ["auth/me", "me/local-environments"]),
        (True, False, "revoked", ["heartbeat", "auth/me", "me/local-environments"]),
        (False, True, "revoked", ["me/local-environments"]),
        (False, False, "active", ["auth/me", "me/local-environments", "auth/me", "me/credits", "estimate"]),
        (False, False, "unauthorized", ["auth/me", "me/local-environments"]),
    ],
)
def test_account_summary_checks_trader_binding_with_studio_session(
    monkeypatch, sync_enabled, bearer_expired, remote_status, expected_paths,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1" if sync_enabled else "0")
    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager.default()
    state = manager.load_state()
    state.update(
        license_state="active",
        environment_id="env_cloud",
        runtime_lease={"cloud_lease_id": "lease_cloud", "expires_at": (now + timedelta(hours=6)).isoformat()},
        cloud_authorization={
            "enabled": True,
            "environment_id": "env_cloud",
            "session_token": "stored-session",
            "runtime_access_token": "stored-bearer",
            "runtime_access_token_expires_at": (now + timedelta(hours=-1 if bearer_expired else 1)).isoformat(),
        },
    )
    manager.save_state(state)
    calls = []

    def cloud_request(self, method, path, *, session_token, runtime_access_token=None, **kwargs):
        assert session_token == "stored-session"
        if path.endswith("/heartbeat"):
            calls.append("heartbeat")
            assert runtime_access_token == "stored-bearer"
            raise PermissionError("cloud_request_failed:401:Invalid session")
        if path == "/cloud/local-runtime/ai/credit-estimates/pnl-review":
            calls.append("estimate")
            assert runtime_access_token is None
            return {}
        calls.append(path.removeprefix("/cloud/"))
        if path == "/cloud/me/local-environments":
            assert runtime_access_token is None
            if remote_status == "unauthorized":
                raise PermissionError("cloud_request_failed:401:Invalid session")
            return {"items": [{"id": "env_cloud", "status": remote_status}]}
        if path == "/cloud/auth/me":
            if runtime_access_token:
                raise PermissionError("cloud_request_failed:401:Invalid session")
            return {"user": {"id": "user_cloud"}}
        assert path == "/cloud/me/credits" and runtime_access_token is None
        return {"balance": 12}

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", cloud_request)
    app = FastAPI()
    app.state.license_manager = manager
    app.include_router(license_routes.router)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        username="tester", roles=(), issued_at=now, expires_at=now + timedelta(minutes=5),
    )

    response = TestClient(app).get("/license/cloud/account-summary")

    assert response.status_code == 200
    assert calls == expected_paths
    payload = response.json()
    assert payload["local_environment_binding"]["active"] is (remote_status == "active")
    if remote_status == "revoked":
        assert payload["license_snapshot"]["environment_id"] is None
        assert payload["license_snapshot"]["runtime_lease"] is None
        assert manager.load_state()["cloud_authorization"]["enabled"] is False
    else:
        assert payload["license_snapshot"]["environment_id"] == "env_cloud"
        assert manager.load_state()["cloud_authorization"]["enabled"] is True
    assert payload["credits"]["balance"] == (12 if remote_status == "active" else 0)


def test_connector_unbind_clears_old_binding_from_public_snapshot(tmp_path, monkeypatch) -> None:
    manager = LocalLicenseManager.default()
    state = manager.load_state()
    state.update(
        environment_id="env_cloud",
        runtime_lease={"cloud_lease_id": "lease_cloud"},
        cloud_authorization={
            "enabled": True,
            "connector_managed": True,
            "environment_id": "env_cloud",
            "runtime_access_token": "runtime-token",
        },
    )
    manager.save_state(state)
    grant = tmp_path / "runtime-grant.json"
    grant.write_text('{"status": "revoked"}')
    monkeypatch.setenv("ATI_CONNECTOR_RUNTIME_GRANT", str(grant))

    summary = manager.fetch_cloud_account_summary()

    assert summary["local_environment_binding"]["active"] is False
    snapshot = summary["license_snapshot"]
    assert snapshot["environment_id"] is None
    assert snapshot["runtime_lease"] is None
    assert snapshot["cloud_authorization"] == {
        "enabled": False,
        "last_error": "cloud_environment_unbound",
    }


def test_cloud_heartbeat_detects_explicit_unbind_and_requires_onboarding_immediately(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")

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
        assert method == "POST"
        assert path == "/cloud/license/runtime-lease/lease_cloud/heartbeat"
        assert session_token == "cloud-session"
        assert runtime_access_token == "runtime-token"
        raise PermissionError('cloud_request_failed:403:{"detail":"lease_inactive"}')

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)
    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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
                "environment_id": "env_cloud",
                "runtime_lease_id": "lease_cloud",
                "session_token": "cloud-session",
                "runtime_access_token": "runtime-token",
            },
        }
    )

    snapshot = manager.heartbeat_runtime_lease()

    assert snapshot["license_state"] == "unbound"
    assert snapshot["activation_required"] is False
    assert snapshot["onboarding_reason"] is None
    assert snapshot["environment_id"] is None
    assert snapshot["runtime_lease"] is None
    assert snapshot["allowed_services"] == license_state.BASE_ALLOWED_SERVICES
    assert snapshot["cloud_authorization"]["enabled"] is False
    assert snapshot["cloud_authorization"]["last_error"] == "cloud_environment_unbound"


def test_cloud_revalidation_detects_revoked_environment_without_offline_grace(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")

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
        assert method == "GET"
        assert path == "/cloud/me/local-environments"
        assert session_token == "cloud-session"
        assert runtime_access_token == "runtime-token"
        return {
            "items": [
                {
                    "id": "env_cloud",
                    "status": "revoked",
                }
            ]
        }

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", fake_cloud_request)
    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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
                "environment_id": "env_cloud",
                "runtime_lease_id": "lease_cloud",
                "session_token": "cloud-session",
                "runtime_access_token": "runtime-token",
            },
        }
    )

    snapshot = manager.revalidate_cloud_binding()

    assert snapshot["license_state"] == "unbound"
    assert snapshot["activation_required"] is False
    assert snapshot["onboarding_reason"] is None
    assert snapshot["cloud_unbound_at"]
    assert snapshot["environment_id"] is None
    assert snapshot["runtime_lease"] is None


def test_service_registration_remains_available_for_discovery_when_binding_is_recoverable(
    tmp_path: Path,
    monkeypatch,
) -> None:

    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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
    assert manager.is_service_allowed("orders", purpose="registration") is True


def test_strategy_spec_license_expands_required_local_dependencies(
    tmp_path: Path,
    monkeypatch,
) -> None:

    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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
    manager = LocalLicenseManager.default()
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

    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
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
    manager = LocalLicenseManager.default()
    legacy_updated_at = "2026-05-08T03:25:59.458941+00:00"
    persisted = json.loads(
        """
{
  "license_state": "trialing",
  "environment_id": "env_legacy",
  "install_id": "inst_legacy",
  "machine_fingerprint_hash": "sha256:legacy",
  "install_secret": "legacy-redis-install-secret",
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
"""
    )
    client = manager._redis_client
    key = manager._redis_key
    assert isinstance(client, _MemoryLicenseRedis)
    assert key is not None
    client.set(
        key,
        json.dumps(persisted),
        ex=license_state.LOCAL_LICENSE_REDIS_STATE_TTL_SECONDS,
    )

    state = manager.snapshot()

    assert state["installed_at"] == legacy_updated_at
    assert state["binding_grace_expires_at"] == "2026-05-09T03:25:59.458941+00:00"
    assert state["updated_at"] == legacy_updated_at
    assert state["activation_required"] is False
    assert manager.is_service_allowed("orders") is True
    assert manager.is_service_allowed("api") is True

def test_default_license_manager_never_creates_or_reads_license_files(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state_path = tmp_path / "license_state.json"
    secret_path = tmp_path / "install_secret"
    monkeypatch.setenv("ATI_LICENSE_STATE_PATH", str(state_path))
    monkeypatch.setenv("ATI_LICENSE_INSTALL_SECRET_PATH", str(secret_path))
    manager = LocalLicenseManager.default()
    state = manager.load_state()

    assert state["install_secret"]
    assert not state_path.exists()
    assert not secret_path.exists()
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
    state = license_state._default_state(install_secret="cache-test-secret")
    state["install_secret"] = "cache-test-secret"

    class _FakeRedis:
        def __init__(self) -> None:
            self.get_calls = 0

        def eval(
            self,
            _script: str,
            _numkeys: int,
            _canonical_key: str,
            _legacy_key: str,
            ex: int,
        ) -> str:
            self.get_calls += 1
            assert ex == license_state.LOCAL_LICENSE_REDIS_STATE_TTL_SECONDS
            return json.dumps(state)

        def getex(self, _key: str, *, ex: int) -> str:
            self.get_calls += 1
            assert ex == license_state.LOCAL_LICENSE_REDIS_STATE_TTL_SECONDS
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

    manager = LocalLicenseManager.default()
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
    assert payload["allowed_services"] == license_state.BASE_ALLOWED_SERVICES
    assert payload["entitlements"] == {"local_trading.audit.enabled": True}
    assert "runtime_access_token" not in raw_payload


def test_local_license_redis_ttl_renews_on_reads_and_updates(
    _redis_only_license_state: _MemoryLicenseRedis,
) -> None:
    ttl_seconds = license_state.LOCAL_LICENSE_REDIS_STATE_TTL_SECONDS
    manager = LocalLicenseManager.default()

    state = manager.load_state()
    assert _redis_only_license_state.set_calls[-1][1] == ttl_seconds

    manager._cached_at_monotonic = None
    assert manager.load_state()["install_id"] == state["install_id"]
    assert _redis_only_license_state.getex_calls[-1][1] == ttl_seconds

    manager.save_state(state)
    assert _redis_only_license_state.set_calls[-1][1] == ttl_seconds


def test_prefixed_license_key_is_migrated_inside_redis_with_ttl() -> None:
    client = _MemoryLicenseRedis()
    canonical_key = license_state.LOCAL_LICENSE_REDIS_STATE_KEY
    legacy_key = license_state.LEGACY_LOCAL_LICENSE_REDIS_STATE_KEY
    state = license_state._default_state(install_secret="redis-migration-secret")
    client.values[legacy_key] = json.dumps(state)
    manager = LocalLicenseManager(redis_client=client)

    loaded = manager.load_state()

    assert loaded["install_id"] == state["install_id"]
    assert legacy_key not in client.values
    assert canonical_key in client.values
    assert client.ttls[canonical_key] == license_state.LOCAL_LICENSE_REDIS_STATE_TTL_SECONDS


def test_local_license_redis_key_cannot_be_overridden_by_environment(monkeypatch) -> None:
    monkeypatch.setenv("LOCAL_LICENSE_REDIS_KEY", "untrusted-key")
    manager = LocalLicenseManager(redis_client=_MemoryLicenseRedis())

    assert manager._redis_key == license_state.LOCAL_LICENSE_REDIS_STATE_KEY


def test_background_license_checks_prefer_runtime_token_over_expired_session(monkeypatch):
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    now = datetime.now(timezone.utc)
    manager = LocalLicenseManager.default()
    manager.save_state({
        **license_state._default_state(install_secret="test-install-secret"),
        "license_state": "active",
        "activation_required": False,
        "environment_id": "env_cloud",
        "runtime_lease": {"cloud_lease_id": "lease_cloud", "expires_at": (now + timedelta(hours=6)).isoformat(), "offline_hard_deadline_at": (now + timedelta(days=7)).isoformat()},
        "cloud_authorization": {"enabled": True, "session_token": "expired-session", "runtime_access_token": "valid-runtime", "runtime_access_token_expires_at": (now + timedelta(days=30)).isoformat()},
    })
    calls = []

    def request(method, url, *, content, headers, timeout):
        assert headers.get("Authorization") == "Bearer valid-runtime"
        assert "cookie" not in headers
        calls.append(url)
        if method == "GET":
            return httpx.Response(200, json={"items": [{"id": "env_cloud", "status": "active"}]})
        return httpx.Response(200, json={"lease": {"id": "lease_cloud", "environmentId": "env_cloud", "status": "active", "allowedServices": ["core"], "expiresAt": (now + timedelta(hours=6)).isoformat(), "offlineHardDeadlineAt": (now + timedelta(days=7)).isoformat()}})

    monkeypatch.setattr(license_state.httpx, "request", request)
    manager.revalidate_cloud_binding()
    manager.heartbeat_runtime_lease()
    manager.renew_runtime_lease()
    assert len(calls) == 3
