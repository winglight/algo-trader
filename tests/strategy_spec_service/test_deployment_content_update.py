from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.server.risk import RiskServiceResponseError
from src.strategy_spec_service.api import router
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

    async def get_deployment(self, deployment_id: int):  # type: ignore[no-untyped-def]
        return dict(self.deployment) if deployment_id == 9 else None

    async def get_version(self, version_id: int):  # type: ignore[no-untyped-def]
        return {"id": version_id, "package_id": 7} if version_id in {8, 20, 22} else None

    async def update_deployment(self, deployment_id: int, **kwargs):  # type: ignore[no-untyped-def]
        self.updated_runtime_state = dict(kwargs["runtime_state"])
        self.updated_validation = dict(kwargs["deployment_validation"])
        self.deployment = {
            **self.deployment,
            **kwargs,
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
    assert calls == ["register", "recover", "wake", "publish"]
    assert not any(e["event_name"] == "spec_runtime.reload_failed" for e in repository.events)


@pytest.mark.asyncio
async def test_rules_deployment_rejects_stale_revision_before_any_validation_or_write():
    repository=_DeploymentUpdateRepository()
    service=StrategySpecService(repository=repository)
    with pytest.raises(ValueError,match="strategy_deployment_revision_conflict"):
        await service.update_deployment(9,StrategySpecDeploymentUpdateRequest(versionId=8,expectedDeploymentVersion=1))
    assert repository.updated_runtime_state is None and repository.events==[]
