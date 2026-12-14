from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.server.risk import RiskServiceResponseError
from src.strategy_spec_service.api import router
from src.strategy_spec_service.repository import StrategySpecRepository, _DEPLOYMENT_CUTOVER_FILTER
from src.strategy_spec_service.schemas import StrategySpecDeploymentUpdateRequest
from src.strategy_spec_service.service import StrategySpecService


class _DeploymentUpdateRepository:
    def __init__(self) -> None:
        self.deployment = {
            "deployment_id": 9,
            "package_id": 7,
            "version_id": 8,
            "deployment_version": 2,
            "package_key": "smc-generic-state-machine",
            "package_name": "SMC Generic State Machine",
            "version_no": 2,
            "version_label": "v5",
            "runtime_profile_key": "strategy-spec-service-default",
            "status": "draft",
            "run_id": "spec-deployment-9",
            "symbol_override": None,
            "runtime_override": {},
            "runtime_state": {
                "runtimeBlockingError": {"code": "workflow_validation_failed"}
            },
            "subscription_bindings": [],
            "compatibility_snapshot": {},
            "deployment_validation": {},
        }
        self.updated_runtime_state: dict[str, object] | None = None
        self.updated_validation: dict[str, object] | None = None
        self.events: list[dict] = []
        self.flat = True

    async def get_deployment(self, deployment_id: int):  # type: ignore[no-untyped-def]
        return dict(self.deployment) if deployment_id == 9 else None

    async def get_version(self, version_id: int):  # type: ignore[no-untyped-def]
        return {"id": version_id, "package_id": 7} if version_id in {8, 20, 22} else None

    async def deployment_is_flat_for_version_switch(self, deployment_id: int) -> bool:
        assert deployment_id == 9
        return self.flat

    async def update_deployment(self, deployment_id: int, **kwargs):  # type: ignore[no-untyped-def]
        self.updated_runtime_state = dict(kwargs["runtime_state"])
        self.updated_validation = dict(kwargs["deployment_validation"])
        self.deployment = {
            **self.deployment,
            **kwargs,
            "entries_paused": kwargs.get("pause_entries_on_cutover", False) or self.deployment.get("entries_paused", False),
            "deployment_version": 3,
        }
        return dict(self.deployment)

    async def record_event(self, **kwargs):  # type: ignore[no-untyped-def]
        self.events.append(kwargs)

    async def update_deployment_runtime(self, deployment_id: int, **kwargs):  # type: ignore[no-untyped-def]
        assert deployment_id == 9
        self.deployment = {**self.deployment, **kwargs}
        return dict(self.deployment)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version_id", "revision", "status", "can_start"),
    [(8, 2, "stopped", True), (9, 2, "stopped", False), (8, 3, "stopped", False), (8, 2, "running", False)],
)
async def test_storage_start_fences_validated_deployment_identity(version_id, revision, status, can_start):
    db = sqlite3.connect(":memory:")
    try:
        db.execute("""
            CREATE TABLE strategy_deployments (
                id INTEGER PRIMARY KEY, version_id, deployment_version, status, started_at, updated_at
            )
        """)
        db.execute("INSERT INTO strategy_deployments VALUES (9, ?, ?, ?, NULL, NULL)", (version_id, revision, status))

        async def execute(sql, parameters, *, change_deployment_id):
            assert change_deployment_id == 9
            return db.execute(sql, parameters)

        repository = StrategySpecRepository(session_factory=AsyncMock())
        repository._execute_change = execute
        assert await repository.start_deployment_if_current(
            9,
            expected_version_id=8,
            expected_deployment_version=2,
            expected_status="stopped",
            started_at=datetime(2026, 12, 14, 16, tzinfo=timezone.utc),
        ) is can_start
        saved = db.execute("SELECT status, started_at FROM strategy_deployments WHERE id=9").fetchone()
        assert saved == (("running", "2026-12-14 16:00:00") if can_start else (status, None))
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("expected_version", [None,2])
async def test_same_version_deployment_update_clears_old_blocking_error_and_records_spec_hash(expected_version) -> None:
    repository = _DeploymentUpdateRepository()
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]
    bundle = SimpleNamespace(
        release_metadata=SimpleNamespace(spec_hash="corrected-hash")
    )

    async def _get_bundle(version_id: int):
        assert version_id == 8
        return bundle

    async def _no_op(*args, **kwargs):  # type: ignore[no-untyped-def]
        return None

    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._require_agent_provider_ready = _no_op  # type: ignore[method-assign]
    service._validate_deployment_workflow = lambda *_args, **_kwargs: {  # type: ignore[method-assign]
        "ok": True,
        "issues": [],
    }
    service._build_subscription_bindings = lambda *_args, **_kwargs: []  # type: ignore[method-assign]
    service._build_runtime_state = lambda _bundle, **kwargs: {  # type: ignore[method-assign]
        **dict(kwargs["existing_state"] or {}),
        "specHash": "corrected-hash",
    }
    service._save_deployment_runtime_baseline_from_bundle = _no_op  # type: ignore[method-assign]
    service._publish_runtime_update = _no_op  # type: ignore[method-assign]

    updated = await service.update_deployment(
        9,
        StrategySpecDeploymentUpdateRequest(versionId=8,expectedDeploymentVersion=expected_version),
    )

    assert repository.updated_runtime_state is not None
    assert "runtimeBlockingError" not in repository.updated_runtime_state
    assert repository.updated_runtime_state["specHash"] == "corrected-hash"
    assert repository.updated_validation is not None
    assert repository.updated_validation["specHash"] == "corrected-hash"
    assert updated.requires_deployment_update is False
    assert repository.deployment["expected_deployment_version"]==expected_version


