from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
CLOUD_SRC = ROOT.parent / "cloud" / "backend" / "src"
if str(CLOUD_SRC) not in sys.path:
    sys.path.insert(0, str(CLOUD_SRC))

from cloud_common.models import CloudTenant, CloudUser, Principal
from cloud_platform.state import PlatformStateStore


class MemoryPlatformStateStore(PlatformStateStore):
    def __init__(self) -> None:
        self.settings = None  # type: ignore[assignment]
        self.state: dict[str, Any] = {
            "localEnvironments": [],
            "localRuntimeLeases": [],
            "localRuntimeTokens": [],
        }

    def read(self) -> dict[str, Any]:
        return copy.deepcopy(self.state)

    def write(self, state: dict[str, Any]) -> None:
        self.state = copy.deepcopy(state)


def _principal() -> Principal:
    return Principal(
        user=CloudUser(id="user_cloud", email="demo@example.com", displayName="Demo"),
        tenant=CloudTenant(id="tenant_cloud", name="Tenant"),
        permissions=["cloud.local_license.read"],
        entitlements={"local_trading.enabled": True, "local_environment.max_count": 1},
    )


def _principal_with_strategy_spec() -> Principal:
    principal = _principal()
    principal.entitlements = {
        **principal.entitlements,
        "local_trading.services": ["strategy_spec"],
    }
    return principal


def _platform_admin_principal() -> Principal:
    principal = _principal()
    principal.roles = ["platform_admin"]
    principal.entitlements = {
        **principal.entitlements,
        "local_environment.max_count": 0,
    }
    principal.isAdmin = True
    return principal


def test_rebinding_local_environment_revokes_old_runtime_credentials() -> None:
    store = MemoryPlatformStateStore()
    principal = _principal()

    first_environment = store.bind_local_environment(
        principal=principal,
        fingerprint="sha256:fingerprint",
        name="Local install",
        metadata={"installId": "inst_1"},
    )
    first_lease = store.issue_runtime_lease(
        principal=principal,
        environment_id=first_environment["id"],
    )
    first_token_record, first_token = store.issue_runtime_access_token(
        principal=principal,
        lease_id=first_lease["id"],
    )

    assert first_token.startswith("lrt_")

    unbound = store.unbind_local_environment(
        principal=principal,
        environment_id=first_environment["id"],
    )
    assert unbound["status"] == "revoked"
    try:
        store._runtime_lease_for_principal(  # noqa: SLF001
            store.read(),
            principal=principal,
            lease_id=first_lease["id"],
        )
    except PermissionError as exc:
        assert str(exc) == "lease_inactive"
    else:
        raise AssertionError("old lease should be inactive after unbind")

    rebound_environment = store.bind_local_environment(
        principal=principal,
        fingerprint="sha256:fingerprint",
        name="Local install",
        metadata={"installId": "inst_1"},
    )
    second_lease = store.issue_runtime_lease(
        principal=principal,
        environment_id=rebound_environment["id"],
    )
    second_token_record, second_token = store.issue_runtime_access_token(
        principal=principal,
        lease_id=second_lease["id"],
    )

    state = store.read()
    lease_status_by_id = {item["id"]: item["status"] for item in state["localRuntimeLeases"]}
    token_status_by_id = {item["id"]: item["status"] for item in state["localRuntimeTokens"]}

    assert rebound_environment["id"] == first_environment["id"]
    assert rebound_environment["status"] == "active"
    assert second_lease["id"] != first_lease["id"]
    assert first_lease["id"] in lease_status_by_id
    assert lease_status_by_id[first_lease["id"]] == "revoked"
    assert lease_status_by_id[second_lease["id"]] == "active"
    assert token_status_by_id[first_token_record["id"]] == "revoked"
    assert token_status_by_id[second_token_record["id"]] == "active"
    assert first_token != second_token
    assert store._runtime_lease_for_principal(  # noqa: SLF001
        store.read(),
        principal=principal,
        lease_id=second_lease["id"],
    )["id"] == second_lease["id"]


def test_runtime_lease_renew_and_heartbeat_refresh_current_entitlements() -> None:
    store = MemoryPlatformStateStore()
    principal = _principal()
    environment = store.bind_local_environment(
        principal=principal,
        fingerprint="sha256:fingerprint",
        name="Local install",
        metadata={"installId": "inst_1"},
    )
    lease = store.issue_runtime_lease(
        principal=principal,
        environment_id=environment["id"],
    )

    assert "strategy_spec" not in lease["allowedServices"]

    upgraded_principal = _principal_with_strategy_spec()
    heartbeat = store.heartbeat_runtime_lease(
        principal=upgraded_principal,
        lease_id=lease["id"],
    )
    assert "strategy_spec" in heartbeat["allowedServices"]
    assert heartbeat["entitlements"]["local_trading.services"] == ["strategy_spec"]

    state = store.read()
    for item in state["localRuntimeLeases"]:
        if item["id"] == lease["id"]:
            item["allowedServices"] = ["core"]
            item["entitlements"] = {"local_trading.enabled": True}
    store.write(state)

    renewed = store.renew_runtime_lease(
        principal=upgraded_principal,
        lease_id=lease["id"],
    )
    assert "strategy_spec" in renewed["allowedServices"]
    assert renewed["entitlements"]["local_trading.services"] == ["strategy_spec"]


def test_platform_admin_role_has_unlimited_local_environment_bindings() -> None:
    store = MemoryPlatformStateStore()
    principal = _platform_admin_principal()

    first = store.bind_local_environment(
        principal=principal,
        fingerprint="sha256:fingerprint-1",
        name="Local install 1",
        metadata={"installId": "inst_1"},
    )
    second = store.bind_local_environment(
        principal=principal,
        fingerprint="sha256:fingerprint-2",
        name="Local install 2",
        metadata={"installId": "inst_2"},
    )

    assert first["status"] == "active"
    assert second["status"] == "active"
    assert len(store.local_environments_for_principal(principal)) == 2
