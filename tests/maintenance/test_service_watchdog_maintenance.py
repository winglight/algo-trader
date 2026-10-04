from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

import pytest

from tools import service_watchdog


def _collector(tmp_path: Path) -> service_watchdog.EventCollector:
    targets = [
        service_watchdog.ServiceTarget(
            name=name,
            health_url=f"http://{name}:8000/healthz",
            restart_mode="docker",
            docker_container=f"container-{name}",
        )
        for name in service_watchdog.PHASE1_MAINTENANCE_SERVICES
    ]
    return service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(
            enabled=False,
            host="127.0.0.1",
            port=0,
            max_buffer=100,
            flush_batch_size=10,
            forward_timeout=1,
            audit_service_url="",
            queue_path=str(tmp_path / "queue.jsonl"),
        ),
        service_targets=targets,
    )


class _Controller:
    calls: list[tuple[str, str]] = []

    def __init__(self, **_: object) -> None:
        pass

    async def container_action(self, container: str, action: str):
        self.calls.append((container, action))
        return {"succeeded": True, "detail": "ok"}


def test_maintenance_acquire_persists_and_blocks_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "state.json"
    monkeypatch.setenv("SERVICE_WATCHDOG_STATE_PATH", str(state_path))
    monkeypatch.setenv("SERVICE_WATCHDOG_MAINTENANCE_TOKEN", "maintenance-secret")
    monkeypatch.setattr(service_watchdog, "DockerRuntimeController", _Controller)
    collector = _collector(tmp_path)
    monkeypatch.setattr(collector, "_maintenance_preflight", lambda: {"verified_at": "2026-07-15T00:00:00+00:00"})
    _Controller.calls = []

    result = collector._acquire_maintenance(
        {
            "reason": "phase1 reset",
            "reset_run_id": "run-1",
            "services": list(service_watchdog.PHASE1_MAINTENANCE_SERVICES),
            "ttl_seconds": 600,
        }
    )

    assert result["succeeded"] is True
    assert [action for _, action in _Controller.calls] == ["stop"] * 5
    assert service_watchdog._maintenance_blocks_service("orders") is True
    assert "maintenance-secret" not in state_path.read_text()


def test_release_requires_schema_proof_and_restores_in_dependency_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "state.json"
    token = "maintenance-secret"
    monkeypatch.setenv("SERVICE_WATCHDOG_STATE_PATH", str(state_path))
    monkeypatch.setenv("SERVICE_WATCHDOG_MAINTENANCE_TOKEN", token)
    collector = _collector(tmp_path)
    service_watchdog._save_state(
        {
            "maintenance": {
                "status": "active",
                "reset_run_id": "run-2",
                "services": list(service_watchdog.PHASE1_MAINTENANCE_SERVICES),
            }
        }
    )
    restored: list[str] = []

    def _restart(target, **_kwargs):
        restored.append(target.name)
        return {"succeeded": True, "detail": "ok"}

    monkeypatch.setattr(collector, "_restart_service_target", _restart)
    invalid = collector._release_maintenance({"reset_run_id": "run-2", "schema_verification_token": "bad"})
    assert invalid["blocked"] is True

    proof = hmac.new(token.encode(), b"phase1-schema-verified:run-2", hashlib.sha256).hexdigest()
    result = collector._release_maintenance(
        {"reset_run_id": "run-2", "schema_verification_token": proof}
    )
    assert result["succeeded"] is True
    assert restored == list(service_watchdog.PHASE1_MAINTENANCE_RELEASE_ORDER)
    assert service_watchdog._maintenance_blocks_service("orders") is False
