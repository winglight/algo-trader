from __future__ import annotations

from types import SimpleNamespace

import pytest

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

    async def get_deployment(self, deployment_id: int):  # type: ignore[no-untyped-def]
        return dict(self.deployment) if deployment_id == 9 else None

    async def get_version(self, version_id: int):  # type: ignore[no-untyped-def]
        return {"id": version_id, "package_id": 7} if version_id == 8 else None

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
        return None


@pytest.mark.asyncio
async def test_same_version_deployment_update_clears_old_blocking_error_and_records_spec_hash() -> None:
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
        StrategySpecDeploymentUpdateRequest(versionId=8),
    )

    assert repository.updated_runtime_state is not None
    assert "runtimeBlockingError" not in repository.updated_runtime_state
    assert repository.updated_runtime_state["specHash"] == "corrected-hash"
    assert repository.updated_validation is not None
    assert repository.updated_validation["specHash"] == "corrected-hash"
    assert updated.requires_deployment_update is False