@pytest.mark.asyncio
@pytest.mark.parametrize("registration_fails", [False, True])
@pytest.mark.parametrize("send_overrides", [False, True])
@pytest.mark.parametrize("version_id,symbol,override", [
    (22, "MNQ", {"cooldownSeconds": 120, "orderType": "market", "quantity": 1, "riskEeOverlay": {"riskManagementSpec": {"enabled": True}, "exitEngineSpec": {"enabled": True}}}),
    (20, "IMCC", {"_screenerSource": {"screenerId": "small-cap-hod-mt9t0iju", "source": "manual-result-selection"}, "maxCompletedTrades": 1, "quantity": 1000}),
])
async def test_update_replaces_target_without_validating_old_versions_or_reloading_all_deployments(
    registration_fails: bool, send_overrides: bool, version_id: int, symbol: str, override: dict
) -> None:
    repository = _DeploymentUpdateRepository()
    repository.deployment["status"] = "running"
    repository.deployment["symbol_override"] = symbol
    repository.deployment["runtime_override"] = dict(override)
    repository.deployment["runtime_state"]["subscriptionRecovery"] = {
        "attemptCount": 5, "nextAllowedAt": "2099-01-01T00:00:00+00:00"
    }
    repository.deployment["runtime_state"]["subscriptionsEnsuredAt"] = "2099-01-01T00:00:00+00:00"
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]
    bundle = SimpleNamespace(release_metadata=SimpleNamespace(spec_hash="new-hash"))
    calls: list[str] = []
    service._subscription_recovery_states[9] = {"attemptCount": 5}
    service._subscription_recovery_force_existing[9] = True
    service._subscription_recovery_subscription_ids[9] = {"old-subscription"}
    service._market_data_client = SimpleNamespace()  # type: ignore[assignment]

    async def _get_bundle(requested_version_id):
        assert requested_version_id == version_id, "Old local bundle must not be read or validated"
        return bundle

    async def _no_op(*_args, **_kwargs):
        return None

    async def _register(**_kwargs):
        calls.append("register")
        if registration_fails:
            raise RiskServiceResponseError(503, "risk_registration_failed")

    async def _reload(**_kwargs):
        raise AssertionError("Update must not reload all running deployments")

    async def _publish(row, **_kwargs):
        calls.append("publish")
        assert "riskRuntimeReloadWarning" not in row["runtime_state"]

    def _queue_recovery(row, **kwargs):
        calls.append("recover")
        assert kwargs == {"bypass_cooldown": True, "force_existing": False}
        assert "subscriptionRecovery" not in row["runtime_state"]
        assert "subscriptionsEnsuredAt" not in row["runtime_state"]
        assert 9 not in service._subscription_recovery_states
        assert 9 not in service._subscription_recovery_force_existing
        assert 9 not in service._subscription_recovery_subscription_ids
        return "queued"

    async def _wake(deployment_id):
        assert deployment_id == 9
        calls.append("wake")

    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._require_agent_provider_ready = _no_op  # type: ignore[method-assign]
    def _reject_local_validation(*_args, **_kwargs):
        raise AssertionError("Studio owns strategy validation")

    service._validate_deployment_workflow = _reject_local_validation  # type: ignore[method-assign]
    service._build_subscription_bindings = lambda *_a, **_k: []  # type: ignore[method-assign]
    service._build_runtime_state = lambda _b, **kw: dict(kw["existing_state"])  # type: ignore[method-assign]
    service._save_deployment_runtime_baseline_from_bundle = _no_op  # type: ignore[method-assign]
    service._sync_history_cache_targets = _no_op  # type: ignore[method-assign]
    service._register_risk_spec_runtime = _register  # type: ignore[method-assign]
    service._notify_risk_spec_runtime_reload = _reload  # type: ignore[method-assign]
    service._publish_runtime_update = _publish  # type: ignore[method-assign]
    service._queue_market_data_subscription_recovery = _queue_recovery  # type: ignore[method-assign]
    service._signal_deployment_for_bar_wakeup = _wake  # type: ignore[method-assign]
    app = FastAPI()
    app.state.strategy_spec_service = service
    app.include_router(router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        payload = {
            "versionId": version_id,
            "runtimeProfileKey": "strategy-spec-service-default",
            "symbolOverride": symbol,
            "runtimeOverride": override,
        }
        if not send_overrides:
            payload.pop("symbolOverride")
            payload.pop("runtimeOverride")
        if registration_fails:
            with pytest.raises(RiskServiceResponseError, match="risk_registration_failed"):
                await client.put("/spec/deployments/9", json=payload)
            assert calls == ["register"]
            assert "riskRuntimeReloadWarning" not in repository.deployment["runtime_state"]
            return
        response = await client.put("/spec/deployments/9", json=payload)

    assert response.status_code == 200, response.text
    assert repository.deployment["version_id"] == version_id
    assert repository.deployment["symbol_override"] == symbol
    assert repository.deployment["runtime_override"] == override
    assert repository.updated_validation["validationSource"] == "installed_spec"
    assert repository.deployment["entries_paused"] is True
    assert calls == ["register", "recover", "wake", "publish"]
    assert not any(e["event_name"] == "spec_runtime.reload_failed" for e in repository.events)


@pytest.mark.asyncio
async def test_rules_deployment_rejects_stale_revision_before_any_validation_or_write():
    repository=_DeploymentUpdateRepository()
    service=StrategySpecService(repository=repository)
    with pytest.raises(ValueError,match="strategy_deployment_revision_conflict"):
        await service.update_deployment(9,StrategySpecDeploymentUpdateRequest(versionId=8,expectedDeploymentVersion=1))
    assert repository.updated_runtime_state is None and repository.events==[]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_hash,expected_error", [
    ("replacement", "strategy_deployment_version_has_unsettled_execution"),
    ("obsolete", "strategy_deployment_target_hash_conflict"),
])
async def test_active_deployment_keeps_original_risk_registration_when_cutover_is_denied(target_hash, expected_error):
    repository = _DeploymentUpdateRepository()
    repository.deployment["status"] = "running"
    repository.flat = False
    service = StrategySpecService(repository=repository)
    service._get_version_bundle_or_raise = AsyncMock(
        return_value=SimpleNamespace(release_metadata=SimpleNamespace(spec_hash="replacement"))
    )
    service._register_risk_spec_runtime = AsyncMock()
    service._save_deployment_runtime_baseline_from_bundle = AsyncMock()
    service._subscription_recovery_states[9] = {"attemptCount": 3}
    app = FastAPI()
    app.state.strategy_spec_service = service
    app.include_router(router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.put("/spec/deployments/9", json={
            "versionId": 20, "expectedDeploymentVersion": 2, "expectedSpecHash": target_hash,
        })

    assert response.status_code == 409
    assert response.json()["detail"] == expected_error
    assert repository.deployment["version_id"] == 8 and repository.deployment["status"] == "running"
    assert repository.updated_runtime_state is None and repository.events == []
    assert service._subscription_recovery_states[9] == {"attemptCount": 3}
    service._register_risk_spec_runtime.assert_not_awaited()
    service._save_deployment_runtime_baseline_from_bundle.assert_not_awaited()


@pytest.mark.parametrize("evidence,can_switch", [
    ("settled", True), ("open_position", False), ("pending_order", False),
    ("unknown_submission", False), ("blocked_before_send", True),
    ("late_terminal_callback", True), ("orphaned_fill", False), ("changed_hash", False),
    ("filled_status_without_executions", False), ("cancelled_partial_without_executions", False),
    ("changed_status", False),
])
def test_storage_cutover_filters_live_evidence_in_the_version_update(evidence, can_switch):
    db = sqlite3.connect(":memory:")
    db.create_function("CONCAT", 2, lambda left, right: left + str(right))
    try:
        db.executescript("""
            CREATE TABLE strategy_deployments (id INTEGER PRIMARY KEY, package_id, version_id, status);
            CREATE TABLE strategy_package_versions (id INTEGER PRIMARY KEY, package_id, spec_hash);
            CREATE TABLE position_groups (id INTEGER PRIMARY KEY, deployment_id, net_quantity, status);
            CREATE TABLE orders (id INTEGER PRIMARY KEY, deployment_id, metrics_owner_id, position_group_id,
                                 status, filled_quantity, intent_id, quantity_decimal, quantity);
            CREATE TABLE order_fills (order_id, adapter_execution_id, quantity, price);
            CREATE TABLE spec_runtime_events (id INTEGER PRIMARY KEY, deployment_id, trace_type, trace_id, event_name);
            INSERT INTO strategy_deployments VALUES (9, 7, 8, 'running'), (10, 7, 8, 'running');
            INSERT INTO strategy_package_versions VALUES (8, 7, 'previous'), (20, 7, 'replacement');
            INSERT INTO position_groups VALUES (101, 9, 0, 'closed'), (102, 10, 2, 'open');
            INSERT INTO orders VALUES (1, 9, 'spec-deployment:9', 101, 'Filled', 1, 'closed-entry', NULL, 1);
            INSERT INTO order_fills VALUES (1, 'native-1', 1, 101);
            INSERT INTO orders VALUES (2, 10, 'spec-deployment:10', 102, 'Submitted', 0, 'another-deployment', NULL, 1);
        """)
        if evidence == "open_position":
            db.execute("UPDATE position_groups SET net_quantity=1, status='open' WHERE id=101")
        if evidence == "pending_order":
            db.execute("INSERT INTO orders VALUES (3,NULL,'spec-deployment:9',NULL,'Unknown',0,'pending',NULL,1)")
        if evidence in {"unknown_submission", "blocked_before_send", "late_terminal_callback"}:
            db.execute("INSERT INTO spec_runtime_events VALUES (1,9,'order_intent','entry','order.intent.submitted')")
        if evidence == "blocked_before_send":
            db.execute("INSERT INTO spec_runtime_events VALUES (2,9,'order_intent','entry','order.submit_blocked')")
        if evidence == "late_terminal_callback":
            db.execute("INSERT INTO orders VALUES (3,9,'spec-deployment:9',101,'Cancelled',0,'entry',NULL,1)")
        if evidence == "orphaned_fill":
            db.execute("INSERT INTO orders VALUES (3,9,'spec-deployment:9',NULL,'Filled',1,'orphan',NULL,1)")
            db.execute("INSERT INTO order_fills VALUES (3, 'native-3', 1, 102)")
        if evidence == "filled_status_without_executions":
            db.execute("UPDATE orders SET filled_quantity=0 WHERE id=1")
            db.execute("DELETE FROM order_fills WHERE order_id=1")
        if evidence == "cancelled_partial_without_executions":
            db.execute("UPDATE orders SET status='Cancelled' WHERE id=1")
            db.execute("DELETE FROM order_fills WHERE order_id=1")
        if evidence == "changed_hash":
            db.execute("UPDATE strategy_package_versions SET spec_hash='different' WHERE id=20")
        if evidence == "changed_status":
            db.execute("UPDATE strategy_deployments SET status='stopped' WHERE id=9")

        updated = db.execute(
            f"UPDATE strategy_deployments SET version_id=20 WHERE id=9 {_DEPLOYMENT_CUTOVER_FILTER}",
            ("running", 20, "replacement"),
        )
        assert updated.rowcount == int(can_switch)
        assert db.execute("SELECT version_id FROM strategy_deployments WHERE id=9").fetchone()[0] == (
            20 if can_switch else 8
        )
    finally:
        db.close()
